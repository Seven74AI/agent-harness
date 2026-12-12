import json
import random

import pytest

from harness.config import Config
from harness.engine import Engine, blockers
from harness.github import VERDICT_RE, GitHubError, closing_re
from harness.providers import Busy, Launch, LaunchError, Refused
from harness.store import Store


class FakeGitHub:
    def __init__(self):
        self.issues = {}      # n -> {"number", "title", "body", "labels": set, "open": bool}
        self.prs = {}         # n -> {"issue", "sha", "state", "merged", "checks", "comments"}
        self.comments = []
        self.merge_error = None
        self.files = {}
        self.rerun_count = 0    # workflow runs a re-run would start (0: not GitHub Actions)
        self.reruns = []
        self.subs = {}        # epic -> [story numbers], in the epic's order
        self.blocks = {}      # n -> [numbers it is blocked by], GitHub's relation
        self.deletion_prs = []

    def add_issue(self, n, body="Do the thing.", labels=("ready-for-agent",)):
        self.issues[n] = {"number": n, "title": f"Issue {n}", "body": body,
                          "labels": set(labels), "open": True}

    def open_pr(self, n, issue, sha="aaa1111", checks="passed"):
        self.prs[n] = {"issue": issue, "sha": sha, "state": "open", "merged": False,
                       "checks": checks, "comments": []}

    def repo_file(self, path):
        return self.files.get(path)

    def issues_with_label(self, label):
        return [{**i, "labels": [{"name": l} for l in i["labels"]]}
                for _, i in sorted(self.issues.items()) if i["open"] and label in i["labels"]]

    def _view(self, n):
        i = self.issues[n]
        return {**i, "labels": [{"name": l} for l in i["labels"]],
                "state": "open" if i["open"] else "closed"}

    def sub_issues(self, n):
        return [self._view(s) for s in self.subs.get(n, [])]

    def parent(self, n):
        return next((self._view(e) for e, subs in self.subs.items() if n in subs), None)

    def issue(self, n):
        return self._view(n)

    def open_blockers(self, n):
        return [b for b in self.blocks.get(n, []) if self.issues[b]["open"]]

    def issue_is_open(self, n):
        return self.issues[n]["open"]

    def add_label(self, n, label):
        self.issues[n]["labels"].add(label)

    def remove_label(self, n, label):
        self.issues[n]["labels"].discard(label)

    def comment(self, n, body):
        self.comments.append((n, body))

    def issue_comments(self, n):
        return [body for num, body in self.comments if num == n]

    def close_issue(self, n):
        self.issues[n]["open"] = False

    def find_pr_for_issue(self, issue, since_iso):
        return next((n for n, p in self.prs.items()
                     if p["issue"] == issue and p["state"] == "open"), None)

    def pr(self, n):
        p = self.prs[n]
        return {"merged": p["merged"], "state": p["state"], "head": {"sha": p["sha"], "ref": f"agent/{n}"},
                "base": {"ref": "main"}, "draft": p.get("draft", False),
                "mergeable": p.get("mergeable", True),
                "mergeable_state": p.get("mergeable_state", "clean")}

    def conflict(self, n, conflicted=True):
        """`main` moved under the PR (or the agent resolved it), as GitHub reports it."""
        self.prs[n].update(mergeable=not conflicted,
                           mergeable_state="dirty" if conflicted else "clean")

    def check_details(self, sha):
        state = next(p["checks"] for p in self.prs.values() if p["sha"] == sha)
        return state, (["tests"] if state == "failed" else [])

    def rerun_failed(self, sha):
        self.reruns.append(sha)
        return self.rerun_count

    def find_verdict_post(self, pr, token, authors=None):
        for entry in self.prs[pr]["comments"]:
            author, body = entry if isinstance(entry, tuple) else ("cursor[bot]", entry)
            if authors and author.lower() not in {a.lower() for a in authors}:
                continue
            for verdict, found in VERDICT_RE.findall(body):
                if found == token:
                    return verdict, body
        return None, ""

    def open_deletion_pr(self, paths, branch, base, title, body):
        n = 800 + len(self.deletion_prs) + 1
        self.deletion_prs.append(
            {"number": n, "paths": list(paths), "branch": branch, "base": base, "title": title, "body": body})
        self.open_pr(n, issue=0, sha=f"audit{n}", checks="pending")
        self.prs[n]["paths"] = list(paths)
        return n

    def merge(self, pr, sha, method):
        if self.merge_error:
            raise GitHubError(self.merge_error)
        assert self.prs[pr]["sha"] == sha
        self.prs[pr].update(merged=True, state="closed")
        for path in self.prs[pr].get("paths") or []:
            self.files.pop(path, None)


class FakeProvider:
    def __init__(self, name):
        self.name, self.launches, self.error, self.dead = name, [], None, False
        self.refuse = None     # message: refuse this request (HTTP 400) without an outage
        self.status = {}       # session id -> what exited() answers (None: cannot say)
        self.pr_open = lambda external_id: False    # set by the Harness

    def launch(self, prompt, pr=None):
        if self.refuse:
            from harness.providers import Refused
            raise Refused(self.refuse)
        if self.error:
            raise LaunchError(self.error)
        self.launches.append((prompt, pr))
        return Launch(f"{self.name}-{len(self.launches)}", f"https://example.test/{self.name}")

    def exited(self, external_id):
        """A build session is at work until its issue has a pull request, unless a test
        says otherwise in `status` (or `dead`: every session has exited)."""
        if external_id in self.status:
            return self.status[external_id]
        return self.dead or self.pr_open(external_id)


class FollowingProvider(FakeProvider):
    """Like the Cursor agent: stops after its run, so it is sent follow-ups."""

    one_run_at_a_time = True

    def __init__(self, name):
        super().__init__(name)
        self.followups, self.busy, self.pr_number = [], False, None
        self.fail = None       # message: the follow-up call fails (an outage)

    def follow_up(self, external_id, text):
        if self.busy:
            raise Busy("HTTP 409: agent_busy")
        if self.refuse:
            raise Refused(self.refuse)
        if self.fail:
            raise LaunchError(self.fail)
        self.followups.append((external_id, text))

    def find_pr(self, external_id):
        return self.pr_number


class Harness:
    def __init__(self, tmp_path, repo="o/r", store=None, approving=False, **overrides):
        self.now = 1_000_000.0
        self.cfg = Config(repo=repo, state_dir=str(tmp_path), weights={"claude": 100, "cursor": 0},
                          **overrides)
        self.gh = FakeGitHub()
        self.claude, self.local = FakeProvider("claude"), FakeProvider("local")
        self.cursor = FollowingProvider("cursor")
        self.providers = {"claude": self.claude, "cursor": self.cursor, "local": self.local}
        self.store = store or Store(":memory:")
        self.notes = []
        self.approvals = []
        self.engine = Engine(self.cfg, self.store, self.gh, self.providers, clock=lambda: self.now,
                             rng=random.Random(1), notifier=self.notes.append,
                             approver=self if approving else None)
        self.engine.subscription_reader = None   # tests must not call the live usage endpoint

    def approve(self, *args, **kwargs):
        """As approver: (repo, pr, sha, body). As test helper: (pr, verdict='approve')."""
        if len(args) + len(kwargs) >= 4:
            return self.approve_as_app(*args, **kwargs)
        return self.post_verdict(*args, **kwargs)

    def approve_as_app(self, repo, pr, sha, body):
        if self.approval_error:
            raise GitHubError(self.approval_error)
        self.approvals.append((repo, pr, sha))

    approval_error = None



    def tick(self, minutes=0):
        self.now += minutes * 60
        for name, provider in self.providers.items():
            if isinstance(provider, FakeProvider):
                provider.pr_open = lambda external_id, name=name: self.pr_open(name, external_id)
        self.engine.tick()

    def pr_open(self, provider, external_id):
        """Whether the issue this session builds has a pull request: its work is done."""
        row = self.store.db.execute(
            "SELECT issue FROM runs WHERE repo = ? AND provider = ? AND external_id = ? "
            "ORDER BY id DESC LIMIT 1", (self.cfg.repo, provider, external_id)).fetchone()
        return bool(row) and any(p["issue"] == row["issue"] for p in self.gh.prs.values())

    def last(self, issue):
        return self.store.last_run("o/r", issue)

    def state(self, issue):
        return self.store.last_run("o/r", issue)["state"]

    def post_verdict(self, pr, verdict="approve"):
        token = self.last(self.gh.prs[pr]["issue"])["review_token"]
        self.gh.prs[pr]["comments"].append(f"Looks fine.\nharness-verdict: {verdict} {token}")


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


def test_happy_path_builds_reviews_and_merges(h):
    h.gh.add_issue(1)
    h.tick()
    assert h.state(1) == "building"
    assert h.gh.issues[1]["labels"] == {"agent-building"}
    assert len(h.claude.launches) == 1 and "Closes #1" in h.claude.launches[0][0]

    h.gh.open_pr(10, issue=1, checks="pending")
    h.tick()
    assert h.state(1) == "pr_open"
    h.tick()
    assert h.cursor.launches == []          # no review while CI is pending

    h.gh.prs[10]["checks"] = "passed"
    h.tick()
    assert len(h.cursor.launches) == 1      # the provider that did not build reviews
    assert h.cursor.launches[0][1] == 10
    h.tick()
    assert not h.gh.prs[10]["merged"]       # no verdict yet

    h.approve(10)
    h.tick()
    assert h.gh.prs[10]["merged"] and h.state(1) == "merged"
    assert not h.gh.issues[1]["open"] and h.gh.issues[1]["labels"] == set()


def test_verdict_needs_the_review_token(h):
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1)
    h.tick(); h.tick()
    h.gh.prs[10]["comments"].append("harness-verdict: approve deadbeefdeadbeef")
    h.tick()
    assert not h.gh.prs[10]["merged"]


def test_blocked_issue_does_not_block_the_queue(h):
    h.gh.add_issue(1, body="Blocked by #2")
    h.gh.add_issue(2, labels=())            # open, not ready
    h.gh.add_issue(3)
    h.tick()
    assert h.last(1) is None
    assert h.state(3) == "building"


def test_concurrency_cap(h):
    for n in (1, 2, 3):
        h.gh.add_issue(n)
    h.tick()
    assert len(h.claude.launches) == 2 and h.last(3) is None


def test_provider_outage_pauses_without_consuming_attempts(h):
    h.gh.add_issue(1)
    h.gh.add_issue(2)
    h.claude.error = "HTTP 401: token expired"
    h.tick()
    assert h.last(1) is None and h.last(2) is None
    assert h.gh.issues[1]["labels"] == {"ready-for-agent"}
    assert len(h.notes) == 1 and "paused" in h.notes[0]

    h.claude.error = None
    h.tick(minutes=5)
    assert h.last(1) is None      # still paused
    h.tick(minutes=11)
    assert h.last(1)["attempt"] == 1


def test_fallback_uses_the_other_provider(tmp_path):
    h = Harness(tmp_path, fallback=True)
    h.gh.add_issue(1)
    h.claude.error = "HTTP 503"
    h.tick()
    assert h.last(1)["provider"] == "cursor"


def test_build_timeout_retries_then_parks(h):
    h.gh.add_issue(1)
    h.tick()
    h.tick(minutes=181)                     # times out, and the same tick relaunches
    assert h.state(1) == "building" and h.last(1)["attempt"] == 2
    assert len(h.claude.launches) == 2
    h.tick(minutes=181)
    assert h.state(1) == "needs_human"
    assert h.gh.issues[1]["labels"] == {"needs-human"}
    assert any("needs a human" in n for n in h.notes)

    h.gh.add_label(1, "ready-for-agent")    # human re-arms: counter resets
    h.tick()
    assert h.state(1) == "building" and h.last(1)["attempt"] == 1
    assert "needs-human" not in h.gh.issues[1]["labels"]


def test_changes_requested_then_fixed(h):
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1)
    h.tick(); h.tick()
    h.approve(10, "request_changes")
    h.tick(); h.tick()
    assert len(h.cursor.launches) == 1 and not h.gh.prs[10]["merged"]

    h.gh.prs[10]["sha"] = "bbb2222"         # the builder pushed a fix
    h.tick()
    assert len(h.cursor.launches) == 2
    h.tick()
    assert not h.gh.prs[10]["merged"]       # the old verdict token no longer counts
    h.approve(10)
    h.tick()
    assert h.gh.prs[10]["merged"]


def test_bmad_build_prompt_asks_for_deferred_leftovers():
    from harness.config import Config
    from harness.prompts import build
    on = build(Config(state_dir="/tmp", repo="o/r", bmad=True), 1, "T", "body")
    off = build(Config(state_dir="/tmp", repo="o/r", bmad=False), 1, "T", "body")
    assert "## Deferred" in on and "None." in on
    assert "## Deferred" not in off


