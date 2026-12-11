"""Read-only web dashboard: `python -m harness -c harness.toml web`.

Serves the dashboard and its JSON from the dispatcher's SQLite state, plus a page per
local run that shows the agent's log. The queue is the dispatcher's current epic notes
and the stories it skipped because they are blocked. Its one action is lifting a provider
pause (POST /api/resume), the same as `harness resume`. It never talks to GitHub or the
providers, and cannot start, stop or change a build.
"""

import base64
import hmac
import ipaddress
import json
import os
import re
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DAY = 86400
LOG_NAME = re.compile(r"run-\d+\.log")
LOG_TAIL = 512 * 1024       # bytes of a log shown at most (its end)
ITEM_MAX = 4000             # characters of one message or tool result shown at most


_PERSON_WAIT = re.compile(r"#(\d+) \(`([^`]*)`\)")
_WAITING_ON = re.compile(r"Waiting on ([^.]+)\.")


def _issue_url(repo, number):
    return f"https://github.com/{repo}/issues/{number}"


def _story_queue_item(repo, row):
    if not isinstance(row, dict) or not isinstance(row.get("issue"), int):
        return None
    waiting_on = row.get("waiting_on")
    if (not isinstance(waiting_on, list) or not waiting_on
            or not all(isinstance(n, int) for n in waiting_on)):
        return None
    epic = row.get("epic") if isinstance(row.get("epic"), int) else None
    return {
        "kind": "story", "repo": repo, "issue": row["issue"],
        "title": row.get("title") if isinstance(row.get("title"), str) else "",
        "issue_url": _issue_url(repo, row["issue"]),
        "epic": epic,
        "epic_title": row.get("epic_title") if isinstance(row.get("epic_title"), str) else "",
        "epic_url": _issue_url(repo, epic) if epic else "",
        "waiting_on": [{"issue": n, "url": _issue_url(repo, n)} for n in waiting_on],
        "waiting_on_person": [],
    }


def queue(meta):
    """Epics and stories the dispatcher is holding, from the notes it already stored.

    Finished-epic notes and an empty note are not a queue. A story row is one the
    dispatcher skipped because an open issue still blocks it.
    """
    items = []
    for key, text in meta.items():
        if key.startswith("epic_note:") and text:
            repo, sep, num = key[len("epic_note:"):].rpartition("#")
            if not sep or not num.isdecimal():
                continue
            issue = int(num)
            person = [{"issue": int(n), "label": label, "url": _issue_url(repo, int(n))}
                      for n, label in _PERSON_WAIT.findall(text)]
            waiting = []
            if not person:
                found = _WAITING_ON.search(text)
                if found and not found.group(1).startswith("a person"):
                    waiting = [{"issue": int(n), "url": _issue_url(repo, int(n))}
                               for n in re.findall(r"#(\d+)", found.group(1))]
            if not person and not waiting:
                continue
            items.append({
                "kind": "epic", "repo": repo, "issue": issue,
                "title": meta.get(f"epic_title:{repo}#{issue}", ""),
                "issue_url": _issue_url(repo, issue),
                "epic": None, "epic_title": "", "epic_url": "",
                "waiting_on": waiting, "waiting_on_person": person,
            })
        elif key.startswith("story_waits:"):
            repo = key[len("story_waits:"):]
            try:
                rows = json.loads(text)
            except ValueError:
                continue
            if not isinstance(rows, list):
                continue
            for row in rows:
                item = _story_queue_item(repo, row)
                if item:
                    items.append(item)
    items.sort(key=lambda item: (item["repo"], item["issue"], item["kind"] != "epic"))
    return items


def stage(run):
    """(stage, needs_attention) for an active run, from its state and note."""
    if run["state"] == "building":
        return "build", False
    note = run["note"]
    if note.startswith(("merge blocked", "approval failed")):
        return "merge", True
    if note.startswith("changes requested"):
        return "review", True
    if note.startswith("review"):
        return "review", False
    return "ci", note.startswith(("CI failed", "pull request is a draft"))


