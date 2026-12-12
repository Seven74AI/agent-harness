"""The dispatcher: one `tick()` advances every run by at most one step.

Run lifecycle:  building -> pr_open -> merged
                    |           |
                    v           v
                 failed    needs_human
`failed` re-arms the trigger label for another attempt; `needs_human` parks the issue.
"""

import json
import random
import re
import secrets
import time
import tomllib
import urllib.request
from datetime import datetime, timezone

from . import prompts
from .costs import (
    CLAUDE_UNREPORTED, assign_roles, cursor_lines, external_id_from_url, local_log_cost,
    read_run_log, sessions_in_message,
)
from .github import GitHubError
from .providers import Busy, Launch, LaunchError, Refused
from .subscription import read_subscription

REPO_FILE = ".agent-harness.toml"
MAX_INSTRUCTIONS = 4000
RERUN_GRACE_SECONDS = 300   # after a CI re-run, how long an old failure may still show
EXIT_GRACE_SECONDS = 300    # an exited agent's pull request may still appear this long
FOLLOW_UPS = {"ci": "CI failure", "review": "review findings", "conflict": "merge conflict"}
SENT, HELD, PARKED = "sent", "held", "parked"   # what became of a follow-up
COST_PENDING_FOR = 24 * 3600    # how long a line with no figure is asked again
COST_SETTLE_FOR = 2 * 3600      # after a run finishes, billing can still move
COST_READS_PER_TICK = 20        # usage calls in one pass; the rest wait for the next
SUBSCRIPTION_EVERY = 10 * 60    # plan bars; the endpoint rate-limits when asked often
BOARD_EVERY = 10 * 60           # how often a remembered epic is read again
BOARD_PER_TICK = 3              # epics refreshed in one pass, besides the ones just opened

BLOCKED_RE = re.compile(r"blocked\s+by", re.I)
REF_RE = re.compile(r"(?:#|/issues/)(\d+)")
AUDIT_MD = re.compile(r"docs/design/audits/[A-Za-z0-9_./-]+\.md")
VERDICT_RE = re.compile(r"^verdict:\s*(\S+)", re.M)


def audit_markdown_paths(body):
    """Audit notes named in an epic. Screenshots are not markdown, so they stay."""
    return sorted(set(AUDIT_MD.findall(body or "")))


def blockers(body):
    nums = set()
    for line in (body or "").splitlines():
        if BLOCKED_RE.search(line):
            nums.update(int(n) for n in REF_RE.findall(line))
    return nums


def _launched_model(settings):
    """The model this provider was asked to use, including effort when the config names one."""
    model = (settings or {}).get("model") or ""
    effort = (settings or {}).get("effort") or ""
    if model and effort:
        return f"{model} · {effort}"
    return model if isinstance(model, str) else ""


