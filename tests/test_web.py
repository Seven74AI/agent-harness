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

    store.set_meta("paused_until:cursor", now + 600)
    store.set_meta("pause_reason:cursor", "could not start a review (HTTP 401)")
    store.set_meta("paused_until:claude", now - 5)                        # over
    snap = web.snapshot(cfg.db_path, [cfg], now)
    assert snap["health"] == "running"              # one paused provider does not stop it
    assert snap["paused"] == [{"provider": "cursor", "left_s": 600,
                               "reason": "could not start a review (HTTP 401)"}]


def test_queue_lists_waiting_epics_and_blocked_stories(tmp_path):
    now = time.time()
    cfg, store = seeded(tmp_path, now)
    store.set_meta("last_tick", now)
    store.set_meta(
        "epic_note:o/r#5",
        "⏸️ Waiting on #1. This epic's stories start once those issues have finished building.")
    store.set_meta("epic_title:o/r#5", "Karaoke editor")
    store.set_meta(
        "epic_note:o/r#8",
        "⏸️ Waiting on a person for: #4 (`hitl`), #6 (`needs-human`). "
        "The other stories carry on where they do not depend on these.")
    store.set_meta("epic_title:o/r#8", "Music videos")
    store.set_meta("epic_note:o/r#9", "✅ All 2 stories of this epic are merged.")
    store.set_meta("epic_title:o/r#9", "Done epic")
    store.set_meta("epic_note:o/r#1", "")
    store.set_meta("story_waits:o/r", json.dumps([{
        "issue": 7, "title": "Curators <b>", "epic": 8,
        "epic_title": "Music videos", "waiting_on": [1, 2],
    }]))
    store.set_meta("story_waits:other/repo", "not json")

    queue = web.snapshot(cfg.db_path, [cfg], now)["queue"]
    assert [(item["kind"], item["issue"]) for item in queue] == [("epic", 5), ("story", 7), ("epic", 8)]
    epic, story, person = queue
    assert epic["title"] == "Karaoke editor"
    assert epic["issue_url"] == "https://github.com/o/r/issues/5"
    assert [w["issue"] for w in epic["waiting_on"]] == [1]
    assert epic["waiting_on"][0]["url"] == "https://github.com/o/r/issues/1"
    assert epic["waiting_on_person"] == []
    assert story["title"] == "Curators <b>"
    assert story["epic"] == 8 and story["epic_title"] == "Music videos"
    assert story["epic_url"] == "https://github.com/o/r/issues/8"
    assert [w["issue"] for w in story["waiting_on"]] == [1, 2]
    assert [(p["issue"], p["label"]) for p in person["waiting_on_person"]] == [(4, "hitl"), (6, "needs-human")]
    assert person["waiting_on_person"][0]["url"] == "https://github.com/o/r/issues/4"
    assert person["waiting_on"] == []


def test_queue_wait_links_are_not_stringified():
    """A nested array handed to el() used to become the anchor's URL."""
    html = open(os.path.join(os.path.dirname(__file__), "..", "harness", "dashboard.html"),
                encoding="utf-8").read()
    assert "children.flat(Infinity)" in html
    assert "item.waiting_on.map" not in html


def test_snapshot_lists_every_cost_without_counting_the_agent_twice(tmp_path):
    now = time.time()
    cfg, store = seeded(tmp_path, now)
    run_id = store.db.execute("SELECT id FROM runs WHERE issue = 1").fetchone()["id"]
    store.upsert_cost(now, provider="cursor", external_id="bc-1", part_id="", role="review",
                      status="agent", repo="o/r", issue=1, run_id=run_id, charged_usd=99)
    store.upsert_cost(now, provider="cursor", external_id="bc-1", part_id="run-1", role="review",
                      status="known", basis="cursor", charged_usd=0, list_usd=0.125,
                      input_tokens=10, output_tokens=4, repo="o/r", issue=1, run_id=run_id,
                      url="https://cursor.com/agents/bc-1")
    store.upsert_cost(now, provider="claude", external_id="cse_1", role="build",
                      status="unreported", repo="o/r", issue=1, run_id=run_id, note="no price")
    snap = web.snapshot(cfg.db_path, [cfg], now)
    totals = snap["costs"]["totals"]
    assert totals["sessions"] == 2 and totals["unreported"] == 1
    assert totals["charged_usd"] == 0 and totals["list_usd"] == 0.125
    assert [line["role"] for line in snap["costs"]["lines"]] == ["build", "review"]
    assert snap["costs"]["lines"][1]["url"].endswith("/bc-1")
    assert snap["costs"]["by_provider"][0]["provider"] == "claude"
    assert snap["active"][0]["cost"]["charged_usd"] == 0
    assert snap["active"][0]["cost"]["unreported"] == 1