def _run(row, now):
    repo = row["repo"]
    out = {k: row[k] for k in ("id", "repo", "issue", "title", "provider", "state", "attempt",
                               "pr", "note", "error", "review_provider", "review_rounds")}
    out["issue_url"] = f"https://github.com/{repo}/issues/{row['issue']}"
    out["pr_url"] = f"https://github.com/{repo}/pull/{row['pr']}" if row["pr"] else ""
    out["session_url"] = row["url"] if row["url"].startswith("https://") else ""
    out["log_url"] = f"/log/{row['id']}" if LOG_NAME.fullmatch(os.path.basename(row["url"])) else ""
    out["review_url"] = row["review_url"] if row["review_url"].startswith("https://") else ""
    out["age_s"] = int(now - row["launched_at"])
    out["updated_s"] = int(now - row["updated_at"])
    out["duration_s"] = int(row["updated_at"] - row["launched_at"])
    if row["state"] in ("building", "pr_open"):
        out["stage"], out["attention"] = stage(row)
    return out


def log_dirs(cfgs):
    """Directories local runs write their logs to, as configured."""
    return {os.path.realpath(c.providers["local"]["workdir"]) for c in cfgs
            if c.providers.get("local", {}).get("workdir")}


def _clip(text):
    text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    return text if len(text) <= ITEM_MAX else text[:ITEM_MAX] + f"\n… ({len(text) - ITEM_MAX} more characters)"


def _tool_input(name, data):
    for key in ("command", "file_path", "pattern", "url", "description"):
        if isinstance(data, dict) and data.get(key):
            return f"{name}: {data[key]}"
    return f"{name}: {_clip(data)}"


def log_items(text):
    """A `claude -p --output-format stream-json` log as readable items {kind, text}.

    Lines that are not JSON (another agent CLI, or errors) are shown as they are.
    """
    items = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            items.append({"kind": "raw", "text": _clip(line)})
            continue
        if not isinstance(event, dict):
            items.append({"kind": "raw", "text": _clip(line)})
            continue
        kind = event.get("type")
        content = (event.get("message") or {}).get("content")
        if kind == "system" and event.get("subtype") == "init":
            items.append({"kind": "system",
                          "text": f"Session started ({event.get('model', 'unknown model')}) "
                                  f"in {event.get('cwd', '?')}"})
        elif kind == "assistant" and isinstance(content, list):
            for part in content:
                if part.get("type") == "text" and part.get("text", "").strip():
                    items.append({"kind": "text", "text": _clip(part["text"].strip())})
                elif part.get("type") == "tool_use":
                    items.append({"kind": "tool",
                                  "text": _tool_input(part.get("name", "tool"), part.get("input"))})
        elif kind == "user" and isinstance(content, list):
            for part in content:
                if part.get("type") != "tool_result":
                    continue
                out = part.get("content")
                if isinstance(out, list):
                    out = "\n".join(p.get("text", "") for p in out if isinstance(p, dict))
                items.append({"kind": "error" if part.get("is_error") else "output",
                              "text": _clip(out or "(no output)")})
        elif kind == "result":
            cost = event.get("total_cost_usd")
            secs = int((event.get("duration_ms") or 0) / 1000)
            head = (f"Finished: {event.get('subtype', '')}, {event.get('num_turns', '?')} turns, "
                    f"{secs // 60} min {secs % 60} s" + (f", ${cost:.2f}" if cost else ""))
            items.append({"kind": "final", "text": head + ("\n\n" + _clip(event["result"])
                                                           if event.get("result") else "")})
    return items


