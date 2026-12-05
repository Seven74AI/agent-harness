import time

from harness import web
from harness.config import Config
from harness.store import Store


def seeded(tmp_path, now):
    cfg = Config(repo="o/r", state_dir=str(tmp_path), providers={"claude": {}})
    store = Store(cfg.db_path)
    a = store.create_run(now - 600, repo="o/r", issue=1, title="<b>One</b>", provider="claude",
                         state="building", url="https://claude.ai/code/s1")
    b = store.create_run(now - 900, repo="o/r", issue=2, title="Two", provider="claude",
                         state="pr_open", pr=7, note="CI failed; waiting for the agent to fix it",
                         url="javascript:alert(1)")
    store.create_run(now - 5000, repo="o/r", issue=3, title="Three", provider="claude",
                     state="merged", pr=5)
    store.event(now - 10, "o/r", 1, "build started")
    return cfg, store


def test_snapshot_reports_health_stages_and_links(tmp_path):
    now = time.time()
    cfg, store = seeded(tmp_path, now)
    snap = web.snapshot(cfg.db_path, [cfg], now)
    assert snap["health"] == "stale" and snap["tick_age_s"] is None       # never ticked

    store.set_meta("last_tick", now - 30)
    snap = web.snapshot(cfg.db_path, [cfg], now)
    assert snap["health"] == "running"
    one, two = snap["active"]
    assert (one["stage"], one["attention"]) == ("build", False)
    assert (two["stage"], two["attention"]) == ("ci", True)
    assert two["pr_url"] == "https://github.com/o/r/pull/7"
    assert one["session_url"] == "https://claude.ai/code/s1"
    assert two["session_url"] == ""                                      # only https links pass
    assert snap["week"]["merged"] == 1 and snap["providers"][0]["builds"] == 3
    assert snap["events"][0]["message"] == "build started"

    store.set_meta("paused_until", now + 600)
    store.set_meta("pause_reason", "claude: HTTP 401")
    snap = web.snapshot(cfg.db_path, [cfg], now)
    assert snap["health"] == "paused" and snap["pause_reason"] == "claude: HTTP 401"


def test_stage_mapping():
    def at(state, note=""):
        return web.stage({"state": state, "note": note})
    assert at("pr_open", "waiting for CI") == ("ci", False)
    assert at("pr_open", "review 2 in progress (cursor)") == ("review", False)
    assert at("pr_open", "changes requested; waiting for the agent to push fixes") == ("review", True)
    assert at("pr_open", "merge blocked: 405") == ("merge", True)
    assert at("pr_open", "approval failed: HTTP 401") == ("merge", True)