def test_snapshot_shows_the_claude_plan_bars(tmp_path):
    now = time.time()
    cfg, store = seeded(tmp_path, now)
    store.set_meta("subscription_usage", json.dumps({
        "fetched_at": now - 30,
        "windows": [{"label": "Weekly", "percent": 39.3, "resets_at": "2026-12-12T05:00:00Z"}],
        "breakdown": [{"name": "Claude Code", "share": 100, "of_limit": 40}],
        "error": "",
    }))
    plan = web.snapshot(cfg.db_path, [cfg], now)["subscription"]
    assert plan["windows"] == [{"label": "Weekly", "percent": 39.3, "resets_at": "2026-12-12T05:00:00Z"}]
    assert plan["breakdown"][0]["name"] == "Claude Code"
    assert plan["ago_s"] == 30
    assert web.snapshot(cfg.db_path, [cfg], now)["subscription"]["windows"]


def test_snapshot_survives_a_database_from_before_costs(tmp_path):
    now = time.time()
    cfg, store = seeded(tmp_path, now)
    store.db.execute("DROP TABLE costs")
    store.db.commit()
    snap = web.snapshot(cfg.db_path, [cfg], now)
    assert snap["costs"]["lines"] == [] and snap["active"]


def test_board_puts_story_cost_on_the_epic_and_keeps_story_order(tmp_path):
    now = time.time()
    cfg, store = seeded(tmp_path, now)
    store.set_meta("board:o/r", json.dumps({"epics": [
        {"issue": 5, "title": "Karaoke", "seen_at": now, "stories": [
            {"issue": 8, "title": "Lyrics", "state": "closed", "labels": []},
            {"issue": 7, "title": "Waveform", "state": "open", "labels": ["in-progress"]},
            {"issue": 9, "title": "Export", "state": "open", "labels": ["hitl"]},
        ]},
        {"issue": 6, "title": "Done epic", "seen_at": now, "stories": [
            {"issue": 4, "title": "Old", "state": "closed", "labels": []},
        ]},
    ]}))
    store.set_meta("epic_note:o/r#5", "⏸️ Waiting on a person for: #9 (`hitl`). The other stories carry on.")
    store.set_meta("story_waits:o/r", json.dumps([
        {"issue": 7, "title": "Waveform", "epic": 5, "waiting_on": [3]},
    ]))
    run_id = store.db.execute("SELECT id FROM runs WHERE issue = 1").fetchone()["id"]
    store.upsert_cost(now, provider="cursor", external_id="bc-7", part_id="run-a", role="build",
                      status="known", basis="cursor", charged_usd=0, list_usd=1.25, model="grok-4.7",
                      repo="o/r", issue=7, run_id=run_id)
    store.upsert_cost(now, provider="cursor", external_id="bc-7", part_id="run-b", role="review",
                      status="known", basis="cursor", charged_usd=0, list_usd=0.25, model="grok-4.7",
                      repo="o/r", issue=7, run_id=run_id)
    store.upsert_cost(now, provider="claude", external_id="cse-8", role="build",
                      status="unreported", repo="o/r", issue=8, run_id=run_id)
    store.upsert_cost(now, provider="cursor", external_id="bc-8", part_id="run-c", role="build",
                      status="known", basis="cursor", charged_usd=0, list_usd=2, model="grok-4.7",
                      repo="o/r", issue=8, run_id=run_id)
    store.upsert_cost(now, provider="claude", external_id="cse-5", role="retrospective",
                      status="unreported", repo="o/r", issue=5, run_id=None)
    store.upsert_cost(now, provider="cursor", external_id="bc-agent", part_id="", role="build",
                      status="agent", charged_usd=99, repo="o/r", issue=7)
    board = web.snapshot(cfg.db_path, [cfg], now)["board"]
    assert [epic["issue"] for epic in board] == [5, 6]
    epic = board[0]
    assert [story["issue"] for story in epic["stories"]] == [8, 7, 9]
    assert epic["done"] == 1 and epic["total"] == 3
    assert epic["cost"]["charged_usd"] == 0
    assert epic["cost"]["list_usd"] == 3.5
    assert epic["cost"]["unreported"] == 2
    assert [(p["role"], p["provider"], p["models"], p["list_usd"], p["unreported"])
            for p in epic["cost"]["parts"]] == [
                ("build", "claude", [], None, 1),
                ("build", "cursor", ["grok-4.7"], 3.25, 0),
                ("review", "cursor", ["grok-4.7"], 0.25, 0),
                ("retrospective", "claude", [], None, 1),
            ]
    assert epic["stories"][0]["phase"] == "merged"
    assert epic["stories"][1]["phase"] == "blocked"
    assert epic["stories"][1]["cost"]["list_usd"] == 1.5
    assert epic["stories"][2]["phase"] == "person"
    assert epic["own"]["unreported"] == 1
    assert board[1]["rank"] > epic["rank"]