def read_log(db_path, cfgs, run_id):
    """The run's log as data for the log page, or None if there is no such log to show.

    Only `run-<n>.log` files directly in a configured local workdir are served, so a
    value in the database can never make the page read another file.
    """
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    finally:
        db.close()
    if row is None or not LOG_NAME.fullmatch(os.path.basename(row["url"])):
        return None
    path = os.path.realpath(row["url"])
    if os.path.dirname(path) not in log_dirs(cfgs):
        return None
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - LOG_TAIL))
            data = f.read()
    except OSError:
        return None
    if size > LOG_TAIL:
        data = data.split(b"\n", 1)[-1]   # drop the partial first line
    return {"repo": row["repo"], "issue": row["issue"], "title": row["title"],
            "state": row["state"], "note": row["note"], "error": row["error"],
            "issue_url": f"https://github.com/{row['repo']}/issues/{row['issue']}",
            "pr_url": f"https://github.com/{row['repo']}/pull/{row['pr']}" if row["pr"] else "",
            "size": size, "truncated": size > LOG_TAIL,
            "items": log_items(data.decode("utf-8", errors="replace"))}


def snapshot(db_path, cfgs, now=None):
    """Everything the page shows, as plain data."""
    now = now or time.time()
    cfg = cfgs[0]
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        meta = {r["key"]: r["value"] for r in db.execute("SELECT key, value FROM meta")}
        active = db.execute(
            "SELECT * FROM runs WHERE state IN ('building', 'pr_open') ORDER BY id").fetchall()
        recent = db.execute(
            "SELECT * FROM runs WHERE state NOT IN ('building', 'pr_open') "
            "ORDER BY updated_at DESC LIMIT 30").fetchall()
        events = db.execute("SELECT * FROM events ORDER BY id DESC LIMIT 60").fetchall()
        week = dict(db.execute(
            "SELECT state, COUNT(*) FROM runs WHERE updated_at > ? GROUP BY state",
            (now - 7 * DAY,)).fetchall())
        providers = db.execute(
            "SELECT provider, COUNT(*) AS builds, SUM(state = 'merged') AS merged, "
            "SUM(state = 'needs_human') AS needs_human, SUM(state = 'failed') AS failed, "
            "AVG(CASE WHEN state = 'merged' THEN updated_at - launched_at END) AS avg_merge_s "
            "FROM runs WHERE launched_at > ? GROUP BY provider ORDER BY provider",
            (now - 30 * DAY,)).fetchall()
    finally:
        db.close()
    last_tick = float(meta.get("last_tick", 0))
    paused = [{"provider": k.split(":", 1)[1], "left_s": int(float(v) - now),
               "reason": meta.get(f"pause_reason:{k.split(':', 1)[1]}", "")}
              for k, v in sorted(meta.items())
              if k.startswith("paused_until:") and float(v) > now]
    tick_age = int(now - last_tick) if last_tick else None
    if tick_age is None or tick_age > max(300, 5 * cfg.poll_seconds):
        health = "stale"
    else:
        health = "running"
    return {
        "now": int(now),
        "repos": [c.repo for c in cfgs],
        "health": health,
        "tick_age_s": tick_age,
        "paused": paused,   # providers whose launches are paused after an outage
        "max_concurrent": cfg.max_concurrent,
        "weights": cfg.weights,
        "week": {"merged": week.get("merged", 0), "needs_human": week.get("needs_human", 0),
                 "failed": week.get("failed", 0)},
        "active": [_run(r, now) for r in active],
        "queue": queue(meta),
        "recent": [_run(r, now) for r in recent],
        "providers": [{**dict(p), "avg_merge_s": int(p["avg_merge_s"] or 0)} for p in providers],
        "events": [{"ago_s": int(now - e["ts"]), "repo": e["repo"], "issue": e["issue"],
                    "message": e["message"]} for e in events],
    }


def resume(db_path, cfgs, provider):
    """Lift one provider's pause, as `harness resume <provider>` does. Returns lifted names."""
    from .store import Store
    if not any(provider in c.providers for c in cfgs):
        raise ValueError(f"unknown provider {provider!r}")
    store = Store(db_path)
    try:
        return store.lift_pauses(provider)
    finally:
        store.db.close()