def test_a_timed_out_review_does_not_use_up_a_round(tmp_path):
    h = Harness(tmp_path, max_review_rounds=2)
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1)
    h.tick(); h.tick()
    assert h.last(1)["review_rounds"] == 1
    h.tick(minutes=61)
    assert h.state(1) == "pr_open" and h.last(1)["review_rounds"] == 1
    assert len(h.cursor.launches) == 2
    h.approve(10, "request_changes")
    h.tick()
    h.gh.prs[10]["sha"] = "bbb2222"
    h.tick()
    assert h.state(1) == "pr_open" and h.last(1)["review_rounds"] == 2


def test_review_rounds_are_capped(tmp_path):
    h = Harness(tmp_path, max_review_rounds=1)
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1)
    h.tick(); h.tick()
    h.gh.prs[10]["sha"] = "bbb2222"
    h.tick()
    assert h.state(1) == "needs_human"


def test_pr_closed_or_stuck_goes_to_a_human(h):
    h.gh.add_issue(1)
    h.gh.add_issue(2)
    h.tick()
    h.gh.open_pr(10, issue=1)
    h.gh.open_pr(20, issue=2, checks="failed")
    h.tick()
    h.gh.prs[10]["state"] = "closed"
    h.tick()
    assert h.state(1) == "needs_human"
    h.tick(minutes=721)
    assert h.state(2) == "needs_human"


def test_merge_refusal_is_reported_once(h):
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1)
    h.tick(); h.tick()
    h.approve(10)
    h.gh.merge_error = "405 not mergeable"
    h.tick(); h.tick()
    assert sum(1 for n, _ in h.gh.comments if n == 10) == 1
    h.gh.merge_error = None
    h.tick()
    assert h.state(1) == "merged"


def test_local_label_routes_to_the_vps_and_detects_exit(h):
    h.gh.add_issue(1, labels=("ready-for-agent", "runner:vps"))
    h.tick()
    assert h.last(1)["provider"] == "local"
    h.local.dead = True
    h.tick()                                # seen exited: its PR may still appear
    assert h.state(1) == "building" and h.last(1)["attempt"] == 1
    h.tick(minutes=5)                       # attempt 1 fails, attempt 2 starts
    assert h.last(1)["attempt"] == 2
    h.tick()
    h.tick(minutes=5)
    assert h.state(1) == "needs_human"
    assert "exited without opening" in h.last(1)["error"]


def test_a_pull_request_that_appears_after_the_exit_is_not_a_failed_build(h):
    h.gh.add_issue(1, labels=("ready-for-agent", "runner:vps"))
    h.tick()
    h.local.dead = True
    h.tick(); h.tick(minutes=4)
    assert h.state(1) == "building" and h.last(1)["exited_at"] is not None
    h.gh.open_pr(10, 1)                     # opened as the session's last act
    h.tick(minutes=4)
    assert h.state(1) == "pr_open" and h.last(1)["attempt"] == 1


def test_a_session_that_comes_back_to_work_restarts_the_exit_grace(h):
    h.gh.add_issue(1)
    h.tick()
    h.claude.status["claude-1"] = True      # the worker went away...
    h.tick(); h.tick(minutes=4)
    h.claude.status["claude-1"] = False     # ...and came back
    h.tick(minutes=4)
    assert h.state(1) == "building" and h.last(1)["exited_at"] is None
    h.claude.status["claude-1"] = True
    h.tick(minutes=4)                       # the grace period starts over
    assert h.state(1) == "building" and h.last(1)["attempt"] == 1
    h.tick(minutes=5)
    assert h.last(1)["attempt"] == 2


def test_a_provider_that_cannot_say_leaves_the_build_to_its_timeout(h):
    h.gh.add_issue(1)
    h.tick()
    h.claude.status["claude-1"] = None
    h.tick(minutes=60); h.tick(minutes=60)
    assert h.state(1) == "building" and h.last(1)["attempt"] == 1
    h.tick(minutes=61)
    assert h.last(1)["attempt"] == 2 and "no pull request after" in h.store.run(1)["error"]


def test_weights_and_forced_label(h):
    assert h.engine.route([]) == ["claude"]
    assert h.engine.route(["agent:cursor"]) == ["cursor"]
    h.cfg.weights = {"claude": 50, "cursor": 50}
    picks = {h.engine.route([])[0] for _ in range(50)}
    assert picks == {"claude", "cursor"}
    assert h.engine.reviewer_for("cursor") == "claude"


def test_parsers():
    assert blockers("Blocked by #4 and https://github.com/o/r/issues/7\nsee #9") == {4, 7}
    assert closing_re(12).search("Closes #12") and not closing_re(12).search("Closes #123")


def test_repos_share_one_store_and_one_capacity(tmp_path):
    a = Harness(tmp_path, repo="o/a")
    b = Harness(tmp_path, repo="o/b", store=a.store)
    for n in (1, 2):
        a.gh.add_issue(n)
    b.gh.add_issue(1)
    a.tick()
    b.tick()
    assert len(a.claude.launches) == 2 and b.claude.launches == []   # global cap of 2
    a.gh.open_pr(10, issue=1)
    a.tick(); a.tick()
    token = a.store.last_run("o/a", 1)["review_token"]
    a.gh.prs[10]["comments"].append(f"harness-verdict: approve {token}")
    a.tick()
    b.tick()
    assert b.store.last_run("o/b", 1)["state"] == "building"         # same issue number, other repo
    assert a.store.last_run("o/a", 1)["state"] == "merged"


def test_config_applies_per_repo_overrides(tmp_path):
    from harness import config
    path = tmp_path / "h.toml"
    path.write_text('''
state_dir = "/tmp/x"
[providers.claude]
token_env = "T"
[review]
enabled = false
[repos."o/a"]
providers.claude = { routine_id = "trig_a", token_env = "TA" }
[repos."o/b"]
base_branch = "develop"
providers.claude = { routine_id = "trig_b" }
''')
    a, b = config.load(str(path))
    assert (a.repo, a.base_branch, a.providers["claude"]["routine_id"]) == ("o/a", "main", "trig_a")
    assert (b.repo, b.base_branch) == ("o/b", "develop")
    assert b.providers["claude"] == {"routine_id": "trig_b", "token_env": "T"}
    for bad in ('[repos."o/a"]\nbogus = 1\n',                       # unknown setting
                '[providers.claude]\ntoken_env = "T"\n[repos."o/a"]\n'):  # no task for the repo
        path.write_text('state_dir = "/tmp/x"\n' + bad)
        with pytest.raises(ValueError):
            config.load(str(path))


def test_repo_file_supplies_build_guidance_only(tmp_path):
    h = Harness(tmp_path, build_instructions="- From the VPS config.")
    h.gh.files[".agent-harness.toml"] = (
        'base_branch = "develop"\ninstructions = "- Use Node from .nvmrc."\n'
        'require_checks = false\nmax_review_rounds = 99\n')
    h.gh.add_issue(1)
    h.tick()
    prompt = h.claude.launches[0][0]
    assert "- From the VPS config." in prompt and "- Use Node from .nvmrc." in prompt
    assert "against `develop`" in prompt
    assert h.cfg.require_checks is True and h.cfg.max_review_rounds == 3   # policy untouched
    events = [e["message"] for e in h.store.events(20)]
    assert any("ignored settings" in m and "require_checks" in m for m in events)

    h.gh.files.clear()                       # file removed: back to the VPS settings
    h.gh.add_issue(2)
    h.tick()
    assert "against `main`" in h.claude.launches[1][0]


def test_broken_repo_file_falls_back(h):
    h.gh.files[".agent-harness.toml"] = "this is not toml ["
    h.gh.add_issue(1)
    h.tick()
    assert h.state(1) == "building" and "against `main`" in h.claude.launches[0][0]


def test_app_approves_once_before_merging(tmp_path):
    h = Harness(tmp_path, approving=True)
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1)
    h.tick(); h.tick()
    assert h.approvals == []                 # no approval before the reviewer's verdict
    h.post_verdict(10)
    h.gh.merge_error = "405 not mergeable"
    h.tick(); h.tick()
    assert h.approvals == [("o/r", 10, "aaa1111")]   # not repeated while the merge is refused
    h.gh.merge_error = None
    h.tick()
    assert h.state(1) == "merged"


def test_failed_approval_blocks_the_merge(tmp_path):
    h = Harness(tmp_path, approving=True)
    h.approval_error = "HTTP 401"
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1)
    h.tick(); h.tick()
    h.post_verdict(10)
    h.tick()
    assert not h.gh.prs[10]["merged"] and "approval failed" in h.last(1)["note"]


def test_config_rejects_a_secret_pasted_as_variable_name(tmp_path):
    from harness import config
    path = tmp_path / "h.toml"
    path.write_text('state_dir = "/tmp/x"\n[review]\nenabled = false\n[providers.claude]\n'
                    'routine_id = "trig_1"\ntoken_env = "sk-ant-oat01-SECRETVALUE"\n[repos."o/a"]\n')
    with pytest.raises(ValueError) as e:
        config.load(str(path))
    assert "SECRETVALUE" not in str(e.value) and "NAME of an environment variable" in str(e.value)


def test_draft_pr_is_not_reviewed_or_merged(h):
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1)
    h.gh.prs[10]["draft"] = True
    h.tick(); h.tick()
    assert h.cursor.launches == [] and "draft" in h.last(1)["note"]
    h.gh.prs[10]["draft"] = False
    h.tick()
    assert len(h.cursor.launches) == 1


def test_verdict_must_come_from_an_allowed_author(tmp_path):
    h = Harness(tmp_path, verdict_authors={"cursor": ["cursor[bot]"]})
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1)
    h.tick(); h.tick()
    token = h.last(1)["review_token"]
    h.gh.prs[10]["comments"].append(("Seven74AI", f"harness-verdict: approve {token}"))
    h.tick()
    assert not h.gh.prs[10]["merged"]            # right token, wrong account
    h.gh.prs[10]["comments"].append(("Cursor[bot]", f"harness-verdict: approve {token}"))
    h.tick()
    assert h.gh.prs[10]["merged"]


def test_cursor_payload_carries_model_and_params(monkeypatch):
    from harness import providers
    sent = {}
    monkeypatch.setenv("CK", "k")
    monkeypatch.setattr(providers, "_post_json",
                        lambda url, headers, payload, method="POST": sent.update(payload) or {"agent": {"id": "bc-1"}})
    cfg = Config(repo="o/r", state_dir="/tmp/x")
    providers.CursorCloud(cfg, {"api_key_env": "CK", "model": "m1",
                                "model_params": {"effort": "medium"}}).launch("p", pr=3)
    assert sent["model"] == {"id": "m1", "params": [{"id": "effort", "value": "medium"}]}
    assert sent["repos"][0]["prUrl"].endswith("/pull/3") and sent["autoCreatePR"] is False
    assert sent["skipReviewerRequest"] is True


# ---- Cursor builds, Claude reviews ---------------------------------------------------

def cursor_build(h, issue=1):
    h.gh.add_issue(issue, labels=("ready-for-agent", "agent:cursor"))
    h.tick()
    assert h.last(issue)["provider"] == "cursor"


def test_cursor_build_is_reviewed_by_claude_and_merged(h):
    cursor_build(h)
    h.gh.open_pr(10, 1)
    h.tick()
    h.tick()
    assert h.last(1)["review_provider"] == "claude" and len(h.claude.launches) == 1
    h.approve(10)
    h.tick()
    assert h.state(1) == "merged" and h.cursor.followups == []


def test_review_findings_are_sent_to_the_cursor_agent_once(h):
    cursor_build(h)
    h.gh.open_pr(10, 1)
    h.tick(); h.tick()
    h.approve(10, "request_changes")
    h.tick(); h.tick()
    assert len(h.cursor.followups) == 1
    agent, text = h.cursor.followups[0]
    assert agent == "cursor-1" and "Looks fine." in text and "agent/10" in text
    # the agent pushes a fix: new commit, new review, new verdict -> a new follow-up
    h.gh.prs[10]["sha"] = "bbb2222"
    h.tick()
    assert h.last(1)["review_rounds"] == 2
    h.approve(10, "request_changes")
    h.tick()
    assert len(h.cursor.followups) == 2


def test_ci_failure_is_sent_to_the_cursor_agent_per_commit(h):
    cursor_build(h)
    h.gh.open_pr(10, 1, checks="failed")
    h.tick(); h.tick(); h.tick()
    assert len(h.cursor.followups) == 1 and "`tests`" in h.cursor.followups[0][1]
    h.gh.prs[10]["sha"] = "bbb2222"
    h.tick()
    assert len(h.cursor.followups) == 2


