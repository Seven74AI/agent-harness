"""GitHub access through the `gh` CLI (REST only), using the host's gh login."""

import base64
import json
import re
import subprocess

VERDICT_RE = re.compile(r"harness-verdict:\s*(approve|request_changes)\s+([0-9a-f]{8,})", re.I)


class GitHubError(Exception):
    pass


def closing_re(issue):
    return re.compile(rf"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+#{issue}\b", re.I)


class GitHub:
    def __init__(self, repo):
        self.repo = repo

    def _api(self, method, path, body=None):
        cmd = ["gh", "api", "-X", method, f"repos/{self.repo}/{path}"]
        if body is not None:
            cmd += ["--input", "-"]
        try:
            r = subprocess.run(cmd, input=json.dumps(body) if body is not None else None,
                               capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise GitHubError(f"gh {method} {path}: {e}") from e
        if r.returncode != 0:
            raise GitHubError(f"gh {method} {path}: {(r.stderr or r.stdout).strip()[:300]}")
        return json.loads(r.stdout) if r.stdout.strip() else None

    def _paged(self, path, key=None):
        sep = "&" if "?" in path else "?"
        out, page = [], 1
        while True:
            data = self._api("GET", f"{path}{sep}per_page=100&page={page}") or []
            items = data.get(key, []) if key else data
            out += items
            if len(items) < 100:
                return out
            page += 1

    def repo_file(self, path):
        """Text of a file on the default branch, or None if it does not exist."""
        try:
            data = self._api("GET", f"contents/{path}")
        except GitHubError as e:
            if "404" in str(e) or "Not Found" in str(e):
                return None
            raise
        return base64.b64decode(data.get("content") or "").decode("utf-8", errors="replace")

    def issues_with_label(self, label):
        """Open issues carrying the label, oldest first."""
        items = self._paged(f"issues?state=open&labels={label}&sort=created&direction=asc")
        return [i for i in items if "pull_request" not in i]

    def issue_is_open(self, n):
        return (self._api("GET", f"issues/{n}") or {}).get("state") == "open"

    def add_label(self, n, label):
        self._api("POST", f"issues/{n}/labels", {"labels": [label]})

    def remove_label(self, n, label):
        try:
            self._api("DELETE", f"issues/{n}/labels/{label}")
        except GitHubError as e:
            if "404" not in str(e) and "Not Found" not in str(e):
                raise

    def comment(self, n, body):
        self._api("POST", f"issues/{n}/comments", {"body": body})

    def close_issue(self, n):
        self._api("PATCH", f"issues/{n}", {"state": "closed"})

    def find_pr_for_issue(self, issue, since_iso):
        """Newest open PR created after `since_iso` whose body closes the issue."""
        pattern = closing_re(issue)
        prs = [p for p in self._paged("pulls?state=open&sort=created&direction=desc")
               if p["created_at"] >= since_iso and pattern.search(p.get("body") or "")]
        return prs[0]["number"] if prs else None

    def pr(self, n):
        return self._api("GET", f"pulls/{n}")

    def checks(self, sha):
        """'passed' | 'failed' | 'pending' | 'none' across check runs and commit statuses."""
        runs = self._paged(f"commits/{sha}/check-runs", key="check_runs")
        status = self._api("GET", f"commits/{sha}/status") or {}
        states = []
        for c in runs:
            if c["status"] != "completed":
                states.append("pending")
            elif c["conclusion"] in ("success", "neutral", "skipped"):
                states.append("passed")
            else:
                states.append("failed")
        for s in status.get("statuses", []):
            states.append({"success": "passed", "pending": "pending"}.get(s["state"], "failed"))
        if not states:
            return "none"
        if "failed" in states:
            return "failed"
        return "pending" if "pending" in states else "passed"

    def find_verdict(self, pr, token):
        """First 'harness-verdict: <verdict> <token>' in PR comments or reviews, else None."""
        bodies = [c.get("body") or "" for c in self._paged(f"issues/{pr}/comments")]
        bodies += [r.get("body") or "" for r in self._paged(f"pulls/{pr}/reviews")]
        for body in bodies:
            for verdict, found in VERDICT_RE.findall(body):
                if found.lower() == token:
                    return verdict.lower()
        return None

    def merge(self, pr, sha, method):
        self._api("PUT", f"pulls/{pr}/merge", {"sha": sha, "merge_method": method})
