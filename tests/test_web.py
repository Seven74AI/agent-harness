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


# ---- local run logs -------------------------------------------------------------------

import json
import os

STREAM = "\n".join(json.dumps(e) for e in [
    {"type": "system", "subtype": "init", "model": "m-1", "cwd": "/srv/agent-work/run-1"},
    {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Reading the issue."},
        {"type": "tool_use", "name": "Bash", "input": {"command": "npm test"}}]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "content": [{"type": "text", "text": "1 failed"}], "is_error": True}]}},
    {"type": "result", "subtype": "success", "num_turns": 3, "duration_ms": 125000,
     "total_cost_usd": 0.5, "result": "Opened PR #12."},
]) + "\nnot json: gh error\n"


def test_log_items_reads_stream_json():
    items = web.log_items(STREAM)
    assert [i["kind"] for i in items] == ["system", "text", "tool", "error", "final", "raw"]
    assert items[2]["text"] == "Bash: npm test"
    assert items[3]["text"] == "1 failed"
    assert items[4]["text"].startswith("Finished: success, 3 turns, 2 min 5 s, $0.50")
    assert "Opened PR #12." in items[4]["text"]
    assert items[5]["text"] == "not json: gh error"


def local_setup(tmp_path, log_path):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    cfg = Config(repo="o/r", state_dir=str(tmp_path), providers={"local": {"workdir": str(work)}})
    store = Store(cfg.db_path)
    run = store.create_run(time.time(), repo="o/r", issue=4, title="Local", provider="local",
                           state="building", url=str(log_path))
    return cfg, run


def test_local_run_log_is_linked_and_served(tmp_path):
    log = tmp_path / "work" / "run-123.log"
    cfg, run = local_setup(tmp_path, log)
    log.write_text(STREAM)
    snap = web.snapshot(cfg.db_path, [cfg])
    assert snap["active"][0]["log_url"] == f"/log/{run}"
    assert snap["active"][0]["session_url"] == ""
    data = web.read_log(cfg.db_path, [cfg], run)
    assert data["issue"] == 4 and data["items"][1]["text"] == "Reading the issue."
    assert web.read_log(cfg.db_path, [cfg], run + 1) is None            # no such run


def test_only_run_logs_in_the_workdir_are_served(tmp_path):
    outside = tmp_path / "run-9.log"                                    # right name, wrong place
    outside.write_text("secret")
    cfg, run = local_setup(tmp_path, outside)
    assert web.read_log(cfg.db_path, [cfg], run) is None
    env = tmp_path / "work" / "agent.env"                               # in place, wrong name
    env.write_text("secret")
    cfg, run = local_setup(tmp_path, env)
    assert web.read_log(cfg.db_path, [cfg], run) is None
    assert web.snapshot(cfg.db_path, [cfg])["active"][-1]["log_url"] == ""
    link = tmp_path / "work" / "run-7.log"                              # symlink pointing out
    os.symlink(outside, link)
    cfg, run = local_setup(tmp_path, link)
    assert web.read_log(cfg.db_path, [cfg], run) is None


def test_long_log_shows_its_end(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "LOG_TAIL", 200)
    log = tmp_path / "work" / "run-5.log"
    cfg, run = local_setup(tmp_path, log)
    log.write_text("\n".join(f"line {i}" for i in range(100)))
    data = web.read_log(cfg.db_path, [cfg], run)
    assert data["truncated"] and data["items"][-1]["text"] == "line 99"
    assert all(i["text"].startswith("line ") for i in data["items"])    # no partial first line