def test_board_falls_back_to_the_queue_before_an_epic_is_remembered(tmp_path):
    now = time.time()
    cfg, store = seeded(tmp_path, now)
    store.set_meta("epic_title:o/r#5", "Karaoke editor")
    store.set_meta(
        "epic_note:o/r#5",
        "⏸️ Waiting on #1. This epic's stories start once those issues have finished building.")
    store.set_meta("story_waits:o/r", json.dumps([{
        "issue": 7, "title": "Curators", "epic": 5, "epic_title": "Karaoke editor", "waiting_on": [1],
    }]))
    board = web.snapshot(cfg.db_path, [cfg], now)["board"]
    assert board[0]["issue"] == 5 and board[0]["title"] == "Karaoke editor"
    assert [story["issue"] for story in board[0]["stories"]] == [7]
    assert board[0]["stories"][0]["phase"] == "blocked"
    assert [item["issue"] for item in board[0]["waiting_on"]] == [1]


def test_a_stopped_run_keeps_its_reason_until_a_later_one_merges(tmp_path):
    now = time.time()
    cfg, store = seeded(tmp_path, now)
    store.set_meta("board:o/r", json.dumps({"epics": [{
        "issue": 5, "title": "Karaoke", "stories": [
            {"issue": 7, "title": "Waveform", "state": "open", "labels": []},
            {"issue": 8, "title": "Lyrics", "state": "closed", "labels": []},
        ],
    }]}))
    store.create_run(now - 100, repo="o/r", issue=7, title="Waveform", provider="claude",
                     state="needs_human", pr=12, error="PR #12 still not approved after 3 review rounds")
    store.create_run(now - 200, repo="o/r", issue=8, title="Lyrics", provider="claude",
                     state="needs_human", pr=9, error="old failure")
    store.create_run(now - 50, repo="o/r", issue=8, title="Lyrics", provider="claude",
                     state="merged", pr=10)
    store.create_run(now - 80, repo="o/r", issue=5, title="Karaoke", provider="claude",
                     state="needs_human", pr=11, error="PR #11 still not approved after 3 review rounds")
    store.create_run(now - 30, repo="o/r", issue=99, title="Loose", provider="claude",
                     state="failed", error="no pull request after 180 min")
    snap = web.snapshot(cfg.db_path, [cfg], now)
    epic = snap["board"][0]
    assert epic["failure"] == "PR #11 still not approved after 3 review rounds"
    assert epic["failure_pr"] == "https://github.com/o/r/pull/11"
    assert epic["stories"][0]["detail"] == "PR #12 still not approved after 3 review rounds"
    assert epic["stories"][0]["pr_url"] == "https://github.com/o/r/pull/12"
    assert epic["stories"][1]["phase"] == "merged" and epic["stories"][1]["detail"] == ""
    assert [(row["issue"], row["error"]) for row in snap["stopped"]] == [
        (99, "no pull request after 180 min")]