def test_busy_agent_gets_the_follow_up_on_a_later_tick(h):
    cursor_build(h)
    h.gh.open_pr(10, 1, checks="failed")
    h.cursor.busy = True
    h.tick(); h.tick()
    assert h.cursor.followups == []
    h.cursor.busy = False
    h.tick()
    assert len(h.cursor.followups) == 1


def test_claude_builder_gets_no_follow_ups(h):
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, 1, checks="failed")
    h.tick(); h.tick()
    assert h.last(1)["provider"] == "claude" and h.cursor.followups == []


def test_pr_without_closes_line_is_found_through_the_agent(h):
    cursor_build(h)
    h.cursor.pr_number = 12
    h.tick()
    assert h.state(1) == "pr_open" and h.last(1)["pr"] == 12


def test_cursor_find_pr_reads_the_latest_run(monkeypatch):
    from harness import providers
    monkeypatch.setenv("CK", "k")
    replies = {"/v1/agents/bc-1": {"agent": {"id": "bc-1", "latestRunId": "run-2"}},
               "/v1/agents/bc-1/runs/run-2": {"run": {"git": {"branches": [
                   {"repoUrl": "https://github.com/o/other", "prUrl": "https://github.com/o/other/pull/4"},
                   {"repoUrl": "https://github.com/o/r", "prUrl": "https://github.com/o/r/pull/7"}]}}}}
    monkeypatch.setattr(providers, "_post_json",
                        lambda url, headers, payload=None, method="POST":
                        replies[url.removeprefix("https://api.cursor.com")])
    cfg = Config(repo="o/r", state_dir="/tmp/x")
    assert providers.CursorCloud(cfg, {"api_key_env": "CK"}).find_pr("bc-1") == 7


def test_old_database_gains_the_followup_column(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, repo TEXT, issue INTEGER, "
               "provider TEXT, state TEXT, external_id TEXT NOT NULL DEFAULT '', "
               "launched_at REAL, updated_at REAL)")
    db.commit(); db.close()
    store = Store(str(path))
    assert {"followup_key", "followup_sessions", "followup_at", "head_sha", "head_at",
            "exited_at"} <= {r["name"] for r in store.db.execute("PRAGMA table_info(runs)")}


def test_old_database_lists_the_follow_up_sessions_its_cost_lines_name(tmp_path):
    path = str(tmp_path / "harness.db")
    store = Store(path)
    runs = {}
    for key, provider, state, session in (
            ("claude", "claude", "pr_open", "cse_build"), ("cursor", "cursor", "pr_open", "bc-1"),
            ("merged", "claude", "merged", "cse_old"), ("plain", "claude", "building", "cse_plain")):
        runs[key] = store.create_run(100, repo="o/r", issue=len(runs) + 1, provider=provider,
                                     state=state, external_id=session)

    def cost(run, provider, role, session, part=""):
        store.ensure_cost(200, provider=provider, external_id=session, part_id=part,
                          run_id=runs[run], repo="o/r", role=role)

    cost("claude", "claude", "build", "cse_build")
    cost("claude", "claude", "follow_up", "cse_f1")
    cost("claude", "cursor", "review", "bc-review")         # a reviewer never writes to the branch
    cost("claude", "claude", "follow_up", "cse_f2")
    cost("cursor", "cursor", "follow_up", "bc-1", "run-2")  # a run of the build agent itself
    cost("merged", "claude", "follow_up", "cse_f0")         # not in flight: nothing to gate
    store.db.execute("ALTER TABLE runs DROP COLUMN followup_sessions")   # as the older version left it
    store.db.commit(); store.db.close()

    store = Store(path)
    listed = {key: store.run(run_id)["followup_sessions"] for key, run_id in runs.items()}
    assert listed == {"claude": "cse_f1 cse_f2", "cursor": "", "merged": "", "plain": ""}
    assert store.run(runs["claude"])["updated_at"] == 100   # a repair, not a step of the run

    cost("claude", "claude", "follow_up", "cse_f3")         # cost line written, list not: repaired
    store.db.close()
    store = Store(path)
    assert store.run(runs["claude"])["followup_sessions"] == "cse_f1 cse_f2 cse_f3"
    store.db.close()
    assert Store(path).run(runs["claude"])["followup_sessions"] == "cse_f1 cse_f2 cse_f3"


def test_a_follow_up_session_started_by_an_older_version_still_holds_the_next_one(tmp_path):
    path = str(tmp_path / "harness.db")
    h = Harness(tmp_path, store=Store(path))
    needs_follow_up(h, "claude", "review")
    h.tick()
    assert len(h.claude.followups) == 1                 # claude-f1 works on the findings
    h.store.db.execute("UPDATE runs SET followup_sessions = ''")    # the older version kept no list
    h.store.db.commit()
    h.store = h.engine.store = Store(path)              # the dispatcher restarts on this version
    assert h.last(1)["followup_sessions"] == "claude-f1"
    h.gh.conflict(10)                                   # main moves under the session at work
    h.tick(); h.tick(minutes=45)
    assert len(h.claude.followups) == 1 and "still at work" in h.last(1)["note"]
    h.claude.status["claude-f1"] = True
    h.tick()
    assert len(h.claude.followups) == 2 and "merge conflicts" in h.claude.followups[1][1]


# ---- running failed CI once more before telling the agent ----------------------------

def failed_cursor_pr(h):
    h.gh.rerun_count = 1
    cursor_build(h)
    h.gh.open_pr(10, 1, checks="failed")
    h.tick()   # PR found
    h.tick()   # CI failed: re-run
    assert h.gh.reruns == ["aaa1111"] and h.cursor.followups == []


def test_flaky_ci_is_rerun_and_reported_without_bothering_the_agent(h):
    failed_cursor_pr(h)
    assert "running the failed jobs once more" in h.last(1)["note"]
    h.gh.prs[10]["checks"] = "passed"
    h.tick()
    assert h.cursor.followups == [] and h.last(1)["review_provider"] == "claude"
    assert any("flaky CI" in n and "`tests`" in n for n in h.notes)
    h.tick()
    assert sum("flaky CI" in n for n in h.notes) == 1     # reported once
    assert h.gh.reruns == ["aaa1111"]                     # and re-run once


def test_real_ci_failure_reaches_the_agent_after_the_rerun(h):
    failed_cursor_pr(h)
    h.tick(minutes=2)    # the old failure may still be listed: keep waiting
    assert h.cursor.followups == []
    h.tick(minutes=4)    # past the grace period and still failing
    assert len(h.cursor.followups) == 1 and h.gh.reruns == ["aaa1111"]
    assert not any("flaky" in n for n in h.notes)


def test_new_commit_gets_its_own_rerun(h):
    failed_cursor_pr(h)
    h.gh.prs[10]["sha"] = "bbb2222"
    h.tick()
    assert h.gh.reruns == ["aaa1111", "bbb2222"]


def test_nothing_to_rerun_tells_the_agent_at_once(h):
    cursor_build(h)
    h.gh.open_pr(10, 1, checks="failed")    # rerun_count 0: CI is not GitHub Actions
    h.tick(); h.tick()
    assert h.gh.reruns == ["aaa1111"] and len(h.cursor.followups) == 1


def test_claude_builds_are_not_rerun(h):
    h.gh.rerun_count = 1
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, 1, checks="failed")
    h.tick(); h.tick()
    assert h.gh.reruns == []


def test_rerun_can_be_turned_off(tmp_path):
    h = Harness(tmp_path, rerun_failed_ci=False)
    h.gh.rerun_count = 1
    cursor_build(h)
    h.gh.open_pr(10, 1, checks="failed")
    h.tick(); h.tick()
    assert h.gh.reruns == [] and len(h.cursor.followups) == 1


# ---- BMad epics and stories ---------------------------------------------------

def bmad_epic(tmp_path, stories=(2, 3), **overrides):
    """Epic #1 (triggered) with story sub-issues, as BMad's GitHub store publishes them."""
    h = Harness(tmp_path, bmad=True, review_enabled=False, max_concurrent=5, **overrides)
    h.gh.add_issue(1, body="R1: shoppers can pay.", labels=("ready-for-agent", "epic", "backlog"))
    for n in stories:
        h.gh.add_issue(n, labels=("story", "backlog"))
    h.gh.subs[1] = list(stories)
    return h


def merge_story(h, n, pr):
    h.gh.open_pr(pr, issue=n)
    h.tick()   # PR found
    h.tick()   # CI green, no review: merged
    assert h.state(n) == "merged"


def test_epic_builds_its_stories_in_dependency_order(tmp_path):
    h = bmad_epic(tmp_path)
    h.gh.blocks[3] = [2]
    h.tick()
    assert h.last(1) is None                               # the epic itself is never built
    assert h.state(2) == "building" and h.last(3) is None  # 3 waits on 2
    prompt = h.claude.launches[0][0]
    assert "story of epic #1" in prompt and "R1: shoppers can pay." in prompt
    assert h.gh.issues[2]["labels"] == {"story", "in-progress", "agent-building"}
    assert h.gh.issues[1]["labels"] == {"ready-for-agent", "epic", "in-progress"}

    h.gh.open_pr(10, issue=2)
    h.tick()
    assert "review" in h.gh.issues[2]["labels"] and "in-progress" not in h.gh.issues[2]["labels"]
    h.tick()
    assert h.state(2) == "merged" and h.gh.issues[2]["labels"] == {"story"}
    assert h.state(3) == "building"                        # unblocked by the merge

    merge_story(h, 3, 11)
    h.tick()
    assert h.gh.issues[1]["open"]                          # closing an epic is a person's call
    assert "ready-for-agent" not in h.gh.issues[1]["labels"]
    assert [c for c in h.gh.comments if c[0] == 1 and "All 2 stories" in c[1]]
    assert any("Epic #1" in n for n in h.notes)
    h.tick()
    assert len([c for c in h.gh.comments if c[0] == 1]) == 1   # said once


def test_finished_epic_removes_named_audit_notes_and_keeps_screenshots(tmp_path):
    h = bmad_epic(tmp_path, stories=(2,))
    path = "docs/design/audits/2026-12-05-track-detail.md"
    shot = "docs/design/audits/2026-12-05-track-detail/desk-full.png"
    h.gh.issues[1]["body"] += f"\n- audit — {path}\n"
    h.gh.files[path] = "open questions"
    h.gh.files[shot] = "png"
    h.tick()
    merge_story(h, 2, 10)
    h.tick()
    assert h.gh.deletion_prs[0]["paths"] == [path]
    assert path in h.gh.files and shot in h.gh.files
    pr = h.gh.deletion_prs[0]["number"]
    assert any(f"Pull request #{pr} removes the audit notes" in c[1] for c in h.gh.comments if c[0] == 1)
    h.gh.prs[pr]["checks"] = "passed"
    h.tick()
    assert h.gh.prs[pr]["merged"]
    assert path not in h.gh.files and shot in h.gh.files


def test_finished_epic_runs_a_retrospective_then_asks_a_person(tmp_path):
    h = bmad_epic(tmp_path, stories=(2,))
    h.tick()
    merge_story(h, 2, 10)
    h.tick()
    retro = [text for text, _pr in h.claude.launches if "## Retrospective" in text]
    assert retro and "Do not close" in retro[0]
    assert "needs-human" not in h.gh.issues[1]["labels"]
    assert h.gh.issues[1]["open"]
    h.gh.comments.append((1, "## Retrospective\n\nverdict: accepted-with-leftovers\nepic: 1\n"))
    h.tick()
    assert "needs-human" in h.gh.issues[1]["labels"]
    assert any("accepted-with-leftovers" in note for note in h.notes)
    h.tick()
    assert sum(1 for n, _ in h.gh.comments if n == 1 and "did not finish" in _) == 0


def test_a_retrospective_that_never_posts_is_handed_to_a_person(tmp_path):
    h = bmad_epic(tmp_path, stories=(2,), build_timeout_minutes=30)
    h.tick()
    merge_story(h, 2, 10)
    h.tick()
    assert "needs-human" not in h.gh.issues[1]["labels"]
    h.tick(minutes=31)
    assert "needs-human" in h.gh.issues[1]["labels"]
    assert any("did not finish" in body for n, body in h.gh.comments if n == 1)


def test_a_retrospective_that_cannot_start_is_handed_to_a_person(tmp_path):
    h = bmad_epic(tmp_path, stories=(2,))
    h.tick()
    h.gh.open_pr(10, issue=2)
    h.tick()
    h.claude.error = "HTTP 503"
    h.tick()
    assert "needs-human" in h.gh.issues[1]["labels"]
    assert any("did not finish" in body for n, body in h.gh.comments if n == 1)
    assert h.gh.issues[1]["open"]


def retro_launches(h):
    return [text for text, _pr in h.claude.launches if "## Retrospective" in text]


def retro_failures(h, epic=1):
    return [body for n, body in h.gh.comments if n == epic and "did not finish" in body]