def label_names(issue):
    return [l["name"] for l in issue.get("labels", [])]


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Engine:
    def __init__(self, cfg, store, gh, providers, clock=time.time, rng=random, notifier=None,
                 approver=None):
        self.cfg, self.store, self.gh, self.providers = cfg, store, gh, providers
        self.approver = approver
        self.clock, self.rng = clock, rng
        self.notifier = notifier or self._post_notification
        self._base = (cfg.base_branch, cfg.build_instructions)  # as set on this machine
        self._repo_file_problem = ""
        self.subscription_reader = read_subscription

    # ---- reporting ---------------------------------------------------------

    def log(self, issue, message):
        self.store.event(self.clock(), self.cfg.repo, issue, message)
        print(f"{self.cfg.repo}#{issue}: {message}" if issue else message, flush=True)

    def notify(self, message):
        try:
            self.notifier(f"[{self.cfg.repo}] {message}")
        except Exception as e:  # a broken notifier must never stop the dispatcher
            print(f"notify failed: {e}", flush=True)

    def _post_notification(self, message):
        if self.cfg.notify_url:
            req = urllib.request.Request(self.cfg.notify_url, data=message.encode(), method="POST")
            urllib.request.urlopen(req, timeout=20).close()

    def _safe(self, fn, *args):
        """Best-effort GitHub side effect (labels, comments)."""
        try:
            fn(*args)
        except GitHubError as e:
            print(f"github: {e}", flush=True)

    # ---- provider pause (outage) -------------------------------------------

    def paused(self, name):
        """True while launches with this provider are paused after an outage."""
        return float(self.store.get_meta(f"paused_until:{name}", "0")) > self.clock()

    def pause(self, name, reason):
        """Stop using one provider for a while. The others carry on."""
        until = self.clock() + self.cfg.pause_minutes * 60
        self.store.set_meta(f"paused_until:{name}", until)
        self.store.set_meta(f"pause_reason:{name}", reason)
        self.log(None, f"{name} paused for {self.cfg.pause_minutes} min: {reason}")
        self.notify(f"Launches with {name} paused for {self.cfg.pause_minutes} min: {reason}")

    # ---- settings kept in the target repo ----------------------------------

    def load_repo_settings(self):
        """Apply `.agent-harness.toml` from the repo's default branch.

        Only build guidance is read from it (`instructions`, `base_branch`). Merge,
        review and routing rules stay in the dispatcher's own config, so a pull
        request can never change the rules it is merged under.
        """
        branch, instructions = self._base
        problem = ""
        try:
            text = self.gh.repo_file(REPO_FILE)
            data = tomllib.loads(text) if text else {}
            extra = data.get("instructions", "")
            if not isinstance(extra, str) or not isinstance(data.get("base_branch", ""), str):
                raise ValueError("`instructions` and `base_branch` must be strings")
            branch = data.get("base_branch") or branch
            instructions = "\n".join(p for p in (instructions.strip(), extra.strip()[:MAX_INSTRUCTIONS]) if p)
            ignored = sorted(set(data) - {"instructions", "base_branch"})
            if ignored:
                problem = f"{REPO_FILE}: ignored settings {ignored} (not allowed in the repo file)"
        except (ValueError, GitHubError) as e:
            problem = f"{REPO_FILE} not applied: {e}"
        self.cfg.base_branch, self.cfg.build_instructions = branch, instructions
        if problem and problem != self._repo_file_problem:
            self.log(None, problem)
        self._repo_file_problem = problem

    # ---- routing -----------------------------------------------------------

    def route(self, labels):
        """Ordered provider names to try for a build."""
        if self.cfg.label_local in labels:
            return ["local"]
        for name in self.providers:
            if f"agent:{name}" in labels:
                return [name]
        weighted = {n: w for n, w in self.cfg.weights.items()
                    if w > 0 and n in self.providers and not self.paused(n)}
        if not weighted:
            return []
        first = self.rng.choices(list(weighted), weights=list(weighted.values()))[0]
        order = [first]
        if self.cfg.fallback:
            order += [n for n in self.providers if n != first and n != "local"]
        return order

    def reviewer_for(self, builder):
        if self.cfg.review_provider != "other":
            return self.cfg.review_provider
        others = [n for n in self.providers if n not in (builder, "local")]
        if others:
            return others[0]
        return builder if builder != "local" else next(iter(self.providers))

    def reviewers_for(self, builder):
        """Providers to try for a review, in order: the configured reviewer, then the
        other cloud providers, the builder's own last (a fresh session, so the review
        still happens when the only other provider cannot take it)."""
        first = self.reviewer_for(builder)
        rest = [n for n in self.providers if n not in (first, builder, "local")]
        last = [builder] if builder not in (first, "local") else []
        return [first, *rest, *last]

    def _launch(self, names, prompt, what, pr=None, refusal_is_outage=False):
        """Start `what` with the first provider in `names` that takes it.

        A provider that fails (auth, quota, outage) is paused on its own; the others
        carry on. One that refuses this request (Refused, e.g. it cannot read the PR)
        is only skipped, unless `refusal_is_outage`. The LaunchError raised when none
        takes it has `refused` set if every provider tried refused the request, so
        waiting would not help.
        """
        errors, refused = [], bool(names)
        for name in names:
            if name not in self.providers:
                errors.append(f"{name}: not configured")
                continue
            if self.paused(name):
                errors.append(f"{name}: paused")
                refused = False
                continue
            try:
                return name, self.providers[name].launch(prompt, pr=pr)
            except LaunchError as e:
                errors.append(f"{name}: {e}")
                if isinstance(e, Refused) and not refusal_is_outage:
                    continue
                refused = False
                self.pause(name, f"could not start {what} ({e})")
        error = LaunchError("; ".join(errors) or "no provider available")
        error.refused = refused
        raise error

    # ---- tick --------------------------------------------------------------

    def tick(self):
        self.store.set_meta("last_tick", self.clock())
        try:
            self.label_past_claude_models(self.clock())
        except Exception as e:
            print(f"costs: claude model label failed, will retry: {e!r}", flush=True)
        try:
            self.refresh_subscription()
        except Exception as e:
            print(f"subscription usage: {e!r}", flush=True)
        try:
            self.backfill_costs()
        except Exception as e:
            print(f"costs: backfill failed, will retry: {e!r}", flush=True)
        try:
            self.advance_audit_prs()
        except GitHubError as e:
            print(f"audit removal: github error, will retry: {e}", flush=True)
        try:
            self.advance_retrospectives()
        except GitHubError as e:
            print(f"retrospective: github error, will retry: {e}", flush=True)
        for run in self.store.active_runs(self.cfg.repo):
            try:
                if run["state"] == "building":
                    self.advance_building(run)
                else:
                    self.advance_pr(run)
            except Exception as e:  # one broken run must not block the others
                print(f"#{run['issue']}: step failed, will retry: {e!r}", flush=True)
        try:
            self.intake()
        except GitHubError as e:
            print(f"intake: github error, will retry: {e}", flush=True)
        try:
            self.refresh_costs()
        except Exception as e:
            print(f"costs: refresh failed, will retry: {e!r}", flush=True)

    def intake(self):
        self._board_seen = set()
        capacity = self.cfg.max_concurrent - len(self.store.active_runs())  # all repos
        if capacity <= 0:
            self.refresh_remembered_epics()
            return
        issues = self.gh.issues_with_label(self.cfg.label_trigger)
        if issues:
            self.load_repo_settings()
        seen = set()
        waits = []
        scanned_all = True
        for issue, epic in self.candidates(issues):
            if capacity <= 0:
                scanned_all = False   # later stories were not visited; keep the recorded waits
                break
            n = issue["number"]
            if n in seen:
                continue
            seen.add(n)
            last = self.store.last_run(self.cfg.repo, n)
            if last and last["state"] in ("building", "pr_open"):
                continue
            if (epic is not None and last and last["state"] == "merged"
                    and self.cfg.label_trigger not in label_names(issue)):
                continue  # merged but still open (closing it failed): do not build it again
            if self.blocked(issue):
                row = self._story_wait(issue, epic)
                if row:
                    waits.append(row)
                continue
            if self.cfg.bmad and epic is None:
                parent = self.gh.parent(n)
                if parent and self.cfg.label_epic in label_names(parent):
                    epic = parent
                    self.remember_board(epic, self.gh.sub_issues(epic["number"]))
            if self.start(issue, last, epic):
                capacity -= 1
        if scanned_all:
            self.store.set_meta(f"story_waits:{self.cfg.repo}", json.dumps(waits, ensure_ascii=False))
        self.refresh_remembered_epics()

    def blocked(self, issue):
        """Open prerequisites: `Blocked by #N` lines in the body, or GitHub's own relation."""
        n = issue["number"]
        if any(self.gh.issue_is_open(b) for b in blockers(issue.get("body")) if b != n):
            return True
        return bool(self.gh.open_blockers(n))

    def open_blocker_numbers(self, issue):
        """Open issues this one is blocked by. `blocked` still decides whether it starts."""
        n = issue["number"]
        nums = {b for b in blockers(issue.get("body")) if b != n and self.gh.issue_is_open(b)}
        nums.update(b for b in self.gh.open_blockers(n) if b != n)
        return sorted(nums)

    def _story_wait(self, issue, epic):
        """A row for the dashboard, or None when the blocker list is empty."""
        waiting = self.open_blocker_numbers(issue)
        if not waiting:
            return None
        row = {
            "issue": issue["number"],
            "title": issue.get("title") or "",
            "waiting_on": waiting,
        }
        if epic is not None:
            row["epic"] = epic["number"]
            row["epic_title"] = epic.get("title") or ""
        return row

    # ---- BMad epics ----------------------------------------------------------

    def candidates(self, issues):
        """(issue, epic) pairs to consider, in queue order. A triggered epic is never
        built itself: it stands for its stories."""
        for issue in issues:
            if self.cfg.bmad and self.cfg.label_epic in label_names(issue):
                for story in self.epic_stories(issue):
                    yield story, issue
            else:
                yield issue, None

    def epic_stories(self, epic):
        """The epic's sub-issues that an agent may build now, in the epic's order."""
        n = epic["number"]
        subs = self.gh.sub_issues(n)
        self.remember_board(epic, subs)
        if not subs:
            self.epic_note(n, "⚠️ This epic has no sub-issues, so there is nothing to build. "
                              "Publish its stories as sub-issues.", epic.get("title") or "")
            return []
        open_subs = [s for s in subs if s.get("state") == "open"]
        if not open_subs:
            self.close_out(epic, subs)
            return []
        waiting = self.chain_waiting(epic)
        if waiting:
            listed = ", ".join(f"#{b}" for b in waiting)
            self.epic_note(
                n, f"⏸️ Waiting on {listed}. This epic's stories start once those issues "
                   "have finished building.", epic.get("title") or "")
            return []
        ready, held = [], []
        for story in open_subs:
            labels = label_names(story)
            if self.cfg.label_epic in labels:
                continue  # a nested epic needs its own trigger label
            if self.cfg.label_hitl in labels:
                held.append(f"#{story['number']} (`{self.cfg.label_hitl}`)")
            elif self.cfg.label_needs_human in labels and self.cfg.label_trigger not in labels:
                held.append(f"#{story['number']} (`{self.cfg.label_needs_human}`)")
            else:
                ready.append(story)
        self.epic_note(n, f"⏸️ Waiting on a person for: {', '.join(held)}. The other stories "
                          "carry on where they do not depend on these." if held else "",
                       epic.get("title") or "")
        return ready

    def close_out(self, epic, subs):
        """Finish an open epic whose stories are all closed. True if it is finished.

        Called when a triggered epic's last story closes, and again each time a
        remembered epic is re-read. Each step is recorded, so a repeat call does
        only what is still missing and says nothing twice.
        """
        n = epic["number"]
        labels = label_names(epic)
        if (epic.get("state", "open") != "open" or self.cfg.label_epic not in labels
                or not subs or any(s.get("state") == "open" for s in subs)):
            return False
        extra = self.schedule_audit_removal(epic)
        started = self.schedule_retrospective(epic)
        if self.cfg.label_trigger in labels:
            self._safe(self.gh.remove_label, n, self.cfg.label_trigger)
        said = (self.store.get_meta(f"epic_note:{self.cfg.repo}#{n}") or "").startswith("✅")
        if said and not started and not extra:
            return True
        running = (self.store.get_meta(f"retro:{self.cfg.repo}#{n}") or "").startswith("pending")
        note = f"✅ All {len(subs)} stories of this epic are merged."
        if running:
            note += (" A retrospective is running. When it is posted, this epic is marked "
                     "for you to close.")
        if extra:
            note += " " + extra
        if self.epic_note(n, note, epic.get("title") or ""):
            self.notify(f"Epic #{n}: all {len(subs)} stories merged"
                        + ("; a retrospective is running" if running else ""))
        return True

    def chain_waiting(self, epic):
        """Open issues this epic is blocked by that have not finished building.

        A blocking epic counts as finished once every story of it is closed. The
        epic issue itself stays open for a person to close, and that does not
        hold the next epic.
        """
        waiting = []
        for b in sorted(blockers(epic.get("body")) | set(self.gh.open_blockers(epic["number"]))):
            if b == epic["number"]:
                continue
            issue = self.gh.issue(b)
            if issue.get("state") != "open":
                continue
            if self._still_building(issue):
                waiting.append(b)
        return waiting

    def _still_building(self, issue):
        if self.cfg.label_epic not in label_names(issue):
            return True
        n = issue["number"]
        stories = [s for s in self.gh.sub_issues(n) if self.cfg.label_epic not in label_names(s)]
        if not stories:
            return True
        return any(s.get("state") == "open" for s in stories)

    def schedule_audit_removal(self, epic):
        """Open one pull request that deletes the audit notes this epic names. Empty if none."""
        n = epic["number"]
        done = f"audit_done:{self.cfg.repo}#{n}"
        if self.store.get_meta(done):
            return ""
        paths = [p for p in audit_markdown_paths(epic.get("body")) if self.gh.repo_file(p) is not None]
        if not paths:
            self.store.set_meta(done, "none")
            return ""
        title = f"Remove the audit notes for epic #{n}"
        body = ("The epic's stories are merged. These audit notes are a snapshot from before "
                "the work, and the stories are the record. Screenshots stay.\n\n"
                + "\n".join(f"- `{p}`" for p in paths))
        try:
            pr = self.gh.open_deletion_pr(
                paths, f"harness/drop-audit-{n}", self.cfg.base_branch, title, body)
        except GitHubError as e:
            self.log(n, f"could not open the audit-removal pull request: {e}")
            return ""
        pending = [ln for ln in (self.store.get_meta("audit_prs") or "").splitlines() if ln]
        pending.append(f"{self.cfg.repo} {n} {pr}")
        self.store.set_meta("audit_prs", "\n".join(pending))
        self.store.set_meta(done, str(pr))
        self.log(n, f"pull request #{pr} removes the audit notes")
        return f"Pull request #{pr} removes the audit notes."

    def advance_audit_prs(self):
        """Merge an audit-removal pull request once its checks pass."""
        kept = []
        for line in (self.store.get_meta("audit_prs") or "").splitlines():
            try:
                repo, epic_s, pr_s = line.split()
                epic, pr = int(epic_s), int(pr_s)
            except ValueError:
                continue
            if repo != self.cfg.repo:
                kept.append(line)
                continue
            info = self.gh.pr(pr)
            if info.get("merged") or info.get("state") == "closed":
                continue
            sha = (info.get("head") or {}).get("sha") or ""
            state = self.gh.check_details(sha)[0] if sha else "none"
            if state != "passed":
                kept.append(line)
                continue
            if self.approver:
                self.approver.approve(
                    self.cfg.repo, pr, sha,
                    "Approved by the agent harness: this only removes audit notes after "
                    "the epic's stories merged.")
            self.gh.merge(pr, sha, self.cfg.merge_method)
            self.log(epic, f"PR #{pr} merged; the audit notes are gone")
        self.store.set_meta("audit_prs", "\n".join(kept))

    def schedule_retrospective(self, epic):
        """Start the epic's one retrospective. True if a session was started now.

        `retro:<repo>#<n>` is `pending <time>` while one runs, `done` once it is
        posted, and `failed` when it did not start or did not post. Only `failed`
        is tried again: a start that failed for as long as it keeps failing, a
        session that posted nothing until `max_attempts` sessions have run. A
        failure is handed to a person immediately.
        """
        n = epic["number"]
        key = f"retro:{self.cfg.repo}#{n}"
        state = self.store.get_meta(key)
        if state and state != "failed":
            return False            # running, or done: never a second one
        if state and self._retro_sessions(n) >= self.cfg.max_attempts:
            return False            # given up: a person judges the epic
        posted = self._retro_comment(n)
        if posted:                  # posted late, or by a person: that is the one
            self._retro_posted(n, posted)
            return False
        names = [name for name in self.route([]) if name in self.providers and not self.paused(name)]
        prompt = prompts.retrospective(self.cfg, n, epic.get("title") or "", epic.get("body") or "")
        if not names:
            self._retro_unfinished(n, "no provider could start it")
            return False
        try:
            launch = self.providers[names[0]].launch(prompt)
        except LaunchError as e:
            self._retro_unfinished(n, str(e)[:200])
            return False
        started = int(self.clock())
        self.store.set_meta(f"retro_sessions:{self.cfg.repo}#{n}", self._retro_sessions(n) + 1)
        self.store.set_meta(key, f"pending {started}")
        pending = [ln for ln in (self.store.get_meta("retros") or "").splitlines() if ln]
        pending.append(f"{self.cfg.repo} {n} {started}")
        self.store.set_meta("retros", "\n".join(pending))
        self.record_session(None, n, names[0], "retrospective", launch)
        self.log(n, f"retrospective started with {names[0]} {launch.url}")
        return True

    def _retro_sessions(self, n):
        """Retrospective sessions started for this epic so far."""
        try:
            return int(self.store.get_meta(f"retro_sessions:{self.cfg.repo}#{n}") or 0)
        except ValueError:
            return 0

    def _retro_comment(self, n):
        """The retrospective posted on the epic, or empty."""
        return next((body for body in self.gh.issue_comments(n)
                     if body.lstrip().startswith("## Retrospective")), "")

    def advance_retrospectives(self):
        """When the retrospective comment appears, mark the epic for a person.
        If it never appears, say so and mark the epic anyway."""
        kept = []
        for line in (self.store.get_meta("retros") or "").splitlines():
            try:
                repo, epic_s, started_s = line.split()
                n, started = int(epic_s), int(started_s)
            except ValueError:
                continue
            if repo != self.cfg.repo:
                kept.append(line)
                continue
            posted = self._retro_comment(n)
            if posted:
                self._retro_posted(n, posted)
                continue
            if self.clock() - started > self.cfg.build_timeout_minutes * 60:
                self._retro_unfinished(n, f"nothing posted after {self.cfg.build_timeout_minutes} min")
                continue
            kept.append(line)
        self.store.set_meta("retros", "\n".join(kept))

    def _retro_posted(self, n, body):
        verdict = "posted"
        found = VERDICT_RE.search(body)
        if found:
            verdict = found.group(1)
        self.store.set_meta(f"retro:{self.cfg.repo}#{n}", "done")
        self._safe(self.gh.add_label, n, self.cfg.label_needs_human)
        self.log(n, f"retrospective posted ({verdict})")
        self.notify(f"Epic #{n} retrospective: {verdict}. It is marked for you to close.")

    def _retro_unfinished(self, n, reason):
        """Mark the retrospective failed and tell a person. A later pass may try again."""
        key = f"retro:{self.cfg.repo}#{n}"
        if self.store.get_meta(key) == "failed":
            # A retry that could not start. The person was told at the first failure.
            print(f"{self.cfg.repo}#{n}: retrospective still not started ({reason})", flush=True)
            return
        self.store.set_meta(key, "failed")
        again = self._retro_sessions(n) < self.cfg.max_attempts
        text = (f"⚠️ The retrospective for this epic did not finish ({reason}). "
                + ("It will be tried again. " if again else "")
                + "It is marked for you to judge.")
        self._safe(self.gh.comment, n, text)
        self._safe(self.gh.add_label, n, self.cfg.label_needs_human)
        self.log(n, text)
        self.notify(f"Epic #{n} needs a human: the retrospective did not finish"
                    + ("; it will be tried again" if again else ""))

    def remember_board(self, epic, stories):
        """Keep this epic's stories, in the parent's order, for the dashboard."""
        if not self.cfg.bmad or not isinstance(epic, dict) or not isinstance(epic.get("number"), int):
            return
        key = f"board:{self.cfg.repo}"
        try:
            data = json.loads(self.store.get_meta(key) or "{}")
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        kept = [row for row in data.get("epics") or []
                if isinstance(row, dict) and row.get("issue") != epic["number"]]
        kept.append({
            "issue": epic["number"],
            "title": epic.get("title") or "",
            "seen_at": self.clock(),
            "stories": [{
                "issue": story["number"],
                "title": story.get("title") or "",
                "state": story.get("state") or "",
                "labels": sorted(label_names(story)),
            } for story in stories or []
                if isinstance(story, dict) and isinstance(story.get("number"), int)],
        })
        kept.sort(key=lambda row: row["issue"])
        self.store.set_meta(key, json.dumps({"epics": kept}, ensure_ascii=False))
        self._board_seen.add(epic["number"])

    def refresh_remembered_epics(self):
        """Re-read epics this pass did not open, a few at a time, so finished ones stay
        current and one that finished without its trigger label is still closed out."""
        if not self.cfg.bmad:
            return
        key = f"board:{self.cfg.repo}"
        try:
            data = json.loads(self.store.get_meta(key) or "{}")
        except ValueError:
            data = {}
        rows = data.get("epics") if isinstance(data, dict) else []
        if not isinstance(rows, list):
            rows = []
        seen = self._board_seen
        now = self.clock()
        known = {}
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("issue"), int):
                known[row["issue"]] = float(row.get("seen_at") or 0)
        for kind in ("epic_title:", "epic_note:"):
            prefix = f"{kind}{self.cfg.repo}#"
            for meta_key, value in self.store.meta_with_prefix(kind).items():
                if kind == "epic_note:" and not value:
                    continue
                if not meta_key.startswith(prefix):
                    continue
                num = meta_key[len(prefix):]
                if num.isdecimal():
                    known.setdefault(int(num), 0)
        due = sorted(n for n, seen_at in known.items()
                     if n not in seen and now - seen_at >= BOARD_EVERY)
        for n in due[:BOARD_PER_TICK]:
            try:
                epic = self.gh.issue(n)
                if not isinstance(epic, dict) or not isinstance(epic.get("number"), int):
                    continue
                subs = self.gh.sub_issues(n) or []
                self.remember_board(epic, subs)
                self.close_out(epic, subs)
            except Exception as e:
                print(f"board: epic #{n} not refreshed, will retry: {e!r}", flush=True)

    def epic_note(self, n, text, title=""):
        """Comment on the epic when its situation changes; True if it did.

        The title is saved for the dashboard. An unchanged wait does not post again.
        """
        if title:
            title_key = f"epic_title:{self.cfg.repo}#{n}"
            if self.store.get_meta(title_key) != title:
                self.store.set_meta(title_key, title)
        key = f"epic_note:{self.cfg.repo}#{n}"
        if self.store.get_meta(key) == text:
            return False
        self.store.set_meta(key, text)
        if text:
            self._safe(self.gh.comment, n, text)
            self.log(n, text)
        return bool(text)

    def set_status(self, n, label):
        """Move a BMad ticket to one status label (None: clear them, before closing)."""
        if not self.cfg.bmad:
            return
        for other in (self.cfg.label_backlog, self.cfg.label_in_progress, self.cfg.label_review):
            if other != label:
                self._safe(self.gh.remove_label, n, other)
        if label:
            self._safe(self.gh.add_label, n, label)

    def start(self, issue, last, epic=None):
        n, title = issue["number"], issue.get("title") or ""
        labels = label_names(issue)
        attempt = last["attempt"] + 1 if last and last["state"] == "failed" else 1
        prompt = prompts.build(self.cfg, n, title, issue.get("body"), epic)
        try:
            # A build refusal pauses the provider: it is rarely about one issue (a bad
            # model name or a disconnected repo refuses them all), and parking would
            # then empty the queue.
            name, launch = self._launch(self.route(labels), prompt, f"a build for #{n}",
                                        refusal_is_outage=True)
        except LaunchError:
            return False  # its provider is paused: the issue waits
        now = self.clock()
        run_id = self.store.create_run(
            now, repo=self.cfg.repo, issue=n, title=title, provider=name, state="building",
            attempt=attempt, external_id=launch.external_id, url=launch.url)
        self.record_session(run_id, n, name, "build", launch)
        self._safe(self.gh.add_label, n, self.cfg.label_building)
        self._safe(self.gh.remove_label, n, self.cfg.label_trigger)
        self._safe(self.gh.remove_label, n, self.cfg.label_needs_human)
        self.set_status(n, self.cfg.label_in_progress)
        if epic and self.cfg.label_backlog in label_names(epic):
            self.set_status(epic["number"], self.cfg.label_in_progress)
        where = f": {launch.url}" if launch.url.startswith("http") else ""
        self._safe(self.gh.comment, n,
                   f"🤖 Build started with `{name}` (attempt {attempt}/{self.cfg.max_attempts}){where}")
        self.log(n, f"build started with {name} (attempt {attempt}) {launch.url}")
        return True

    # ---- building: waiting for the agent to open a PR ----------------------

    def advance_building(self, run):
        n, now = run["issue"], self.clock()
        pr = self.gh.find_pr_for_issue(n, iso(run["launched_at"] - 60))
        provider = self.providers[run["provider"]]
        if not pr and hasattr(provider, "find_pr"):
            # The agent opened the PR itself and its description may lack `Closes #N`.
            pr = provider.find_pr(run["external_id"])
        if pr:
            self.store.update_run(run["id"], now, state="pr_open", pr=pr, pr_opened_at=now,
                                  note="waiting for CI")
            self.set_status(n, self.cfg.label_review)
            self.log(n, f"PR #{pr} opened")
            return
        # An exit fails the build only once it has lasted EXIT_GRACE_SECONDS. The cloud
        # providers report it from a status call, and a pull request opened as the
        # session's last act can show up a moment after the status has turned; failing
        # at once would start a second build next to that pull request. `None` (the
        # provider cannot say) is not an exit: the build timeout decides.
        if provider.exited(run["external_id"]):
            if run["exited_at"] is None:
                self.store.update_run(run["id"], now, exited_at=now)
            elif now - run["exited_at"] >= EXIT_GRACE_SECONDS:
                return self.fail(run, "the agent exited without opening a pull request")
        elif run["exited_at"] is not None:
            self.store.update_run(run["id"], now, exited_at=None)
        if now - run["launched_at"] > self.cfg.build_timeout_minutes * 60:
            self.fail(run, f"no pull request after {self.cfg.build_timeout_minutes} min")

    def fail(self, run, reason):
        """A build attempt produced no PR: retry, or park after max_attempts."""
        n = run["issue"]
        if run["attempt"] >= self.cfg.max_attempts:
            self.park(run, f"{reason} (attempt {run['attempt']}/{self.cfg.max_attempts})")
            return
        self.store.update_run(run["id"], self.clock(), state="failed", error=reason)
        self._safe(self.gh.remove_label, n, self.cfg.label_building)
        self._safe(self.gh.add_label, n, self.cfg.label_trigger)
        self._safe(self.gh.comment, n, f"❌ Build attempt {run['attempt']} failed: {reason}. Retrying.")
        self.log(n, f"attempt {run['attempt']} failed: {reason}; retrying")

    def park(self, run, reason):
        """Stop working on the issue and hand it to a human."""
        n = run["issue"]
        self.store.update_run(run["id"], self.clock(), state="needs_human", error=reason)
        self._safe(self.gh.remove_label, n, self.cfg.label_building)
        self._safe(self.gh.add_label, n, self.cfg.label_needs_human)
        self._safe(self.gh.comment, n,
                   f"🛑 Stopped: {reason}. Needs a human. Re-add `{self.cfg.label_trigger}` to retry.")
        self.log(n, f"needs human: {reason}")
        self.notify(f"#{n} needs a human: {reason}")

    # ---- pr_open: CI, review, merge ----------------------------------------

    def note(self, run, text):
        if run["note"] != text:
            self.store.update_run(run["id"], self.clock(), note=text)
            self.log(run["issue"], text)
            return True
        return False

    def _follows_ci(self, run):
        """Whether the builder reacts to CI on its own PR (no follow-up needed)."""
        return bool(getattr(self.providers.get(run["provider"]), "follows_ci", False))

    def wait_for_checks(self, run, sha):
        """`require_checks` is on and zero checks are reported: bound the wait, then park.

        Zero check-runs and zero statuses means CI never started (a GitHub Actions
        trigger gap), not a pending run. Waiting the full `pr_timeout` hides that, so
        once this state outlives `checks_timeout_minutes` the run is parked with a
        distinct reason instead of "not merged after 720 min". The clock restarts when
        the head commit changes, so a new push gets a fresh grace period.
        """
        now = self.clock()
        if run["checks_none_sha"] != sha:
            self.store.update_run(run["id"], now, checks_none_at=now, checks_none_sha=sha)
        elif now - run["checks_none_at"] > self.cfg.checks_timeout_minutes * 60:
            return self.park(run, f"CI never reported checks after "
                                  f"{self.cfg.checks_timeout_minutes} min")
        return self.note(run, "waiting for CI (no checks reported yet)")

    def advance_pr(self, run):
        n, pr_number, now = run["issue"], run["pr"], self.clock()
        pr = self.gh.pr(pr_number)
        if pr.get("merged"):
            return self.finish(run)
        if pr.get("state") != "open":
            return self.park(run, f"PR #{pr_number} was closed without merging")
        if now - run["pr_opened_at"] > self.cfg.pr_timeout_minutes * 60:
            return self.park(run, f"PR #{pr_number} not merged after "
                                  f"{self.cfg.pr_timeout_minutes} min ({run['note']})")
        if run["head_sha"] != pr["head"]["sha"]:
            # A push is the one sign of a working session that GitHub shows. It dates the
            # quiet period a follow-up waits for when the provider reports no status.
            self.store.update_run(run["id"], now, head_sha=pr["head"]["sha"], head_at=now)
            run = self.store.run(run["id"])
        if pr.get("draft"):
            if run["checks_none_at"] is not None:  # a draft pause must not count against CI
                self.store.update_run(run["id"], now, checks_none_at=None, checks_none_sha="")
            return self.note(run, "pull request is a draft; waiting for the agent to mark it ready")
        sha, branch = pr["head"]["sha"], pr["head"].get("ref", "")
        # `mergeable` is None while GitHub is still computing it (reading the pull request
        # starts that): wait and read it again next pass. Going on to CI and review here
        # could spend a review round, or an approval, on a head about to read `dirty`.
        if pr.get("mergeable") is None:
            return self.note(run, "waiting for GitHub to compute mergeability")
        # Only `dirty` is a conflict. `behind`, `blocked` and `unstable` merge cleanly.
        if pr.get("mergeable") is False and pr.get("mergeable_state") == "dirty":
            base = (pr.get("base") or {}).get("ref") or self.cfg.base_branch
            return self.resolve_conflict(run, sha, branch, base)
        checks, failed = self.gh.check_details(sha)
        if checks == "none" and not self.cfg.require_checks:
            checks = "passed"
        if checks == "none" and self.cfg.require_checks:
            return self.wait_for_checks(run, sha)
        if checks != "none" and run["checks_none_at"] is not None:
            self.store.update_run(run["id"], now, checks_none_at=None, checks_none_sha="")
        if checks == "failed" and self.rerun_ci(run, sha, failed):
            return
        if checks == "failed" and not self._follows_ci(run):
            return self.ask_builder(
                run, f"ci:{sha}", prompts.ci_failed(self.cfg, pr_number, branch, sha, failed),
                "failing CI", "CI failed; waiting for the agent to fix it")
        if checks == "passed" and run["rerun_sha"] == sha and run["rerun_failed"]:
            msg = (f"flaky CI on PR #{pr_number}: {run['rerun_failed']} failed, then passed "
                   "when run again. The test needs fixing.")
            self.store.update_run(run["id"], self.clock(), rerun_failed="")
            self.log(n, msg)
            self.notify(f"#{n}: {msg}")
        if checks != "passed":
            text = {"failed": "CI failed; waiting for the agent to fix it"}.get(checks, "waiting for CI")
            return self.note(run, text)
        if not self.cfg.review_enabled:
            return self.merge(run, sha)
        if run["review_sha"] != sha:
            return self.request_review(run, sha)
        verdict, review = self.gh.find_verdict_post(
            pr_number, run["review_token"], self.cfg.verdict_authors.get(run["review_provider"]))
        if verdict == "approve":
            return self.merge(run, sha)
        if verdict == "request_changes":
            return self.ask_builder(
                run, f"review:{sha}", prompts.changes_requested(self.cfg, pr_number, branch, review),
                "changes requested by its review",
                "changes requested; waiting for the agent to push fixes")
        if now - run["review_at"] > self.cfg.review_timeout_minutes * 60:
            self.log(n, "review timed out; requesting a new one")
            self.request_review(run, sha, counts=False)

    def resolve_conflict(self, run, sha, branch, base):
        """The PR conflicts with its base branch: ask the builder to resolve it.

        Checked before CI and review. GitHub starts no pull-request workflow for a head
        it cannot merge, so a conflict that predates CI used to be parked as "CI never
        reported checks", and one that came after CI spent a review and an approval on
        a PR that then failed to merge. The builder gets one follow-up per head commit:
        resolving the conflict takes a push, and a new head that still conflicts is
        asked about again. A builder that cannot be sent a follow-up (the local runner)
        is parked at once, as is one whose provider refuses it (`follow_up`): nobody
        else would resolve it.
        The "no checks" clock is cleared, as for a draft, so the wait for the agent does
        not count against CI and the resolved head gets a fresh grace period.
        """
        n, where = run["pr"], f"merge conflicts with `{base}`"
        if not hasattr(self.providers.get(run["provider"]), "follow_up"):
            return self.park(run, f"PR #{n} has {where} and the {run['provider']} builder "
                                  "cannot be sent a follow-up to resolve them")
        if run["checks_none_at"] is not None:
            self.store.update_run(run["id"], self.clock(), checks_none_at=None, checks_none_sha="")
        prompt = prompts.merge_conflict(self.cfg, run["issue"], n, branch, base)
        return self.ask_builder(run, f"conflict:{sha}", prompt, where,
                                f"{where}; waiting for the agent to resolve them")

    def rerun_ci(self, run, sha, failed):
        """Run failed CI jobs once more before telling the builder. True while that is pending.

        A flaky test is not the agent's to fix: told about it, an agent changes unrelated
        code to make it pass. Only builders that are sent follow-ups get this, and a
        provider that reacts to CI on its own PR (Claude) does not.
        """
        provider = self.providers.get(run["provider"])
        if not self.cfg.rerun_failed_ci or not hasattr(provider, "follow_up") \
                or getattr(provider, "follows_ci", False):
            return False
        if run["rerun_sha"] == sha:
            # GitHub takes a moment to list the new runs; until then the old failure shows.
            # rerun_failed is empty when there was nothing to re-run.
            return bool(run["rerun_failed"]) and \
                self.clock() - (run["rerun_at"] or 0) < RERUN_GRACE_SECONDS
        names = ", ".join(f"`{f}`" for f in failed[:10]) or "CI"
        try:
            count = self.gh.rerun_failed(sha)
        except GitHubError as e:
            print(f"#{run['issue']}: re-run failed: {e}", flush=True)
            count = 0
        self.store.update_run(run["id"], self.clock(), rerun_sha=sha, rerun_at=self.clock(),
                              rerun_failed=names if count else "")
        if not count:
            return False  # not GitHub Actions, or nothing to re-run: tell the agent now
        self.note(run, f"CI failed ({names}); running the failed jobs once more")
        return True

    def ask_builder(self, run, key, text, problem, waiting):
        """Send the builder a follow-up about `problem`, and note what the run waits for.

        `waiting` is the note once the follow-up has been sent. A follow-up that is held
        back says why instead, so a pull request that then times out names the cause.
        A refused one has parked the run: its note is left alone.
        """
        outcome, why = self.follow_up(run, key, text, problem)
        if outcome == PARKED:
            return None
        return self.note(run, f"{problem}; the follow-up waits: {why}" if outcome == HELD else waiting)

    def follow_up(self, run, key, text, problem):
        """Send the builder one follow-up per event (`key`: kind and head commit).

        A Claude session reacts to CI on its own PR (follows_ci) but not to a review
        verdict or a merge conflict, and it cannot be resumed: its follow-up is a fresh
        session on the same branch. A Cursor agent stops when its run ends, so CI
        failures, review findings and conflicts are all sent to it as a new run.

        Returns (outcome, why), the same for every kind of follow-up:
          SENT    sent now or on an earlier pass, or the builder takes no follow-ups.
          HELD    not sent, and tried again on the next pass: an earlier session of this
                  run may still be writing to the branch (`builder_at_work`), the agent
                  is busy (HTTP 409), or the provider could not be reached.
          PARKED  the provider refused it (HTTP 400, 404, 422, or an archived agent): the
                  agent is gone, or will never take this follow-up, and nobody else would
                  act on the problem. The run is handed to a person at once instead of
                  waiting out `pr_timeout_minutes`.
        """
        provider, name = self.providers.get(run["provider"]), run["provider"]
        if run["followup_key"] == key or not hasattr(provider, "follow_up"):
            return SENT, ""
        what = FOLLOW_UPS[key.split(":")[0]]
        why = self.builder_at_work(run, provider)
        if why:
            return HELD, why
        try:
            result = provider.follow_up(run["external_id"], text)
        except Busy:
            return HELD, f"the {name} agent is still busy with an earlier run"
        except Refused as e:
            self.store.update_run(run["id"], self.clock(), followup_key=key)
            self.park(run, f"PR #{run['pr']} has {problem} and the {name} agent refused the "
                           f"{what} follow-up ({str(e)[:160]})")
            return PARKED, ""
        except LaunchError as e:
            print(f"#{run['issue']}: follow-up failed, will retry: {e}", flush=True)
            return HELD, f"the {name} agent could not be reached"
        fields, where = {"followup_key": key, "followup_at": self.clock()}, ""
        if isinstance(result, Launch):
            self.record_session(run["id"], run["issue"], name, "follow_up", result)
            if result.url.startswith("http"):
                where = " " + result.url
            sessions = run["followup_sessions"].split()
            if result.external_id and result.external_id not in (run["external_id"], *sessions):
                fields["followup_sessions"] = " ".join([*sessions, result.external_id])
        self.store.update_run(run["id"], self.clock(), **fields)
        self.log(run["issue"], f"sent the {what} to the {name} agent{where}")
        return SENT, ""

    def builder_at_work(self, run, provider):
        """Why a follow-up must wait for an earlier session of this run; "" when it need not.

        A follow-up starts a new writer on the pull request's branch, and two at once
        overwrite each other's pushes. So every session this run has started as a
        builder (the build, and each fresh session a follow-up started) must have
        exited first. A session that reacts to its pull request can come back to work,
        which is why the earlier ones are asked again each time.

        When the provider cannot say (`exited` is None), the branch itself is the
        evidence: no follow-up sent and no push seen for `followup_quiet_minutes`.
        That is a guess with two known errors: a session that works longer than that
        without pushing is taken for finished, and a finished one still delays the
        follow-up by the full period. A provider that itself refuses a second active
        run (`one_run_at_a_time`, HTTP 409) needs no such wait.
        """
        if not hasattr(provider, "exited"):
            return ""
        name, unknown = run["provider"], False
        for session in dict.fromkeys([run["external_id"], *run["followup_sessions"].split()]):
            exited = provider.exited(session)
            if exited is None:
                unknown = True
            elif not exited:
                return f"an earlier {name} session is still at work on the branch"
        if unknown and not getattr(provider, "one_run_at_a_time", False):
            quiet_since = max(run["head_at"] or 0, run["followup_at"] or 0)
            if self.clock() - quiet_since < self.cfg.followup_quiet_minutes * 60:
                return (f"{name} does not say whether its earlier session is still at work, so "
                        f"the branch must stay quiet for {self.cfg.followup_quiet_minutes} min")
        return ""

    def request_review(self, run, sha, *, counts=True):
        """Start a review of `sha`. A timed-out review is replaced in place (`counts=False`)."""
        n = run["issue"]
        if counts and run["review_rounds"] >= self.cfg.max_review_rounds:
            return self.park(run, f"PR #{run['pr']} still not approved after "
                                  f"{run['review_rounds']} review rounds")
        token = secrets.token_hex(8)
        prompt = prompts.review(self.cfg, n, run["pr"], sha, token)
        names = self.reviewers_for(run["provider"])
        try:
            name, launch = self._launch(names, prompt, f"a review for PR #{run['pr']}", pr=run["pr"])
        except LaunchError as e:
            if e.refused:
                return self.park(run, f"no provider would start a review of PR #{run['pr']} ({e})")
            return self.note(run, f"review waiting for a provider ({e})")
        if name != names[0]:
            same = " (the provider that built it: no other could)" if name == run["provider"] else ""
            self.log(n, f"review handed to {name}{same}; {names[0]} could not take it")
        rounds = run["review_rounds"] + (1 if counts else 0)
        self.store.update_run(run["id"], self.clock(), review_sha=sha, review_token=token,
                              review_provider=name, review_url=launch.url,
                              review_at=self.clock(), review_rounds=rounds,
                              note=f"review {rounds} in progress ({name})")
        self.record_session(run["id"], n, name, "review", launch)
        self.log(n, f"review {rounds} of {sha[:7]} started with {name} {launch.url}")

    def merge(self, run, sha):
        if self.approver and run["approved_sha"] != sha:
            try:
                self.approver.approve(
                    self.cfg.repo, run["pr"], sha,
                    f"Approved by the agent harness: CI passed and the independent review "
                    f"({run['review_provider']}) approved commit {sha[:7]}.")
            except GitHubError as e:
                return self.note(run, f"approval failed: {str(e)[-200:]}")
            self.store.update_run(run["id"], self.clock(), approved_sha=sha)
        try:
            self.gh.merge(run["pr"], sha, self.cfg.merge_method)
        except GitHubError as e:
            if self.note(run, f"merge blocked: {str(e)[-200:]}"):
                self._safe(self.gh.comment, run["pr"],
                           f"⚠️ CI and review passed but the merge was refused. If `{self.cfg.base_branch}` "
                           "has moved, please update this branch.")
            return
        self.finish(run)

    def finish(self, run):
        n = run["issue"]
        self.store.update_run(run["id"], self.clock(), state="merged", note="")
        self._safe(self.gh.remove_label, n, self.cfg.label_building)
        self.set_status(n, None)
        self._safe(self.gh.close_issue, n)
        self.log(n, f"PR #{run['pr']} merged")
        if self.cfg.notify_on_merge:
            self.notify(f"#{n} merged (PR #{run['pr']}, built by {run['provider']})")

    # ---- what each session cost --------------------------------------------

    def refresh_subscription(self):
        """Read the Claude plan bars, at most once every ten minutes."""
        reader = getattr(self, "subscription_reader", None)
        if reader is None:
            return
        previous = self._subscription_stored()
        if previous and self.clock() - (previous.get("fetched_at") or 0) < SUBSCRIPTION_EVERY:
            return
        report = reader()
        if not isinstance(report, dict):
            return
        if report.get("keep") and previous:
            report = {**previous, "error": report.get("error") or previous.get("error") or ""}
        report.pop("keep", None)
        report["fetched_at"] = self.clock()
        self.store.set_meta("subscription_usage", json.dumps(report))

    def _subscription_stored(self):
        raw = self.store.get_meta("subscription_usage")
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def record_session(self, run_id, issue, provider, role, launch):
        """Remember a session the harness just started, before its cost is known."""
        if launch is None or not launch.external_id:
            return
        url = launch.url or ""
        if provider == "cursor" and not url.startswith("http"):
            url = f"https://cursor.com/agents/{launch.external_id}"
        model = _launched_model(self.cfg.providers.get(provider))
        self.store.ensure_cost(
            self.clock(), provider=provider, external_id=launch.external_id,
            part_id=launch.part_id or "", run_id=run_id, repo=self.cfg.repo, issue=issue,
            role=role, url=url, model=model,
            status="unreported" if provider == "claude" else "pending",
            note=CLAUDE_UNREPORTED if provider == "claude" else "")

    def backfill_costs(self):
        """One line for every session a past event already named.

        Follow-ups sent before their session id was logged have nothing to recover.
        A line recorded since then is left alone.
        """
        for event in self.store.linked_events(self.cfg.repo):
            found = sessions_in_message(event["message"])
            if not found:
                continue
            role, provider, url = found
            external_id = external_id_from_url(provider, url)
            if not external_id:
                continue
            run = self.store.last_run(self.cfg.repo, event["issue"]) if event["issue"] else None
            self.store.ensure_cost(
                self.clock(), provider=provider, external_id=external_id, part_id="",
                run_id=run["id"] if run else None,
                repo=self.cfg.repo, issue=event["issue"], role=role, url=url,
                status="unreported" if provider == "claude" else "pending",
                note=CLAUDE_UNREPORTED if provider == "claude" else "")

    def refresh_costs(self):
        """Fill in dollar amounts for sessions whose provider will report them."""
        now = self.clock()
        self._fill_cursor_models(now)
        groups = {}
        for row in self.store.costs():
            groups.setdefault((row["provider"], row["external_id"]), []).append(row)
        due = []
        for key, rows in groups.items():
            if key[0] not in ("cursor", "local"):
                continue
            action, stale = self._cost_action(rows, now)
            if stale:
                self._cost_give_up(stale, now)
            if action == "price":
                due.append((key, rows))
        due.sort(key=lambda item: self._cost_rank(item[1]))
        for (provider, _external_id), rows in due[:COST_READS_PER_TICK]:
            try:
                if provider == "cursor":
                    self._price_cursor(rows, now)
                else:
                    self._price_local(rows, now)
            except Exception as e:
                print(f"costs: {provider} {_external_id}: {e!r}", flush=True)

    def _cost_action(self, rows, now):
        """('price'|'skip', pending rows that have waited long enough to give up on)."""
        pending = [row for row in rows if row["status"] == "pending"]
        fresh = [row for row in pending if now - (row["created_at"] or 0) < COST_PENDING_FOR]
        stale = [row for row in pending if row not in fresh]
        open_line = any(row["status"] in ("pending", "known") for row in rows)
        active = any(row["run_state"] in ("building", "pr_open") for row in rows)
        settling = any(
            row["status"] == "known" and row["run_updated"]
            and now - row["run_updated"] < COST_SETTLE_FOR for row in rows)
        return ("price" if open_line and (fresh or active or settling) else "skip"), stale

    def _cost_rank(self, rows):
        active = any(row["run_state"] in ("building", "pr_open") for row in rows)
        pending = any(row["status"] == "pending" for row in rows)
        return (0 if active else 1, 0 if pending else 1, min(row["created_at"] or 0 for row in rows))

    def _cost_give_up(self, rows, now):
        for row in rows:
            self.store.upsert_cost(
                now, provider=row["provider"], external_id=row["external_id"],
                part_id=row["part_id"], status="unreported",
                note="No cost was reported for this session.")

    def label_past_claude_models(self, now):
        """Name Claude sessions saved before the routine's model was written down.

        Applied once. A session started after that keeps the model recorded at launch,
        and a later change of `previous_model` does not rewrite it.
        """
        past = (self.cfg.providers.get("claude") or {}).get("previous_model") or ""
        if not past or self.store.get_meta("claude_previous_model"):
            return
        for row in self.store.costs():
            if row["provider"] == "claude" and row["status"] != "agent" and not row["model"]:
                self.store.upsert_cost(
                    now, provider=row["provider"], external_id=row["external_id"],
                    part_id=row["part_id"], model=past)
        self.store.set_meta("claude_previous_model", past)

    def _fill_cursor_models(self, now):
        """Cursor's usage API does not name the model, so keep the one this harness launched."""
        model = (self.cfg.providers.get("cursor") or {}).get("model") or ""
        if not model:
            return
        for row in self.store.costs():
            if row["provider"] == "cursor" and row["status"] != "agent" and not row["model"]:
                self.store.upsert_cost(
                    now, provider=row["provider"], external_id=row["external_id"],
                    part_id=row["part_id"], model=model)

    def _price_cursor(self, rows, now):
        provider = self.providers.get("cursor")
        if provider is None or not hasattr(provider, "usage"):
            return
        parent = next((row for row in rows if row["part_id"] == ""), rows[0])
        try:
            payload = provider.usage(parent["external_id"])
        except LaunchError as e:
            self._cost_read_failed(rows, now, e)
            return
        lines = cursor_lines(payload)
        if not lines:
            return
        if len(lines) == 1 and not lines[0]["part_id"]:
            self._write_cost(parent, lines[0], parent["role"], now)
            return
        known = {row["part_id"]: row["role"] for row in rows if row["part_id"]}
        roles = assign_roles(parent["role"] if parent["part_id"] == "" else rows[0]["role"],
                             known, [line["part_id"] for line in lines])
        by_part = {row["part_id"]: row for row in rows}
        for line in lines:
            self._write_cost(by_part.get(line["part_id"], parent), line, roles[line["part_id"]], now)
        if any(line["part_id"] for line in lines):
            # The empty part is the agent itself, not a charge of its own.
            self.store.upsert_cost(
                now, provider=parent["provider"], external_id=parent["external_id"], part_id="",
                role=parent["role"] if parent["part_id"] == "" else "build",
                status="agent", charged_usd=None, list_usd=None, note="")

    def _price_local(self, rows, now):
        parent = next((row for row in rows if row["part_id"] == ""), rows[0])
        workdir = (self.cfg.providers.get("local") or {}).get("workdir")
        text = read_run_log(parent["url"], workdir)
        parsed = local_log_cost(text) if text else None
        if not parsed:
            return
        self._write_cost(parent, parsed, parent["role"], now)

    def _write_cost(self, row, line, role, now):
        fields = {
            "run_id": row["run_id"], "repo": row["repo"] or self.cfg.repo, "issue": row["issue"],
            "role": role, "url": row["url"], "status": line["status"], "basis": line.get("basis", ""),
            "charged_usd": line.get("charged_usd"), "list_usd": line.get("list_usd"),
            "note": line.get("note") or "",
        }
        if line.get("model"):
            fields["model"] = line["model"]
        if line.get("detail"):
            fields["detail"] = line["detail"]
        for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                    "reasoning_tokens"):
            if key in line:
                fields[key] = line[key]
        self.store.upsert_cost(now, provider=row["provider"], external_id=row["external_id"],
                               part_id=line.get("part_id", row["part_id"]), **fields)

    def _cost_read_failed(self, rows, now, error):
        message = str(error)[:200]
        lost = message.startswith(("HTTP 404", "HTTP 403"))
        for row in rows:
            if row["status"] in ("known", "agent"):
                continue
            self.store.upsert_cost(
                now, provider=row["provider"], external_id=row["external_id"],
                part_id=row["part_id"],
                status="unreported" if lost else row["status"], note=message)
