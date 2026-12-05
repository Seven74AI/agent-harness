"""Read-only web dashboard: `python -m harness -c harness.toml web`.

Serves one page and one JSON endpoint from the dispatcher's SQLite state. It never
writes to the database and never talks to GitHub or the providers.
"""

import base64
import hmac
import ipaddress
import json
import os
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DAY = 86400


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
    out["review_url"] = row["review_url"] if row["review_url"].startswith("https://") else ""
    out["age_s"] = int(now - row["launched_at"])
    out["updated_s"] = int(now - row["updated_at"])
    out["duration_s"] = int(row["updated_at"] - row["launched_at"])
    if row["state"] in ("building", "pr_open"):
        out["stage"], out["attention"] = stage(row)
    return out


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
    paused = float(meta.get("paused_until", 0)) > now
    tick_age = int(now - last_tick) if last_tick else None
    if paused:
        health = "paused"
    elif tick_age is None or tick_age > max(300, 5 * cfg.poll_seconds):
        health = "stale"
    else:
        health = "running"
    return {
        "now": int(now),
        "repos": [c.repo for c in cfgs],
        "health": health,
        "tick_age_s": tick_age,
        "pause_reason": meta.get("pause_reason", "") if paused else "",
        "pause_left_s": int(float(meta.get("paused_until", 0)) - now) if paused else 0,
        "max_concurrent": cfg.max_concurrent,
        "weights": cfg.weights,
        "week": {"merged": week.get("merged", 0), "needs_human": week.get("needs_human", 0),
                 "failed": week.get("failed", 0)},
        "active": [_run(r, now) for r in active],
        "recent": [_run(r, now) for r in recent],
        "providers": [{**dict(p), "avg_merge_s": int(p["avg_merge_s"] or 0)} for p in providers],
        "events": [{"ago_s": int(now - e["ts"]), "repo": e["repo"], "issue": e["issue"],
                    "message": e["message"]} for e in events],
    }


def serve(cfgs, host, port):
    password = os.environ.get("HARNESS_DASHBOARD_PASSWORD", "")
    if not password and not ipaddress.ip_address(host).is_loopback:
        raise SystemExit("refusing to listen on a non-loopback address without "
                         "HARNESS_DASHBOARD_PASSWORD; put it behind a reverse proxy instead")
    db_path = cfgs[0].db_path
    with open(os.path.join(HERE, "dashboard.html"), "rb") as f:
        page = f.read()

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
            self._send(404, b"not found", "text/plain")

        def log_message(self, *args):
            pass

    print(f"harness dashboard on http://{host}:{port}", flush=True)
    ThreadingHTTPServer((host, port), Handler).serve_forever()