def finished_without_trigger(tmp_path, **overrides):
    """Epic #1 whose only story is closed and whose trigger label is gone. The harness
    knows it by an older note, as it does an epic that finished before retrospectives ran."""
    h = bmad_epic(tmp_path, stories=(2,), **overrides)
    h.gh.issues[1]["labels"].discard("ready-for-agent")
    h.gh.close_issue(2)
    h.store.set_meta("epic_note:o/r#1", "✅ All 1 stories of this epic are merged.")
    return h


def test_a_finished_epic_without_its_trigger_still_gets_one_retrospective(tmp_path):
    h = finished_without_trigger(tmp_path)
    h.tick()
    assert len(retro_launches(h)) == 1
    assert h.store.get_meta("retro:o/r#1").startswith("pending")
    said = [body for n, body in h.gh.comments if n == 1]
    assert len(said) == 1 and "A retrospective is running" in said[0]
    assert "needs-human" not in h.gh.issues[1]["labels"]

    h.tick(minutes=11)                                     # read again while it runs
    assert len(retro_launches(h)) == 1
    assert [body for n, body in h.gh.comments if n == 1] == said

    h.gh.comments.append((1, "## Retrospective\n\nverdict: accepted\nepic: 1\n"))
    h.tick()
    assert h.store.get_meta("retro:o/r#1") == "done"
    assert "needs-human" in h.gh.issues[1]["labels"]
    for _ in range(3):
        h.tick(minutes=11)                                 # done is final
    assert len(retro_launches(h)) == 1
    assert h.store.get_meta("retro:o/r#1") == "done"
    assert len([body for n, body in h.gh.comments if n == 1]) == 2


def test_a_story_closed_by_hand_closes_out_an_epic_that_lost_its_trigger(tmp_path):
    h = bmad_epic(tmp_path, stories=(2,))
    h.tick()                                               # the board knows the epic
    h.gh.issues[1]["labels"].discard("ready-for-agent")
    h.tick(minutes=11)
    assert retro_launches(h) == []                         # story 2 is still open
    h.gh.close_issue(2)
    h.tick(minutes=11)
    assert len(retro_launches(h)) == 1
    assert any("All 1 stories" in body for n, body in h.gh.comments if n == 1)


def test_a_remembered_epic_that_is_not_finished_gets_no_retrospective(tmp_path):
    h = bmad_epic(tmp_path, stories=(2,))                  # 1: a story still open
    h.gh.issues[1]["labels"].discard("ready-for-agent")
    h.gh.add_issue(4, labels=("epic",))                    # 4: closed by a person
    h.gh.add_issue(5, labels=("story",))
    h.gh.subs[4] = [5]
    h.gh.close_issue(5)
    h.gh.close_issue(4)
    h.gh.add_issue(6, labels=("epic",))                    # 6: no stories
    h.gh.add_issue(7, labels=("story",))                   # 7: not an epic
    h.gh.add_issue(8, labels=("story",))
    h.gh.subs[7] = [8]
    h.gh.close_issue(8)
    for n in (1, 4, 6, 7):
        h.store.set_meta(f"epic_title:o/r#{n}", f"Issue {n}")
    h.tick()
    h.tick()                                               # three are read per pass
    board = json.loads(h.store.get_meta("board:o/r"))["epics"]
    assert [epic["issue"] for epic in board] == [1, 4, 6, 7]
    h.tick(minutes=11)
    assert h.claude.launches == [] and h.gh.comments == []
    assert h.store.meta_with_prefix("retro:") == {}


def test_a_finished_epic_with_a_retrospective_done_is_left_alone(tmp_path):
    h = finished_without_trigger(tmp_path)
    h.store.set_meta("retro:o/r#1", "done")
    h.tick()
    h.tick(minutes=11)
    assert h.claude.launches == [] and h.gh.comments == []
    assert h.store.get_meta("retro:o/r#1") == "done"


def test_a_retrospective_already_on_the_epic_is_not_run_again(tmp_path):
    h = finished_without_trigger(tmp_path)
    h.gh.comments.append((1, "## Retrospective\n\nverdict: accepted\nepic: 1\n"))
    h.tick()
    assert h.claude.launches == []
    assert h.store.get_meta("retro:o/r#1") == "done"
    assert "needs-human" in h.gh.issues[1]["labels"]


def test_a_retrospective_that_could_not_start_is_tried_again(tmp_path):
    h = bmad_epic(tmp_path, stories=(2,))
    h.tick()
    h.gh.open_pr(10, issue=2)
    h.tick()
    h.claude.error = "HTTP 503"
    h.tick()
    assert h.store.get_meta("retro:o/r#1") == "failed"
    assert len(retro_failures(h)) == 1 and "tried again" in retro_failures(h)[0]
    assert "ready-for-agent" not in h.gh.issues[1]["labels"]

    h.tick(minutes=11)                                     # still down: said once
    assert h.store.get_meta("retro:o/r#1") == "failed"
    assert len(retro_failures(h)) == 1 and retro_launches(h) == []

    h.claude.error = None
    h.tick(minutes=11)
    assert len(retro_launches(h)) == 1
    assert h.store.get_meta("retro:o/r#1").startswith("pending")
    assert any("A retrospective is running" in body for n, body in h.gh.comments if n == 1)
    h.gh.comments.append((1, "## Retrospective\n\nverdict: accepted\nepic: 1\n"))
    h.tick()
    h.tick(minutes=11)
    assert h.store.get_meta("retro:o/r#1") == "done"
    assert len(retro_launches(h)) == 1 and len(retro_failures(h)) == 1


def test_a_failed_retrospective_recorded_before_retries_is_tried_again(tmp_path):
    h = finished_without_trigger(tmp_path)
    h.store.set_meta("retro:o/r#1", "failed")              # as older versions left it
    h.tick()
    assert len(retro_launches(h)) == 1
    assert h.store.get_meta("retro:o/r#1").startswith("pending")


def test_a_retrospective_that_never_posts_is_retried_up_to_max_attempts(tmp_path):
    h = bmad_epic(tmp_path, stories=(2,), build_timeout_minutes=30, max_attempts=2)
    h.tick()
    merge_story(h, 2, 10)
    h.tick()
    assert len(retro_launches(h)) == 1
    h.tick(minutes=31)                                     # timed out, then started again
    assert len(retro_launches(h)) == 2
    assert h.store.get_meta("retro:o/r#1").startswith("pending")
    assert len(retro_failures(h)) == 1 and "tried again" in retro_failures(h)[0]
    h.tick(minutes=31)                                     # the second one timed out too
    assert h.store.get_meta("retro:o/r#1") == "failed"
    assert len(retro_failures(h)) == 2 and "tried again" not in retro_failures(h)[1]
    for _ in range(3):
        h.tick(minutes=31)
    assert len(retro_launches(h)) == 2 and len(retro_failures(h)) == 2
    assert len([body for n, body in h.gh.comments if n == 1 and "All 1 stories" in body]) == 1


def test_a_retrospective_posted_after_its_timeout_is_not_run_again(tmp_path):
    h = bmad_epic(tmp_path, stories=(2,), build_timeout_minutes=30)
    h.tick()
    merge_story(h, 2, 10)
    h.tick()
    h.now += 31 * 60
    h.engine.advance_retrospectives()                      # timed out
    assert h.store.get_meta("retro:o/r#1") == "failed"
    h.gh.comments.append((1, "## Retrospective\n\nverdict: accepted\nepic: 1\n"))
    h.tick()
    assert h.store.get_meta("retro:o/r#1") == "done"
    assert len(retro_launches(h)) == 1


def test_epic_leaves_hitl_and_parked_stories_to_a_person(tmp_path):
    h = bmad_epic(tmp_path, stories=(2, 3, 4))
    h.gh.issues[2]["labels"].add("hitl")
    h.gh.issues[3]["labels"].add("needs-human")
    h.tick()
    h.tick()
    assert h.last(2) is None and h.last(3) is None and h.state(4) == "building"
    notes = [c[1] for c in h.gh.comments if c[0] == 1]
    assert len(notes) == 1 and "#2 (`hitl`)" in notes[0] and "#3 (`needs-human`)" in notes[0]

    h.gh.issues[3]["labels"].add("ready-for-agent")        # a person re-arms the parked story
    h.tick()
    assert h.state(3) == "building" and "needs-human" not in h.gh.issues[3]["labels"]
    assert len(h.claude.launches) == 2                     # started once, not twice


def test_a_later_epic_waits_until_the_earlier_epics_stories_are_closed(tmp_path):
    """Epics that edit the same files are chained on the epic, not on every story.
    The earlier epic staying open for a person does not hold the next one."""
    h = bmad_epic(tmp_path, stories=(2,))
    h.gh.add_issue(5, labels=("ready-for-agent", "epic", "backlog"))
    h.gh.add_issue(6, labels=("story", "backlog"))
    h.gh.subs[5] = [6]
    h.gh.blocks[5] = [1]
    h.gh.add_issue(7, body="Blocked by #1", labels=("ready-for-agent", "epic", "backlog"))
    h.gh.add_issue(8, labels=("story", "backlog"))
    h.gh.subs[7] = [8]
    h.gh.add_issue(9, labels=("ready-for-agent", "epic", "backlog"))
    h.gh.add_issue(10, labels=("story", "backlog"))
    h.gh.subs[9] = [10]

    h.tick()
    assert h.state(2) == "building"
    assert h.last(6) is None and h.last(8) is None
    assert h.state(10) == "building"
    waiting = [c[1] for c in h.gh.comments if c[0] == 5]
    assert waiting == [
        "⏸️ Waiting on #1. This epic's stories start once those issues have finished building."]
    assert [c[1] for c in h.gh.comments if c[0] == 7] == [
        "⏸️ Waiting on #1. This epic's stories start once those issues have finished building."]
    h.tick()
    assert [c[1] for c in h.gh.comments if c[0] == 5] == waiting
    assert h.store.get_meta("epic_title:o/r#5") == "Issue 5"
    assert h.store.get_meta("epic_title:o/r#7") == "Issue 7"

    merge_story(h, 2, 20)
    assert h.gh.issues[1]["open"]
    assert "ready-for-agent" not in h.gh.issues[1]["labels"]
    assert h.state(6) == "building" and h.state(8) == "building"


def test_a_blocked_story_is_recorded_until_it_can_start(tmp_path):
    """The dashboard can show a story waiting on another open story. Starting it
    still waits for that story to close."""
    h = bmad_epic(tmp_path)
    h.gh.blocks[3] = [2]
    h.tick()
    assert h.state(2) == "building" and h.last(3) is None
    assert h.store.get_meta("epic_title:o/r#1") == "Issue 1"
    assert json.loads(h.store.get_meta("story_waits:o/r")) == [{
        "issue": 3, "title": "Issue 3", "epic": 1, "epic_title": "Issue 1", "waiting_on": [2],
    }]
    h.tick()   # still blocked by the open story, so it is not started
    assert h.last(3) is None
    assert json.loads(h.store.get_meta("story_waits:o/r"))[0]["issue"] == 3

    merge_story(h, 2, 10)
    assert h.state(3) == "building"
    assert json.loads(h.store.get_meta("story_waits:o/r")) == []


def test_an_open_story_on_the_blocking_epic_holds_the_next_one(tmp_path):
    h = bmad_epic(tmp_path, stories=(2, 3))
    h.gh.issues[3]["labels"].add("hitl")
    h.gh.add_issue(5, labels=("ready-for-agent", "epic", "backlog"))
    h.gh.add_issue(6, labels=("story", "backlog"))
    h.gh.subs[5] = [6]
    h.gh.blocks[5] = [1]
    h.tick()
    merge_story(h, 2, 20)
    h.tick()
    assert h.last(6) is None


def test_an_epic_remembers_its_stories_in_its_own_order(tmp_path):
    h = bmad_epic(tmp_path, stories=(3, 2))
    h.tick()
    epic = json.loads(h.store.get_meta("board:o/r"))["epics"][0]
    assert epic["issue"] == 1 and epic["title"] == "Issue 1"
    assert [story["issue"] for story in epic["stories"]] == [3, 2]
    assert epic["stories"][0]["state"] == "open"
    assert epic["stories"][0]["title"] == "Issue 3"


def test_a_story_triggered_alone_still_records_the_whole_epic(tmp_path):
    h = bmad_epic(tmp_path, stories=(2, 3))
    h.gh.issues[1]["labels"].discard("ready-for-agent")
    h.gh.issues[3]["labels"].add("ready-for-agent")
    h.tick()
    stories = json.loads(h.store.get_meta("board:o/r"))["epics"][0]["stories"]
    assert [story["issue"] for story in stories] == [2, 3]