def same_origin(headers):
    """True unless the browser says the request comes from another site."""
    origin = headers.get("Origin")
    if origin is None:
        return True
    host = headers.get("X-Forwarded-Host") or headers.get("Host") or ""
    return origin.split("://", 1)[-1].rstrip("/") == host.split(",")[0].strip()


def serve(cfgs, host, port):
    password = os.environ.get("HARNESS_DASHBOARD_PASSWORD", "")
    if not password and not ipaddress.ip_address(host).is_loopback:
        raise SystemExit("refusing to listen on a non-loopback address without "
                         "HARNESS_DASHBOARD_PASSWORD; put it behind a reverse proxy instead")
    db_path = cfgs[0].db_path
    with open(os.path.join(HERE, "dashboard.html"), "rb") as f:
        page = f.read()
    with open(os.path.join(HERE, "log.html"), "rb") as f:
        log_page = f.read()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype, extra=()):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; "
                             "script-src 'unsafe-inline'; connect-src 'self'")
            for key, value in extra:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self):
            if not password:
                return True
            header = self.headers.get("Authorization", "")
            try:
                supplied = base64.b64decode(header.removeprefix("Basic ")).decode().partition(":")[2]
            except ValueError:
                return False
            return hmac.compare_digest(supplied.encode(), password.encode())

        def do_GET(self):
            if not self._authorized():
                return self._send(401, b"authentication required", "text/plain",
                                  [("WWW-Authenticate", 'Basic realm="agent-harness"')])
            if self.path == "/":
                return self._send(200, page, "text/html; charset=utf-8")
            if self.path == "/api/state":
                try:
                    body = json.dumps(snapshot(db_path, cfgs)).encode()
                except sqlite3.Error as e:
                    return self._send(503, json.dumps({"error": str(e)}).encode(), "application/json")
                return self._send(200, body, "application/json")
            match = re.fullmatch(r"/(api/)?log/(\d+)", self.path)
            if match and not match.group(1):
                return self._send(200, log_page, "text/html; charset=utf-8")
            if match:
                try:
                    data = read_log(db_path, cfgs, int(match.group(2)))
                except sqlite3.Error as e:
                    return self._send(503, json.dumps({"error": str(e)}).encode(), "application/json")
                if data is None:
                    return self._send(404, b'{"error": "no log for this run"}', "application/json")
                return self._send(200, json.dumps(data).encode(), "application/json")
            self._send(404, b"not found", "text/plain")

        def do_POST(self):
            if not self._authorized():
                return self._send(401, b"authentication required", "text/plain",
                                  [("WWW-Authenticate", 'Basic realm="agent-harness"')])
            if self.path != "/api/resume":
                return self._send(404, b"not found", "text/plain")
            # A cross-site page cannot send this header or a JSON body without a CORS
            # preflight, which this server never answers: the browser blocks the request.
            if (self.headers.get("X-Harness-Action") != "resume"
                    or not self.headers.get("Content-Type", "").startswith("application/json")
                    or not same_origin(self.headers)):
                return self._send(403, b'{"error": "refused"}', "application/json")
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 4096)
                provider = json.loads(self.rfile.read(length) or b"{}").get("provider")
                lifted = resume(db_path, cfgs, str(provider))
            except (ValueError, AttributeError) as e:
                return self._send(400, json.dumps({"error": str(e)}).encode(), "application/json")
            except sqlite3.Error as e:
                return self._send(503, json.dumps({"error": f"cannot write the database: {e}"}).encode(),
                                  "application/json")
            print(f"dashboard: pause lifted for {', '.join(lifted) or 'nothing'}", flush=True)
            return self._send(200, json.dumps({"lifted": lifted}).encode(), "application/json")

        def log_message(self, *args):
            pass

    print(f"harness dashboard on http://{host}:{port}", flush=True)
    ThreadingHTTPServer((host, port), Handler).serve_forever()
