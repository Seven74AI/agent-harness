import random

import pytest

from harness.config import Config
from harness.engine import Engine, blockers
from harness.github import VERDICT_RE, GitHubError, closing_re
from harness.providers import Launch, LaunchError
from harness.store import Store


class FakeGitHub:
    def __init__(self):
        self.issues = {}      # n -> {"number", "title", "body", "labels": set, "open": bool}
        self.prs = {}         # n -> {"issue", "sha", "state", "merged", "checks", "comments"}
        self.comments = []
        self.merge_error = None
        self.files = {}
        self.subs = {}        # epic -> [story numbers], in the epic's order
        self.blocks = {}      # n -> [numbers it is blocked by], GitHub's relation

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

    def close_issue(self, n):
        self.issues[n]["open"] = False

    def find_pr_for_issue(self, issue, since_iso):
        return next((n for n, p in self.prs.items()
                     if p["issue"] == issue and p["state"] == "open"), None)

    def pr(self, n):
        p = self.prs[n]
        return {"merged": p["merged"], "state": p["state"], "head": {"sha": p["sha"]},
                "draft": p.get("draft", False)}

    def checks(self, sha):
        return next(p["checks"] for p in self.prs.values() if p["sha"] == sha)

    def find_verdict(self, pr, token, authors=None):
        for entry in self.prs[pr]["comments"]:
            author, body = entry if isinstance(entry, tuple) else ("cursor[bot]", entry)
            if authors and author.lower() not in {a.lower() for a in authors}:
                continue
            for verdict, found in VERDICT_RE.findall(body):
                if found == token:
                    return verdict
        return None

    def merge(self, pr, sha, method):
        if self.merge_error:
            raise GitHubError(self.merge_error)
        assert self.prs[pr]["sha"] == sha
        self.prs[pr].update(merged=True, state="closed")


class FakeProvider:
    def __init__(self, name):
        self.name, self.launches, self.error, self.dead = name, [], None, False

    def launch(self, prompt, pr=None):
        if self.error:
            raise LaunchError(self.error)
        self.launches.append((prompt, pr))
        return Launch(f"{self.name}-{len(self.launches)}", f"https://example.test/{self.name}")

    def exited(self, external_id):
        return self.dead


class Harness:
    def __init__(self, tmp_path, repo="o/r", store=None, approving=False, **overrides):
        self.now = 1_000_000.0
        self.cfg = Config(repo=repo, state_dir=str(tmp_path), weights={"claude": 100, "cursor": 0},
                          **overrides)
        self.gh = FakeGitHub()
        self.claude, self.cursor, self.local = (FakeProvider(n) for n in ("claude", "cursor", "local"))
        self.providers = {"claude": self.claude, "cursor": self.cursor, "local": self.local}
        self.store = store or Store(":memory:")
        self.notes = []
        self.approvals = []
        self.engine = Engine(self.cfg, self.store, self.gh, self.providers, clock=lambda: self.now,
                             rng=random.Random(1), notifier=self.notes.append,
                             approver=self if approving else None)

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
        self.engine.tick()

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
    h.tick()                                # attempt 1 fails, attempt 2 starts
    h.tick()
    assert h.state(1) == "needs_human"
    assert "exited without opening" in h.last(1)["error"]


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
                        lambda url, headers, payload: sent.update(payload) or {"agent": {"id": "bc-1"}})
    cfg = Config(repo="o/r", state_dir="/tmp/x")
    providers.CursorCloud(cfg, {"api_key_env": "CK", "model": "m1",
                                "model_params": {"effort": "medium"}}).launch("p", pr=3)
    assert sent["model"] == {"id": "m1", "params": [{"id": "effort", "value": "medium"}]}
    assert sent["repos"][0]["prUrl"].endswith("/pull/3") and sent["autoCreatePR"] is False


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