def test_a_finished_epic_is_refreshed_back_onto_the_board(tmp_path):
    h = bmad_epic(tmp_path, stories=(2,))
    h.tick()
    h.gh.issues[1]["labels"].discard("ready-for-agent")
    h.gh.close_issue(2)
    h.tick(minutes=11)
    story = json.loads(h.store.get_meta("board:o/r"))["epics"][0]["stories"][0]
    assert story["issue"] == 2 and story["state"] == "closed"


def test_a_finished_epic_known_only_by_its_note_is_read_onto_the_board(tmp_path):
    """Epics that finished before titles were saved still have a note. That note is enough to read them."""
    h = bmad_epic(tmp_path, stories=(2,))
    h.gh.issues[1]["labels"].discard("ready-for-agent")
    h.gh.close_issue(2)
    h.gh.add_issue(9, labels=("epic",))
    h.store.set_meta("epic_note:o/r#1", "✅ All 1 stories of this epic are merged.")
    h.store.set_meta("epic_note:o/r#9", "")
    h.tick()
    board = json.loads(h.store.get_meta("board:o/r"))["epics"]
    assert [epic["issue"] for epic in board] == [1]
    assert board[0]["stories"][0]["issue"] == 2
    assert board[0]["stories"][0]["state"] == "closed"


def test_remembered_epics_are_refreshed_a_few_at_a_time(tmp_path):
    h = bmad_epic(tmp_path, stories=(2,))
    h.gh.issues[1]["labels"].discard("ready-for-agent")
    for n in (4, 5, 6, 7):
        h.gh.add_issue(n, labels=("epic",))
    h.store.set_meta("board:o/r", json.dumps({"epics": [
        {"issue": n, "title": f"E{n}", "stories": [], "seen_at": 0} for n in (4, 5, 6, 7)]}))
    h.tick(minutes=11)
    board = json.loads(h.store.get_meta("board:o/r"))["epics"]
    refreshed = [epic["issue"] for epic in board if epic.get("seen_at")]
    assert refreshed == [4, 5, 6]
    assert next(epic for epic in board if epic["issue"] == 7)["seen_at"] == 0


def test_claude_sessions_record_the_routine_model_and_past_ones_stay_on_the_previous(tmp_path):
    h = Harness(tmp_path)
    h.cfg.providers["claude"] = {
        "model": "Opus 5.5", "effort": "medium", "previous_model": "Fable 5.2",
    }
    h.store.upsert_cost(h.now, provider="claude", external_id="cse-old", role="build",
                        status="unreported", repo="o/r", issue=4)
    h.engine.label_past_claude_models(h.now)
    old = next(row for row in h.store.costs() if row["external_id"] == "cse-old")
    assert old["model"] == "Fable 5.2"
    h.engine.record_session(None, 5, "claude", "build", Launch("cse-new", "https://claude.ai/code/cse-new"))
    new = next(row for row in h.store.costs() if row["external_id"] == "cse-new")
    assert new["model"] == "Opus 5.5 · medium"
    h.store.upsert_cost(h.now, provider="claude", external_id="cse-later", role="build",
                        status="unreported", repo="o/r", issue=6)
    h.engine.label_past_claude_models(h.now)
    later = next(row for row in h.store.costs() if row["external_id"] == "cse-later")
    assert later["model"] == ""


def test_cursor_sessions_record_the_model_they_were_launched_with(tmp_path):
    h = Harness(tmp_path)
    h.cfg.providers["cursor"] = {"model": "grok-4.7"}
    h.engine.record_session(None, 4, "cursor", "review", Launch("bc-1", "https://cursor.com/agents/bc-1"))
    assert h.store.costs()[0]["model"] == "grok-4.7"
    h.engine._write_cost(
        h.store.costs()[0],
        {"status": "known", "basis": "cursor", "charged_usd": 0, "list_usd": 1.5, "part_id": ""},
        "review", h.now)
    assert h.store.costs()[0]["model"] == "grok-4.7"
    h.store.upsert_cost(h.now, provider="cursor", external_id="bc-old", part_id="run-1", role="build",
                        status="known", charged_usd=0, list_usd=2, repo="o/r", issue=4, model="")
    h.engine.refresh_costs()
    old = next(row for row in h.store.costs() if row["external_id"] == "bc-old")
    assert old["model"] == "grok-4.7" and old["list_usd"] == 2


def test_story_triggered_alone_gets_its_epic_as_context(tmp_path):
    h = bmad_epic(tmp_path)
    h.gh.issues[1]["labels"].discard("ready-for-agent")
    h.gh.issues[3]["labels"].add("ready-for-agent")
    h.tick()
    assert h.last(2) is None and h.state(3) == "building"
    assert "story of epic #1" in h.claude.launches[0][0]


def test_without_bmad_an_epic_label_changes_nothing(h):
    h.gh.add_issue(1, labels=("ready-for-agent", "epic"))
    h.gh.add_issue(2)
    h.gh.blocks[2] = [1]                                   # GitHub's relation always counts
    h.tick()
    assert h.state(1) == "building" and h.last(2) is None
    assert h.gh.issues[1]["labels"] == {"epic", "agent-building"}
    assert "BMad" not in h.claude.launches[0][0]


def test_merged_story_left_open_is_not_built_again(tmp_path):
    h = bmad_epic(tmp_path, stories=(2,))
    h.tick()
    h.gh.open_pr(10, issue=2)
    h.tick()
    h.gh.close_issue = lambda n: (_ for _ in ()).throw(GitHubError("HTTP 502"))
    h.tick()
    assert h.state(2) == "merged" and h.gh.issues[2]["open"]      # closing it failed
    h.tick(); h.tick()
    assert len(h.claude.launches) == 1
    h.gh.issues[2]["labels"].add("ready-for-agent")              # a person asks for more work
    h.tick()
    assert len(h.claude.launches) == 2


# ---- per-provider pauses and refusals -------------------------------------------------

def test_outage_pauses_only_that_provider(h):
    h.gh.add_issue(1)
    h.gh.add_issue(2, labels=("ready-for-agent", "agent:cursor"))
    h.claude.error = "HTTP 401: token expired"
    h.tick()
    assert h.last(1) is None                          # waits for claude
    assert h.state(2) == "building" and h.last(2)["provider"] == "cursor"
    assert h.engine.paused("claude") and not h.engine.paused("cursor")
    assert len(h.notes) == 1 and "Launches with claude paused" in h.notes[0]


def test_weighted_routing_skips_a_paused_provider(tmp_path):
    h = Harness(tmp_path)
    h.cfg.weights = {"claude": 50, "cursor": 50}
    h.store.set_meta("paused_until:claude", h.now + 600)
    for n in range(1, 3):
        h.gh.add_issue(n)
    h.tick()
    assert {h.last(n)["provider"] for n in (1, 2)} == {"cursor"}


def test_refused_review_goes_to_another_provider_without_a_pause(h):
    h.gh.add_issue(1)                                 # built by claude
    h.tick()
    h.gh.open_pr(10, 1)
    h.cursor.refuse = 'HTTP 400: {"code":"pr_resolution_failed"}'
    h.tick(); h.tick()
    run = h.last(1)
    assert run["review_provider"] == "claude" and len(h.claude.launches) == 2
    assert not h.engine.paused("cursor") and h.notes == []
    events = [e["message"] for e in h.store.events(20)]
    assert any("review handed to claude (the provider that built it" in m for m in events)


def test_review_outage_pauses_the_reviewer_and_falls_back(h):
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, 1)
    h.cursor.error = "HTTP 503"
    h.tick(); h.tick()
    assert h.engine.paused("cursor") and h.last(1)["review_provider"] == "claude"


def test_review_waits_when_every_provider_is_paused(h):
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, 1)
    h.store.set_meta("paused_until:cursor", h.now + 600)
    h.store.set_meta("paused_until:claude", h.now + 600)
    h.tick(); h.tick()
    assert h.state(1) == "pr_open" and h.last(1)["review_rounds"] == 0
    assert h.last(1)["note"].startswith("review waiting for a provider")
    h.tick(minutes=11)
    assert h.last(1)["review_rounds"] == 1            # pauses over: the review starts


def test_review_refused_by_every_provider_parks_the_pr(h):
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, 1)
    h.cursor.refuse = h.claude.refuse = "HTTP 404: not found"
    h.tick(); h.tick()
    assert h.state(1) == "needs_human" and "no provider would start a review" in h.last(1)["error"]


def test_build_refusal_pauses_the_provider_instead_of_parking(h):
    for n in (1, 2):
        h.gh.add_issue(n)
    h.claude.refuse = "HTTP 400: unknown model"       # refuses every build, not just one
    h.tick()
    assert h.last(1) is None and h.last(2) is None    # nothing parked
    assert h.engine.paused("claude") and h.gh.issues[1]["labels"] == {"ready-for-agent"}
    assert len(h.claude.launches) == 0


def test_lift_pauses(tmp_path):
    store = Store(":memory:")
    store.set_meta("paused_until:claude", 9e9)
    store.set_meta("paused_until:cursor", 9e9)
    assert store.lift_pauses("cursor") == ["cursor"]
    assert store.lift_pauses() == ["claude"]
    assert store.lift_pauses() == []
# ---- bounded "no checks" wait, review re-fire -------------------------

class ClaudeFollowingProvider(FakeProvider):
    """A Claude builder that can receive review follow-ups but reacts to CI itself."""

    follows_ci = True

    def __init__(self, name):
        super().__init__(name)
        self.followups = []

    def follow_up(self, external_id, text):
        """As in production: a fresh session, at work until a test says it has exited."""
        if self.refuse:
            raise Refused(self.refuse)
        self.followups.append((external_id, text))
        session = f"{self.name}-f{len(self.followups)}"
        self.status.setdefault(session, False)
        return Launch(session, f"https://example.test/{session}")


def test_no_checks_reported_parks_after_checks_timeout(tmp_path):
    h = Harness(tmp_path, checks_timeout_minutes=1)
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1, checks="none")
    h.tick()                                # PR found -> pr_open
    h.tick()                                # first advance_pr: records checks_none_at
    assert h.state(1) == "pr_open"
    assert h.last(1)["checks_none_at"] is not None
    h.tick(minutes=2)                       # past the 1-min bound -> park
    assert h.state(1) == "needs_human"
    assert "never reported checks" in h.last(1)["error"]


def test_checks_arriving_clears_the_none_timestamp(h):
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1, checks="none")
    h.tick(); h.tick()
    assert h.last(1)["checks_none_at"] is not None
    h.gh.prs[10]["checks"] = "passed"       # CI finally reports
    h.tick()
    assert h.last(1)["checks_none_at"] is None


def test_claude_builder_review_findings_are_refired(tmp_path):
    h = Harness(tmp_path)
    claude = ClaudeFollowingProvider("claude")
    h.providers["claude"] = claude
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1)
    h.tick(); h.tick()                      # review requested (by cursor, the other provider)
    assert h.last(1)["review_provider"] == "cursor"
    h.approve(10, "request_changes")
    h.tick()
    assert len(claude.followups) == 1       # review findings re-fired the build


def test_claude_builder_ci_failure_is_not_rerun_or_refired(tmp_path):
    h = Harness(tmp_path)
    claude = ClaudeFollowingProvider("claude")
    h.providers["claude"] = claude
    h.gh.rerun_count = 1
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1, checks="failed")
    h.tick(); h.tick()
    assert h.gh.reruns == [] and claude.followups == []     # Claude reacts to CI itself
    assert h.state(1) == "pr_open"


def test_pending_ci_past_the_bound_is_not_parked(tmp_path):
    h = Harness(tmp_path, checks_timeout_minutes=1)
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1, checks="pending")     # checks exist, just not finished
    h.tick()
    h.tick(minutes=10)                              # far past the 1-min "none" bound
    assert h.state(1) == "pr_open"
    assert h.last(1)["checks_none_at"] is None      # never treated as "no checks"


def test_new_commit_restarts_the_no_checks_clock(tmp_path):
    h = Harness(tmp_path, checks_timeout_minutes=1)
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1, checks="none")
    h.tick(); h.tick()                             # first "none" observation, sha aaa1111
    assert h.last(1)["checks_none_at"] is not None
    h.gh.prs[10]["sha"] = "bbb2222"                # agent pushes a new commit, still no CI
    h.tick(minutes=2)                              # past the 1-min bound for the NEW sha
    assert h.state(1) == "pr_open"                 # clock restarted, not parked
    assert h.last(1)["checks_none_sha"] == "bbb2222"


def test_draft_period_clears_the_no_checks_timestamp(h):
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, issue=1, checks="none")
    h.tick(); h.tick()
    assert h.last(1)["checks_none_at"] is not None
    h.gh.prs[10]["draft"] = True
    h.tick()
    assert h.last(1)["checks_none_at"] is None     # draft pause no longer counts
    assert h.state(1) == "pr_open"


