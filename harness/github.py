"""GitHub access through the `gh` CLI (REST only), using the host's gh login."""

import base64
import json
import re
import subprocess
import time
import urllib.error
import urllib.request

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

    def issue(self, n):
        return self._api("GET", f"issues/{n}") or {}

    def issue_is_open(self, n):
        return self.issue(n).get("state") == "open"

    def _optional(self, path, paged=False):
        """A read that answers None where the repo or server has no such resource."""
        try:
            return self._paged(path) if paged else self._api("GET", path)
        except GitHubError as e:
            if "404" in str(e) or "Not Found" in str(e):
                return None
            raise

    def sub_issues(self, n):
        """The issue's sub-issues, open and closed, in the order set on the parent."""
        return [i for i in self._paged(f"issues/{n}/sub_issues") if "pull_request" not in i]

    def parent(self, n):
        """The issue this one is a sub-issue of, or None."""
        return self._optional(f"issues/{n}/parent")

    def open_blockers(self, n):
        """Numbers of the open issues this one is marked "blocked by" (GitHub's relation)."""
        items = self._optional(f"issues/{n}/dependencies/blocked_by", paged=True) or []
        return [i["number"] for i in items if i.get("state") == "open"]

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

    def issue_comments(self, n):
        return [c.get("body") or "" for c in self._paged(f"issues/{n}/comments")]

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
        return self.check_details(sha)[0]

    def check_details(self, sha):
        """(overall state as in checks(), names of the failed checks)."""
        runs = self._paged(f"commits/{sha}/check-runs", key="check_runs")
        # The same commit can be checked more than once (CI run again, or the branch
        # reset to an earlier commit): only the newest run of each check counts.
        newest = {}
        for c in runs:
            key = (c.get("app") or {}).get("id"), c.get("name")
            if key not in newest or c.get("id", 0) > newest[key].get("id", 0):
                newest[key] = c
        runs = list(newest.values())
        status = self._api("GET", f"commits/{sha}/status") or {}
        states, failed = [], []
        for c in runs:
            if c["status"] != "completed":
                states.append("pending")
            elif c["conclusion"] in ("success", "neutral", "skipped"):
                states.append("passed")
            else:
                states.append("failed")
                failed.append(c.get("name") or "")
        for s in status.get("statuses", []):
            state = {"success": "passed", "pending": "pending"}.get(s["state"], "failed")
            states.append(state)
            if state == "failed":
                failed.append(s.get("context") or "")
        if not states:
            return "none", []
        if "failed" in states:
            return "failed", [f for f in failed if f]
        return ("pending" if "pending" in states else "passed"), []

    def rerun_failed(self, sha):
        """Re-run the failed jobs of the GitHub Actions runs on a commit. Returns how many runs."""
        runs = self._paged(f"actions/runs?head_sha={sha}", key="workflow_runs")
        failed = [r for r in runs if r.get("status") == "completed"
                  and r.get("conclusion") in ("failure", "timed_out")]
        for r in failed:
            self._api("POST", f"actions/runs/{r['id']}/rerun-failed-jobs")
        return len(failed)

    def find_verdict(self, pr, token, authors=None):
        """First 'harness-verdict: <verdict> <token>' in PR comments or reviews, else None.

        With `authors`, only comments posted by one of those GitHub logins count.
        """
        return self.find_verdict_post(pr, token, authors)[0]

    def find_verdict_post(self, pr, token, authors=None):
        """(verdict, body of the post carrying it), or (None, "")."""
        allowed = {a.lower() for a in authors} if authors else None
        posts = self._paged(f"issues/{pr}/comments") + self._paged(f"pulls/{pr}/reviews")
        for post in posts:
            login = ((post.get("user") or {}).get("login") or "").lower()
            if allowed is not None and login not in allowed:
                continue
            for verdict, found in VERDICT_RE.findall(post.get("body") or ""):
                if found.lower() == token:
                    return verdict.lower(), post.get("body") or ""
        return None, ""

    def open_deletion_pr(self, paths, branch, base, title, body):
        """Branch off `base`, delete `paths`, and open a pull request. Returns its number."""
        sha = self._api("GET", f"git/ref/heads/{base}")["object"]["sha"]
        try:
            self._api("POST", "git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})
        except GitHubError as e:
            if "422" not in str(e) and "already exists" not in str(e):
                raise
        for path in paths:
            current = self._api("GET", f"contents/{path}?ref={branch}")
            self._api("DELETE", f"contents/{path}",
                      {"message": title, "sha": current["sha"], "branch": branch})
        return self._api("POST", "pulls",
                         {"title": title, "head": branch, "base": base, "body": body})["number"]

    def merge(self, pr, sha, method):
        self._api("PUT", f"pulls/{pr}/merge", {"sha": sha, "merge_method": method})


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class AppApprover:
    """Posts approving reviews as a GitHub App, a distinct identity from the PR author.

    Lets branch protection keep "require an approving review": only the dispatcher,
    which holds the App key, can turn a reviewer verdict into an approval.
    """

    def __init__(self, app_id, installation_id, key_path):
        self.app_id, self.installation_id, self.key_path = str(app_id), str(installation_id), key_path
        self._token, self._expires = "", 0.0

    def _jwt(self, now):
        head = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        claims = _b64url(json.dumps(
            {"iat": int(now) - 60, "exp": int(now) + 540, "iss": self.app_id}).encode())
        signing_input = f"{head}.{claims}".encode()
        try:
            r = subprocess.run(["openssl", "dgst", "-sha256", "-sign", self.key_path],
                               input=signing_input, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise GitHubError(f"cannot sign App token: {e}") from e
        if r.returncode != 0:
            raise GitHubError(f"cannot sign App token: {r.stderr.decode(errors='replace')[:200]}")
        return f"{head}.{claims}.{_b64url(r.stdout)}"

    def _request(self, path, bearer, payload=None):
        req = urllib.request.Request(
            f"https://api.github.com/{path}", method="POST",
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Authorization": f"Bearer {bearer}", "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", "User-Agent": "agent-harness"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise GitHubError(f"App {path}: HTTP {e.code}: "
                              f"{e.read().decode(errors='replace')[:200]}") from e
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            raise GitHubError(f"App {path}: {e}") from e

    def _installation_token(self):
        now = time.time()
        if now >= self._expires:
            data = self._request(f"app/installations/{self.installation_id}/access_tokens",
                                 self._jwt(now))
            self._token, self._expires = data["token"], now + 45 * 60  # tokens last one hour
        return self._token

    def approve(self, repo, pr, sha, body):
        self._request(f"repos/{repo}/pulls/{pr}/reviews", self._installation_token(),
                      {"event": "APPROVE", "commit_id": sha, "body": body})