def test_dashboard_shows_epics_as_a_board():
    html = open(os.path.join(os.path.dirname(__file__), "..", "harness", "dashboard.html"),
                encoding="utf-8").read()
    assert 'id="epics"' in html
    assert "function renderBoard(" in html and "function costView(" in html
    assert "d.board" in html
    assert 'id="recent"' not in html and 'id="costs"' not in html
    assert "failure" in html


def test_dashboard_explains_charged_and_list_price():
    html = open(os.path.join(os.path.dirname(__file__), "..", "harness", "dashboard.html"),
                encoding="utf-8").read()
    assert "Charged is what the provider billed" in html
    assert "function money(" in html


def test_status_prints_every_cost(tmp_path, capsys):
    from harness.cli import status
    now = time.time()
    cfg, store = seeded(tmp_path, now)
    store.upsert_cost(now, provider="claude", external_id="cse_1", role="build",
                      status="unreported", repo="o/r", issue=1)
    store.upsert_cost(now, provider="cursor", external_id="bc-1", part_id="run-1", role="review",
                      status="known", charged_usd=1.5, list_usd=2, repo="o/r", issue=2)
    status([cfg], store, 0)
    out = capsys.readouterr().out
    assert "Costs (2):" in out and "not reported" in out and "charged $1.50" in out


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



# ---- resume from the dashboard ----------------------------------------------------------

import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer


def test_resume_lifts_one_provider(tmp_path):
    cfg = Config(repo="o/r", state_dir=str(tmp_path), providers={"claude": {}, "cursor": {}})
    store = Store(cfg.db_path)
    store.set_meta("paused_until:cursor", time.time() + 600)
    store.set_meta("paused_until:claude", time.time() + 600)
    assert web.resume(cfg.db_path, [cfg], "cursor") == ["cursor"]
    assert web.snapshot(cfg.db_path, [cfg])["paused"][0]["provider"] == "claude"
    assert web.resume(cfg.db_path, [cfg], "cursor") == []                # already lifted
    try:
        web.resume(cfg.db_path, [cfg], "x'; DROP TABLE runs")
        raise AssertionError("unknown provider accepted")
    except ValueError:
        pass


def test_same_origin():
    assert web.same_origin({})                                           # curl, no Origin
    assert web.same_origin({"Origin": "https://build.example.com", "Host": "build.example.com"})
    assert web.same_origin({"Origin": "https://build.example.com", "Host": "127.0.0.1:8787",
                            "X-Forwarded-Host": "build.example.com"})
    assert not web.same_origin({"Origin": "https://evil.test", "Host": "build.example.com"})


def test_resume_endpoint_over_http(tmp_path, monkeypatch):
    cfg = Config(repo="o/r", state_dir=str(tmp_path), providers={"cursor": {}})
    store = Store(cfg.db_path)
    store.set_meta("paused_until:cursor", time.time() + 600)
    servers = []
    monkeypatch.setattr(web, "ThreadingHTTPServer",
                        lambda addr, handler: servers.append(ThreadingHTTPServer(("127.0.0.1", 0), handler))
                        or servers[-1])
    threading.Thread(target=web.serve, args=([cfg], "127.0.0.1", 0), daemon=True).start()
    for _ in range(100):
        if servers:
            break
        time.sleep(0.02)
    base = f"http://127.0.0.1:{servers[0].server_address[1]}"

    def post(headers, body=b'{"provider": "cursor"}'):
        req = urllib.request.Request(base + "/api/resume", data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, None

    good = {"Content-Type": "application/json", "X-Harness-Action": "resume"}
    assert post({"Content-Type": "application/json"})[0] == 403          # no action header
    assert post({**good, "Origin": "https://evil.test"})[0] == 403       # another site
    assert post({**good, "Content-Type": "text/plain"})[0] == 403        # a plain form post
    assert web.snapshot(cfg.db_path, [cfg])["paused"]                   # still paused
    assert post(good) == (200, {"lifted": ["cursor"]})
    assert web.snapshot(cfg.db_path, [cfg])["paused"] == []
    assert post(good, b'{"provider": "nope"}')[0] == 400
    servers[0].shutdown()