# ---- merge conflicts: the builder is asked to resolve them ----------------------------

def claude_build(h, issue=1):
    """A Claude builder as in production: follows CI itself, can be re-fired."""
    h.claude = h.providers["claude"] = ClaudeFollowingProvider("claude")
    h.gh.add_issue(issue)
    h.tick()
    assert h.last(issue)["provider"] == "claude"


def test_conflict_is_sent_to_the_cursor_agent_once_per_commit(h):
    cursor_build(h)
    h.gh.open_pr(10, 1)
    h.gh.conflict(10)
    h.tick(); h.tick(); h.tick()
    assert len(h.cursor.followups) == 1                 # not once per tick
    agent, text = h.cursor.followups[0]
    assert agent == "cursor-1" and "merge conflicts with `main`" in text
    assert "`agent/10`" in text and "origin/main" in text and "#10" in text
    assert h.claude.launches == []                      # no review of an unmergeable PR
    assert h.state(1) == "pr_open" and "merge conflicts" in h.last(1)["note"]
    assert h.last(1)["followup_key"] == "conflict:aaa1111"
    assert any("sent the merge conflict to the cursor agent" in e["message"]
               for e in h.store.events(20))

    h.gh.prs[10]["sha"] = "bbb2222"                     # pushed, but it still conflicts
    h.tick(); h.tick()
    assert len(h.cursor.followups) == 2

    h.gh.prs[10]["sha"] = "ccc3333"                     # resolved: the PR goes on as usual
    h.gh.conflict(10, False)
    h.tick()
    assert len(h.cursor.followups) == 2 and len(h.claude.launches) == 1
    h.approve(10)
    h.tick()
    assert h.state(1) == "merged"


def test_conflict_is_sent_to_the_claude_builder_although_it_follows_ci(h):
    claude_build(h)
    h.gh.open_pr(10, 1)
    h.gh.conflict(10)
    h.tick(); h.tick(); h.tick()
    assert len(h.claude.followups) == 1                 # follows_ci covers CI, not conflicts
    session, text = h.claude.followups[0]
    assert session == "claude-1" and "merge conflicts with `main`" in text
    assert "o/r" in text and "issue #1" in text         # a fresh session: the prompt stands alone
    assert h.cursor.launches == [] and h.state(1) == "pr_open"


def test_conflict_reaches_the_real_claude_and_cursor_providers(tmp_path, monkeypatch):
    from harness import providers
    calls, sessions = [], iter(range(1, 99))

    def post(url, headers, payload=None, method="POST"):
        if method == "POST":                            # status and usage are read with GET
            calls.append((url, payload))
        if "routines" in url:                           # every fire is a new session
            return {"claude_code_session_id": f"sess-{next(sessions)}"}
        if "/v1/sessions/" in url:                      # the build session has ended
            return {"session_status": "idle", "connection_status": "disconnected",
                    "status_bucket": "review_ready"}
        if url.endswith("/v1/agents/bc-1"):
            return {"id": "bc-1", "status": "IDLE", "latestRunId": "run-1"}
        if url.endswith("/runs/run-1"):
            return {"id": "run-1", "status": "FINISHED"}
        return {"agent": {"id": "bc-1"}, "run": {"id": "run-2"}}

    monkeypatch.setenv("CT", "t")
    monkeypatch.setenv("CK", "k")
    monkeypatch.setattr(providers, "_post_json", post)
    sign_in = tmp_path / "credentials.json"
    sign_in.write_text(json.dumps({"claudeAiOauth": {"accessToken": "oauth"}}))
    for name, labels, target in (
            ("claude", ("ready-for-agent",), "/routines/trig_1/fire"),
            ("cursor", ("ready-for-agent", "agent:cursor"), "/v1/agents/bc-1/runs")):
        h = Harness(tmp_path)
        h.providers["claude"] = providers.ClaudeCloud(h.cfg, {
            "routine_id": "trig_1", "token_env": "CT", "credentials_file": str(sign_in)})
        h.providers["cursor"] = providers.CursorCloud(h.cfg, {"api_key_env": "CK"})
        h.gh.add_issue(1, labels=labels)
        h.tick()
        assert h.last(1)["provider"] == name
        h.gh.open_pr(10, 1)
        h.gh.conflict(10)
        calls.clear()
        h.tick(); h.tick(); h.tick()
        assert len(calls) == 1, name                    # one follow-up, and no review launched
        url, payload = calls[0]
        text = payload["text"] if name == "claude" else payload["prompt"]["text"]
        assert url.endswith(target) and "merge conflicts with `main`" in text
        assert h.state(1) == "pr_open"
        assert [(c["provider"], c["role"]) for c in h.store.costs()] == [(name, "build"), (name, "follow_up")]


def test_conflict_parks_a_builder_that_takes_no_follow_ups(h):
    h.gh.add_issue(1, labels=("ready-for-agent", "runner:vps"))
    h.tick()
    assert h.last(1)["provider"] == "local"
    h.gh.open_pr(10, 1, checks="none")
    h.tick()                                            # PR found -> pr_open
    h.gh.conflict(10)
    h.tick()                                            # parked on the first look, no waiting
    assert h.state(1) == "needs_human"
    assert "merge conflicts with `main`" in h.last(1)["error"]
    assert "local builder cannot be sent a follow-up" in h.last(1)["error"]
    assert "never reported checks" not in h.last(1)["error"]
    assert h.gh.issues[1]["labels"] == {"needs-human", "runner:vps"}
    assert any("merge conflicts" in body for _, body in h.gh.comments)
    assert any("merge conflicts" in n for n in h.notes)


def test_conflict_parks_when_the_agent_refuses_the_follow_up(h):
    cursor_build(h)
    h.gh.open_pr(10, 1)
    h.gh.conflict(10)
    h.cursor.refuse = "HTTP 404: agent deleted"
    h.tick(); h.tick()
    assert h.state(1) == "needs_human"
    assert "merge conflicts" in h.last(1)["error"] and "refused" in h.last(1)["error"]


def test_conflict_follow_up_waits_for_a_busy_agent(h):
    cursor_build(h)
    h.gh.open_pr(10, 1)
    h.gh.conflict(10)
    h.cursor.busy = True
    h.tick(); h.tick()
    assert h.cursor.followups == [] and h.state(1) == "pr_open"
    h.cursor.busy = False
    h.tick(); h.tick()
    assert len(h.cursor.followups) == 1


@pytest.mark.parametrize("mergeable, state", [
    (True, "behind"),           # main moved, but it merges cleanly
    (True, "blocked"),          # branch protection, e.g. a missing approval
    (True, "unstable"),         # a non-required check is failing
    (True, "clean"),
    (False, "blocked"),         # not mergeable, but not because of a conflict
])
def test_only_a_dirty_pr_counts_as_a_conflict(h, mergeable, state):
    cursor_build(h)
    h.gh.open_pr(10, 1)
    h.gh.prs[10].update(mergeable=mergeable, mergeable_state=state)
    h.tick(); h.tick(); h.tick()
    assert h.cursor.followups == []
    assert len(h.claude.launches) == 1                  # reviewed as usual
    h.approve(10)
    h.tick()
    assert h.state(1) == "merged"


@pytest.mark.parametrize("state", [
    "unknown",                  # GitHub is still computing
    "dirty",                    # a stale state without a computed `mergeable`
])
def test_mergeability_not_computed_yet_is_waited_for(tmp_path, state):
    h = Harness(tmp_path, checks_timeout_minutes=1)
    cursor_build(h)
    h.gh.open_pr(10, 1)                                 # CI has passed: a review would be next
    h.gh.prs[10].update(mergeable=None, mergeable_state=state)
    h.tick(); h.tick(); h.tick()
    assert h.state(1) == "pr_open" and h.last(1)["note"] == "waiting for GitHub to compute mergeability"
    assert h.claude.launches == [] and h.last(1)["review_rounds"] == 0   # no round spent
    assert h.cursor.followups == []                     # and not taken for a conflict either
    h.gh.prs[10]["checks"] = "none"
    h.tick(minutes=5)
    assert h.last(1)["checks_none_at"] is None          # nor does the wait count against CI
    h.gh.prs[10]["checks"] = "passed"

    h.gh.conflict(10)                                   # computed: the head conflicts
    h.tick(); h.tick()
    assert len(h.cursor.followups) == 1 and h.claude.launches == []
    assert h.last(1)["review_rounds"] == 0 and "merge conflicts" in h.last(1)["note"]

    h.gh.prs[10]["sha"] = "bbb2222"                     # resolved, and computed as mergeable
    h.gh.conflict(10, False)
    h.tick()
    assert len(h.claude.launches) == 1                  # reviewed as usual from here
    h.approve(10)
    h.tick()
    assert h.state(1) == "merged"


def test_mergeability_that_is_never_computed_names_itself_when_the_pr_times_out(h):
    cursor_build(h)
    h.gh.open_pr(10, 1)
    h.gh.prs[10].update(mergeable=None, mergeable_state="unknown")
    h.tick(); h.tick()
    h.tick(minutes=721)
    assert h.state(1) == "needs_human" and "compute mergeability" in h.last(1)["error"]
    assert h.claude.launches == []


def test_conflict_does_not_run_the_no_checks_clock(tmp_path):
    h = Harness(tmp_path, checks_timeout_minutes=1)
    cursor_build(h)
    h.gh.open_pr(10, 1, checks="none")                  # GitHub starts no CI on a conflicted head
    h.tick(); h.tick()                                  # read as mergeable so far: the CI wait starts
    assert h.last(1)["checks_none_at"] is not None
    h.gh.conflict(10)
    h.tick()
    assert h.last(1)["checks_none_at"] is None and len(h.cursor.followups) == 1
    h.tick(minutes=30)                                  # far past the 1-min bound
    assert h.state(1) == "pr_open" and len(h.cursor.followups) == 1
    assert "merge conflicts" in h.last(1)["note"]

    h.gh.prs[10]["sha"] = "bbb2222"                     # resolved; CI has not reported yet
    h.gh.conflict(10, False)
    h.tick()
    assert h.state(1) == "pr_open" and h.last(1)["checks_none_sha"] == "bbb2222"
    h.tick(minutes=2)                                   # the bound applies again from here
    assert h.state(1) == "needs_human" and "never reported checks" in h.last(1)["error"]


def test_conflict_after_approval_spends_no_app_approval_or_merge(tmp_path):
    h = Harness(tmp_path, approving=True)
    claude_build(h)
    h.gh.open_pr(10, 1)
    h.tick(); h.tick()                                  # reviewed by cursor
    h.post_verdict(10)
    h.gh.conflict(10)                                   # main moved before the verdict was read
    h.gh.merge_error = "405 not mergeable"
    h.tick(); h.tick()
    assert h.approvals == [] and len(h.claude.followups) == 1
    assert not any(n == 10 for n, _ in h.gh.comments)   # no "merge was refused" comment
    assert "merge conflicts" in h.last(1)["note"]


def test_conflict_on_a_stuck_pr_names_the_conflict_when_it_times_out(h):
    cursor_build(h)
    h.gh.open_pr(10, 1)
    h.gh.conflict(10)
    h.tick(); h.tick()
    h.tick(minutes=721)                                 # the agent never pushed a resolution
    assert h.state(1) == "needs_human" and "merge conflicts with `main`" in h.last(1)["error"]


def test_conflicted_draft_is_left_to_the_agent(h):
    cursor_build(h)
    h.gh.open_pr(10, 1)
    h.gh.prs[10]["draft"] = True
    h.gh.conflict(10)
    h.tick(); h.tick()
    assert h.cursor.followups == [] and "draft" in h.last(1)["note"]


def test_merge_conflict_prompt_names_the_branch_and_the_base():
    from harness.prompts import merge_conflict
    text = merge_conflict(Config(state_dir="/tmp", repo="o/r"), 7, 42, "agent/x", "develop")
    assert "o/r" in text and "#42" in text and "issue #7" in text
    assert "`agent/x`" in text and "origin/develop" in text
    assert "do not open a new pull request" in text and "force-push" in text
    # sent to a fresh Claude session too, which was never given an assignment to refer to
    assert "original assignment" not in text and "Do not merge the pull request" in text


# ---- real provider classes ----------------------------------------------------------

def test_claude_provider_follows_ci_and_refires_on_follow_up(monkeypatch):
    from harness import providers
    sent = {}
    monkeypatch.setenv("CT", "t")
    monkeypatch.setattr(providers, "_post_json",
                        lambda url, headers, payload, method="POST":
                        sent.update(payload) or {"claude_code_session_id": "sess-2"})
    cfg = Config(repo="o/r", state_dir="/tmp/x")
    cc = providers.ClaudeCloud(cfg, {"routine_id": "trig_1", "token_env": "CT"})
    assert cc.follows_ci is True                   # class attribute, not set by a fake
    launched = cc.follow_up("sess-1", "review findings here")
    assert sent["text"] == "review findings here"  # follow_up actually re-fires the routine
    assert launched.external_id == "sess-2"        # the new session, so its cost can be kept


def test_cursor_follow_up_returns_the_run_and_usage_is_fetched(monkeypatch):
    from harness import providers
    monkeypatch.setenv("CK", "k")
    replies = {"POST /v1/agents/bc-1/runs": {"run": {"id": "run-9"}},
               "GET /v1/agents/bc-1/usage": {"runs": [
                   {"id": "run-9", "cost": {"chargedCents": 10, "rawCostCents": 10}}]}}

    def post(url, headers, payload=None, method="POST"):
        return replies[f"{method} {url.removeprefix('https://api.cursor.com')}"]

    monkeypatch.setattr(providers, "_post_json", post)
    cfg = Config(repo="o/r", state_dir="/tmp/x")
    cursor = providers.CursorCloud(cfg, {"api_key_env": "CK"})
    launch = cursor.follow_up("bc-1", "fix the tests")
    assert launch.external_id == "bc-1" and launch.part_id == "run-9"
    assert cursor.usage("bc-1")["runs"][0]["id"] == "run-9"


def test_past_sessions_are_recovered_from_the_event_log(h):
    h.store.create_run(h.now, repo="o/r", issue=4, provider="claude", state="merged")
    h.store.event(
        h.now, "o/r", 4,
        "review 1 of abcdef0 started with cursor "
        "https://cursor.com/agents/bc-11111111-2222-3333-4444-555555555555")
    h.store.event(
        h.now, "o/r", 4,
        "build started with claude (attempt 1) https://claude.ai/code/cse_01OLD")
    h.engine.backfill_costs()
    rows = list(h.store.costs())
    cursor = next(r for r in rows if r["provider"] == "cursor")
    claude = next(r for r in rows if r["provider"] == "claude")
    assert cursor["external_id"] == "bc-11111111-2222-3333-4444-555555555555"
    assert cursor["role"] == "review" and cursor["issue"] == 4 and cursor["status"] == "pending"
    assert cursor["run_id"] == h.last(4)["id"]
    assert claude["external_id"] == "cse_01OLD" and claude["status"] == "unreported"
    assert "subscription" in claude["note"]
    h.engine.backfill_costs()
    assert len(h.store.costs()) == 2                     # a second pass does not duplicate them


def test_a_usage_error_does_not_pause_the_provider(h):
    def usage(_agent):
        raise LaunchError("HTTP 500: down")

    h.cursor.usage = usage
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, 1, checks="passed")
    h.tick()                                   # pull request noticed
    h.tick()                                   # review starts, and the usage read fails
    assert not h.engine.paused("cursor")
    row = next(r for r in h.store.costs() if r["provider"] == "cursor" and r["part_id"] == "")
    assert row["status"] == "pending" and "HTTP 500" in row["note"]

    h.cursor.usage = lambda _agent: (_ for _ in ()).throw(LaunchError("HTTP 404: gone"))
    h.tick()
    row = next(r for r in h.store.costs() if r["provider"] == "cursor" and r["part_id"] == "")
    assert row["status"] == "unreported" and "HTTP 404" in row["note"]


def test_cursor_build_and_follow_up_are_priced_apart(h):
    sent = {"follow": False}

    def follow_up(external_id, text):
        sent["follow"] = True
        h.cursor.followups.append((external_id, text))
        return Launch(external_id, part_id="run-follow")

    def usage(_agent):
        runs = [{"id": "run-build", "createdAt": "2026-12-01T00:00:00Z",
                 "usage": {"inputTokens": 10, "outputTokens": 5},
                 "cost": {"chargedCents": 100, "rawCostCents": 150}}]
        if sent["follow"]:
            runs.append({"id": "run-follow", "createdAt": "2026-12-01T01:00:00Z",
                         "usage": {"inputTokens": 2, "outputTokens": 2},
                         "cost": {"chargedCents": 0, "rawCostCents": 40}})
        return {"runs": runs}

    h.cursor.follow_up = follow_up
    h.cursor.usage = usage
    cursor_build(h)
    h.gh.open_pr(10, 1, checks="failed")
    h.tick(); h.tick(); h.tick()
    assert h.cursor.followups
    by_part = {r["part_id"]: r for r in h.store.costs() if r["status"] != "agent"}
    assert by_part["run-build"]["role"] == "build"
    assert by_part["run-build"]["charged_usd"] == 1 and by_part["run-build"]["list_usd"] == 1.5
    assert by_part["run-follow"]["role"] == "follow_up"
    assert by_part["run-follow"]["charged_usd"] == 0 and by_part["run-follow"]["list_usd"] == 0.4


def test_a_claude_follow_up_is_recorded_without_a_price(h):
    h.claude.follow_up = lambda external_id, text: Launch(
        "cse_new", "https://claude.ai/code/cse_new")
    h.gh.add_issue(1)
    h.tick()
    h.gh.open_pr(10, 1, checks="passed")
    h.tick(); h.tick()
    h.approve(10, "request_changes")
    h.tick()
    assert h.last(1)["followup_sessions"] == "cse_new"     # the run's second writer
    row = next(r for r in h.store.costs() if r["external_id"] == "cse_new")
    assert row["role"] == "follow_up" and row["status"] == "unreported"
    assert row["charged_usd"] is None and "subscription" in row["note"]


def test_plan_usage_is_read_once_per_ten_minutes(h):
    import json
    calls = {"n": 0}

    def reader():
        calls["n"] += 1
        return {"windows": [{"label": "Weekly", "percent": 40, "resets_at": "2026-12-12T05:00:00Z"}],
                "breakdown": [{"name": "Claude Code", "share": 100, "of_limit": 40}], "error": ""}

    h.engine.subscription_reader = reader
    h.engine.refresh_subscription()
    h.engine.refresh_subscription()
    assert calls["n"] == 1
    h.now += 11 * 60
    h.engine.refresh_subscription()
    assert calls["n"] == 2
    stored = json.loads(h.store.get_meta("subscription_usage"))
    assert stored["windows"][0]["percent"] == 40


def test_a_rate_limit_keeps_the_bars_already_read(h):
    import json
    h.engine.subscription_reader = lambda: {
        "windows": [{"label": "Weekly", "percent": 10, "resets_at": ""}],
        "breakdown": [], "error": ""}
    h.engine.refresh_subscription()
    h.now += 11 * 60
    h.engine.subscription_reader = lambda: {"error": "The usage endpoint is rate limited.", "keep": True}
    h.engine.refresh_subscription()
    stored = json.loads(h.store.get_meta("subscription_usage"))
    assert stored["windows"][0]["percent"] == 10
    assert "rate limited" in stored["error"]


def test_a_local_run_records_the_estimate_from_its_log(h, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    log = work / "run-1.log"
    log.write_text(
        '{"type":"result","subtype":"success","total_cost_usd":0.5,'
        '"model_usage":{"claude-sonnet":{"inputTokens":10,"outputTokens":2,"costUSD":0.5}}}\n')
    h.cfg.providers = {"local": {"workdir": str(work)}}
    h.local.launch = lambda prompt, pr=None: Launch("42", str(log))
    h.gh.add_issue(1, labels=("ready-for-agent", "runner:vps"))
    h.tick()
    row = next(r for r in h.store.costs() if r["provider"] == "local")
    assert row["status"] == "known" and row["basis"] == "estimate"
    assert row["charged_usd"] is None and row["list_usd"] == 0.5
    assert row["input_tokens"] == 10 and row["model"] == "claude-sonnet"


# ---- follow-ups: refused, held back, and one writer per branch ------------------------

FOLLOW_UP_NAMES = {"ci": "CI failure", "review": "review findings", "conflict": "merge conflict"}
ALL_FOLLOW_UPS = [("cursor", "ci"), ("cursor", "review"), ("cursor", "conflict"),
                  ("claude", "review"), ("claude", "conflict")]   # Claude follows CI itself


def needs_follow_up(h, builder, kind):
    """A `builder` pull request in the state that calls for a `kind` follow-up on this tick."""
    if builder == "claude":
        claude_build(h)
    else:
        cursor_build(h)
    h.gh.open_pr(10, 1, checks="failed" if kind == "ci" else "passed")
    h.tick()                                            # PR found
    if kind == "review":
        h.tick()                                        # review requested
        h.approve(10, "request_changes")
    if kind == "conflict":
        h.gh.conflict(10)
    return h.providers[builder]


@pytest.mark.parametrize("builder, kind", ALL_FOLLOW_UPS)
def test_each_kind_of_follow_up_is_sent_once_per_head(h, builder, kind):
    agent = needs_follow_up(h, builder, kind)
    h.tick(); h.tick(); h.tick()
    assert len(agent.followups) == 1                    # an exited build session: sent, once
    assert h.last(1)["followup_key"] == f"{kind}:aaa1111" and h.state(1) == "pr_open"
    assert h.last(1)["followup_at"] is not None


@pytest.mark.parametrize("builder, kind", ALL_FOLLOW_UPS)
def test_a_refused_follow_up_parks_the_run_whatever_it_is_about(h, builder, kind):
    agent = needs_follow_up(h, builder, kind)
    note_before = h.last(1)["note"]
    agent.refuse = "HTTP 404: agent_not_found"
    h.tick()
    run = h.last(1)
    assert run["state"] == "needs_human"                # at once, not after pr_timeout
    assert f"the {builder} agent refused the {FOLLOW_UP_NAMES[kind]} follow-up" in run["error"]
    assert "PR #10" in run["error"] and "HTTP 404: agent_not_found" in run["error"]
    assert run["note"] == note_before                   # no "waiting for the agent" over the park
    assert "needs-human" in h.gh.issues[1]["labels"]
    assert sum("Stopped" in body for _, body in h.gh.comments) == 1
    assert any("refused" in n for n in h.notes)
    h.tick(); h.tick(minutes=30)                        # parked: nothing is asked again
    assert agent.followups == [] and sum("Stopped" in body for _, body in h.gh.comments) == 1


@pytest.mark.parametrize("kind", ["ci", "review", "conflict"])
def test_a_busy_agent_is_asked_again_whatever_the_follow_up_is_about(h, kind):
    needs_follow_up(h, "cursor", kind)
    h.cursor.busy = True                                # HTTP 409 agent_busy
    h.tick(); h.tick(minutes=5)
    assert h.cursor.followups == [] and h.state(1) == "pr_open"
    assert h.last(1)["followup_key"] == ""              # not marked as sent
    assert "still busy with an earlier run" in h.last(1)["note"]
    h.cursor.busy = False
    h.tick(); h.tick(); h.tick()
    assert len(h.cursor.followups) == 1                 # sent, and only once
    assert "busy" not in h.last(1)["note"] and "waiting for the agent" in h.last(1)["note"]


@pytest.mark.parametrize("kind", ["ci", "review", "conflict"])
def test_an_outage_during_a_follow_up_is_retried_not_parked(h, kind):
    needs_follow_up(h, "cursor", kind)
    h.cursor.fail = "HTTP 503: unavailable"
    h.tick(); h.tick()
    assert h.cursor.followups == [] and h.state(1) == "pr_open"
    assert "could not be reached" in h.last(1)["note"]
    h.cursor.fail = None
    h.tick(); h.tick()
    assert len(h.cursor.followups) == 1


def test_a_held_follow_up_names_the_cause_when_the_pr_times_out(h):
    needs_follow_up(h, "cursor", "ci")
    h.cursor.busy = True
    h.tick()
    h.tick(minutes=721)
    assert h.state(1) == "needs_human"
    assert "failing CI" in h.last(1)["error"] and "still busy" in h.last(1)["error"]


@pytest.mark.parametrize("builder, kind", ALL_FOLLOW_UPS)
def test_a_follow_up_waits_while_the_build_session_is_still_at_work(h, builder, kind):
    agent = needs_follow_up(h, builder, kind)
    agent.status[f"{builder}-1"] = False                # the build session has not exited
    h.tick(); h.tick(minutes=30); h.tick(minutes=30)
    assert agent.followups == [] and h.state(1) == "pr_open"    # no second writer
    assert h.last(1)["followup_key"] == ""
    assert f"an earlier {builder} session is still at work" in h.last(1)["note"]
    agent.status[f"{builder}-1"] = True                 # it has: the follow-up goes out
    h.tick(); h.tick(); h.tick()
    assert len(agent.followups) == 1
    assert "still at work" not in h.last(1)["note"]


def test_a_cursor_agent_at_work_is_not_even_asked(h):
    needs_follow_up(h, "cursor", "ci")
    h.cursor.status["cursor-1"] = False
    h.cursor.follow_up = lambda *_: pytest.fail("a follow-up was sent to a working agent")
    h.tick(); h.tick()
    assert h.state(1) == "pr_open"


def test_a_fresh_follow_up_session_holds_the_next_one_until_it_exits(h):
    needs_follow_up(h, "claude", "conflict")
    h.tick(); h.tick()
    assert len(h.claude.followups) == 1 and h.last(1)["followup_sessions"] == "claude-f1"
    h.gh.prs[10]["sha"] = "bbb2222"                     # it pushed; the head still conflicts
    h.tick(); h.tick(minutes=20)
    assert len(h.claude.followups) == 1                 # claude-f1 is still writing
    assert "still at work" in h.last(1)["note"]
    h.claude.status["claude-f1"] = True
    h.tick(); h.tick()
    assert len(h.claude.followups) == 2                 # one per head that still conflicts
    assert h.last(1)["followup_key"] == "conflict:bbb2222"
    assert h.last(1)["followup_sessions"] == "claude-f1 claude-f2"


def test_a_follow_up_of_another_kind_also_waits_for_the_session_at_work(h):
    needs_follow_up(h, "claude", "review")
    h.tick()
    assert len(h.claude.followups) == 1                 # claude-f1 works on the findings
    h.gh.conflict(10)                                   # main moves under it: same head
    h.tick(); h.tick()
    assert len(h.claude.followups) == 1 and "still at work" in h.last(1)["note"]
    h.claude.status["claude-f1"] = True
    h.tick()
    assert len(h.claude.followups) == 2 and "merge conflicts" in h.claude.followups[1][1]


def test_a_build_session_that_came_back_to_work_holds_the_follow_up(h):
    needs_follow_up(h, "claude", "conflict")
    h.tick()
    h.claude.status.update({"claude-f1": True, "claude-1": False})  # woken by its pull request
    h.gh.prs[10]["sha"] = "bbb2222"
    h.tick(); h.tick()
    assert len(h.claude.followups) == 1
    h.claude.status["claude-1"] = True
    h.tick()
    assert len(h.claude.followups) == 2


def test_without_a_session_status_the_branch_must_be_quiet_first(h):
    needs_follow_up(h, "claude", "conflict")            # the head was first seen just now
    h.claude.status["claude-1"] = None                  # e.g. the Claude sign-in has expired
    h.tick(); h.tick(minutes=20)                        # longer than a session has taken to push
    assert h.claude.followups == [] and "must stay quiet for 30 min" in h.last(1)["note"]
    h.gh.prs[10]["sha"] = "bbb2222"                     # a push: somebody is still writing
    h.tick(minutes=1)
    h.tick(minutes=20)
    assert h.claude.followups == []                     # 20 min since that push was seen
    h.tick(minutes=10)
    assert len(h.claude.followups) == 1 and h.last(1)["followup_key"] == "conflict:bbb2222"
    h.claude.status["claude-f1"] = None
    h.gh.prs[10]["sha"] = "ccc3333"                     # the follow-up session pushed
    h.tick(minutes=29)                                  # seen now; the fire was 29 min ago
    h.tick(minutes=29)
    assert len(h.claude.followups) == 1
    h.tick(minutes=2)
    assert len(h.claude.followups) == 2


def test_the_quiet_period_is_configurable(tmp_path):
    h = Harness(tmp_path, followup_quiet_minutes=3)
    needs_follow_up(h, "claude", "conflict")
    h.claude.status["claude-1"] = None
    h.tick()                                            # the head is first seen here
    h.tick(minutes=2)
    assert h.claude.followups == []
    h.tick(minutes=2)
    assert len(h.claude.followups) == 1


def test_a_cursor_agent_that_cannot_be_read_is_asked_at_once(h):
    needs_follow_up(h, "cursor", "ci")
    h.cursor.status["cursor-1"] = None                  # the status call failed
    h.tick()
    assert len(h.cursor.followups) == 1                 # the API's own 409 keeps one run at a time


# ---- session status as the providers report it ---------------------------------------

def claude_cloud(tmp_path, **settings):
    from harness import providers
    sign_in = tmp_path / "credentials.json"
    sign_in.write_text(json.dumps({"claudeAiOauth": {"accessToken": "oauth-token"}}))
    cfg = Config(repo="o/r", state_dir="/tmp/x")
    return providers.ClaudeCloud(cfg, {"routine_id": "trig_1", "token_env": "CT",
                                       "credentials_file": str(sign_in), **settings})


@pytest.mark.parametrize("reply, exited", [
    # as read from live sessions: a build in progress reports `idle` between turns...
    ({"session_status": "idle", "connection_status": "connected", "status_bucket": "working"}, False),
    ({"session_status": "running", "connection_status": "connected", "status_bucket": "working"}, False),
    # ...and a finished one stays connected for a while
    ({"session_status": "idle", "connection_status": "connected", "status_bucket": "review_ready"}, True),
    ({"session_status": "idle", "connection_status": "disconnected",
      "status_bucket": "review_ready"}, True),
    ({"session_status": "requires_action", "status_bucket": "review_ready"}, False),
    ({"session_status": "archived", "connection_status": "disconnected"}, True),
    ({"session_status": "idle", "connection_status": "disconnected"}, None),    # no bucket
    ({"session_status": "idle", "status_bucket": "something_new"}, None),
    ({"session_status": "paused", "status_bucket": "review_ready"}, None),
    ({}, None),
    (["unexpected"], None),
])
def test_claude_session_status_is_read_only_when_unambiguous(tmp_path, monkeypatch, reply, exited):
    from harness import providers
    seen = []
    monkeypatch.setattr(providers, "_post_json",
                        lambda url, headers, payload=None, method="POST":
                        seen.append((method, url, headers)) or reply)
    assert claude_cloud(tmp_path).exited("cse_1") is exited
    method, url, headers = seen[0]
    assert (method, url) == ("GET", "https://api.anthropic.com/v1/sessions/cse_1")
    assert headers["Authorization"] == "Bearer oauth-token"     # the sign-in, not the routine token
    assert headers["anthropic-beta"] == "ccr-byoc-2025-07-29"


def test_claude_session_status_is_unknown_without_a_way_to_read_it(tmp_path, monkeypatch):
    from harness import providers

    def unreachable(url, headers, payload=None, method="POST"):
        raise Refused("HTTP 404: not found") if "missing" in url else LaunchError("HTTP 401: expired")

    monkeypatch.setattr(providers, "_post_json", unreachable)
    cloud = claude_cloud(tmp_path)
    assert cloud.exited("cse_1") is None                # sign-in expired
    assert cloud.exited("cse_missing") is None          # not visible to this sign-in
    monkeypatch.setattr(providers, "_post_json", lambda *a, **k: pytest.fail("status was asked"))
    assert cloud.exited("") is None
    assert claude_cloud(tmp_path, session_status=False).exited("cse_1") is None
    assert claude_cloud(tmp_path, credentials_file=str(tmp_path / "none")).exited("cse_1") is None


def test_a_claude_status_read_that_fails_is_logged_once_per_cause(tmp_path, monkeypatch, capsys):
    from harness import providers
    answer = {"error": LaunchError("HTTP 401: expired")}
    answer["error"].status = 401

    def post(url, headers, payload=None, method="POST"):
        if answer["error"]:
            raise answer["error"]
        return {"session_status": "idle", "status_bucket": "review_ready"}

    monkeypatch.setattr(providers, "_post_json", post)
    cloud = claude_cloud(tmp_path)
    for session in ("cse_1", "cse_2", "cse_1"):         # every session, on every pass
        assert cloud.exited(session) is None
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and "session status not read" in lines[0]
    assert "HTTP 401: expired" in lines[0] and "oauth-token" not in lines[0]

    answer["error"] = Refused("HTTP 404: not found")    # another cause gets its own line
    answer["error"].status = 404
    assert cloud.exited("cse_1") is None and cloud.exited("cse_2") is None
    assert capsys.readouterr().out.count("HTTP 404: not found") == 1

    answer["error"] = None                              # a read that works says nothing
    assert cloud.exited("cse_1") is True
    monkeypatch.setattr(providers.time, "monotonic", lambda real=providers.time.monotonic: real() + 3601)
    answer["error"] = LaunchError("HTTP 401: expired")
    answer["error"].status = 401
    assert cloud.exited("cse_1") is None                # still failing an hour on: said again
    assert capsys.readouterr().out.count("HTTP 401: expired") == 1

    unsigned = claude_cloud(tmp_path, credentials_file=str(tmp_path / "none"))
    assert unsigned.exited("cse_1") is None and unsigned.exited("cse_1") is None
    assert capsys.readouterr().out.count("not signed in") == 1
    quiet = claude_cloud(tmp_path, session_status=False)   # turned off on purpose: no line
    assert quiet.exited("cse_1") is None and capsys.readouterr().out == ""


@pytest.mark.parametrize("agent, run, exited", [
    ("IDLE", "FINISHED", True), ("IDLE", "ERROR", True), ("IDLE", "CANCELLED", True),
    ("IDLE", "EXPIRED", True), ("ARCHIVED", "RUNNING", True),
    ("ACTIVE", "CREATING", False), ("ACTIVE", "RUNNING", False),
    ("ACTIVE", "WAITING_FOR_BACKGROUND_WORK", False),
    ("ACTIVE", "SOMETHING_NEW", None), ("ACTIVE", None, None),
])
def test_cursor_run_status_says_whether_the_agent_has_exited(monkeypatch, agent, run, exited):
    from harness import providers
    monkeypatch.setenv("CK", "k")
    replies = {"/v1/agents/bc-1": {"id": "bc-1", "status": agent, "latestRunId": run and "run-2"},
               "/v1/agents/bc-1/runs/run-2": {"id": "run-2", "status": run}}
    monkeypatch.setattr(providers, "_post_json",
                        lambda url, headers, payload=None, method="POST":
                        replies[url.removeprefix("https://api.cursor.com")])
    cfg = Config(repo="o/r", state_dir="/tmp/x")
    assert providers.CursorCloud(cfg, {"api_key_env": "CK"}).exited("bc-1") is exited


def http_error(code, body):
    import io
    import urllib.error
    return urllib.error.HTTPError("https://api.test", code, "error", {}, io.BytesIO(body.encode()))


def test_cursor_agent_that_is_gone_has_exited_and_refuses_follow_ups(monkeypatch):
    from harness import providers
    monkeypatch.setenv("CK", "k")
    answers = {}

    def urlopen(request, timeout=None):
        raise answers[request.get_method()]

    monkeypatch.setattr(providers.urllib.request, "urlopen", urlopen)
    cursor = providers.CursorCloud(Config(repo="o/r", state_dir="/tmp/x"), {"api_key_env": "CK"})

    answers["GET"] = http_error(404, '{"error":{"code":"agent_not_found","message":"Agent not found"}}')
    assert cursor.exited("bc-1") is True                # deleted
    answers["GET"] = http_error(409, '{"error":{"code":"agent_archived","message":"Archived"}}')
    assert cursor.exited("bc-1") is True                # archived: nothing of it is running
    answers["GET"] = http_error(404, '{"error":{"code":"run_not_found","message":"Run not found"}}')
    assert cursor.exited("bc-1") is None                # the agent exists; its run is not readable
    answers["GET"] = http_error(404, "<html><body>404 Not Found</body></html>")
    assert cursor.exited("bc-1") is None                # a wrong api_url: not an answer about the agent
    answers["GET"] = http_error(404, '{"error":{"code":"not_found","message":"No such route"}}')
    assert cursor.exited("bc-1") is None                # a retired path: nor is this
    answers["GET"] = http_error(500, "oops")
    assert cursor.exited("bc-1") is None                # an outage says nothing
    answers["GET"] = http_error(401, "bad key")
    assert cursor.exited("bc-1") is None

    answers["POST"] = http_error(409, '{"error":{"code":"agent_busy","message":"A run is active"}}')
    with pytest.raises(Busy) as busy:                   # still serialized by the API
        cursor.follow_up("bc-1", "fix it")
    assert not isinstance(busy.value, Refused) and busy.value.status == 409
    answers["POST"] = http_error(409, '{"error":{"code":"agent_archived","message":"Archived"}}')
    with pytest.raises(Refused):                        # archived: waiting will not help
        cursor.follow_up("bc-1", "fix it")
    answers["POST"] = http_error(404, '{"error":{"code":"agent_not_found","message":"Agent not found"}}')
    with pytest.raises(Refused) as gone:
        cursor.follow_up("bc-1", "fix it")
    assert gone.value.status == 404
    answers["POST"] = http_error(502, "bad gateway")
    with pytest.raises(LaunchError) as outage:
        cursor.follow_up("bc-1", "fix it")
    assert not isinstance(outage.value, (Busy, Refused))

