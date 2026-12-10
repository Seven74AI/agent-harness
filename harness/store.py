"""SQLite state: one row per build attempt, plus an event log."""

import sqlite3

ACTIVE = ("building", "pr_open")

ADDED_COLUMNS = [  # columns added after the first release, as (name, declaration)
    ("followup_key", "TEXT NOT NULL DEFAULT ''"),
    ("rerun_sha", "TEXT NOT NULL DEFAULT ''"),
    ("rerun_at", "REAL"),
    ("rerun_failed", "TEXT NOT NULL DEFAULT ''"),
    ("checks_none_at", "REAL"),
    ("checks_none_sha", "TEXT NOT NULL DEFAULT ''"),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL,
    issue INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL,
    state TEXT NOT NULL,            -- building | pr_open | merged | failed | needs_human
    attempt INTEGER NOT NULL DEFAULT 1,
    external_id TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    pr INTEGER,
    note TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    launched_at REAL NOT NULL,
    pr_opened_at REAL,
    updated_at REAL NOT NULL,
    review_sha TEXT NOT NULL DEFAULT '',
    review_token TEXT NOT NULL DEFAULT '',
    review_provider TEXT NOT NULL DEFAULT '',
    review_url TEXT NOT NULL DEFAULT '',
    review_at REAL,
    review_rounds INTEGER NOT NULL DEFAULT 0,
    approved_sha TEXT NOT NULL DEFAULT '',
    followup_key TEXT NOT NULL DEFAULT '',  -- last follow-up sent to the builder
    rerun_sha TEXT NOT NULL DEFAULT '',     -- commit whose failed CI jobs were run again
    rerun_at REAL,
    rerun_failed TEXT NOT NULL DEFAULT '',  -- checks that failed before that re-run
    checks_none_at REAL,                    -- when CI first reported no checks at all
    checks_none_sha TEXT NOT NULL DEFAULT ''  -- the head commit that timestamp belongs to
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    repo TEXT NOT NULL DEFAULT '',
    issue INTEGER,
    message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(runs)")}
        for name, decl in ADDED_COLUMNS:  # database created by an older version
            if name not in cols:
                self.db.execute(f"ALTER TABLE runs ADD COLUMN {name} {decl}")
        self.db.commit()

    def create_run(self, now, **fields):
        fields.update(launched_at=now, updated_at=now)
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        cur = self.db.execute(f"INSERT INTO runs ({cols}) VALUES ({marks})", list(fields.values()))
        self.db.commit()
        return cur.lastrowid

    def update_run(self, run_id, now, **fields):
        fields["updated_at"] = now
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(f"UPDATE runs SET {sets} WHERE id = ?", [*fields.values(), run_id])
        self.db.commit()

    def run(self, run_id):
        return self.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()

    def active_runs(self, repo=None):
        """Runs in flight, for one repo or (repo=None) across all of them."""
        return self.db.execute(
            "SELECT * FROM runs WHERE state IN (?, ?) AND (? IS NULL OR repo = ?) ORDER BY id",
            (*ACTIVE, repo, repo)).fetchall()

    def last_run(self, repo, issue):
        return self.db.execute(
            "SELECT * FROM runs WHERE repo = ? AND issue = ? ORDER BY id DESC LIMIT 1",
            (repo, issue)).fetchone()

    def recent_runs(self, limit):
        return self.db.execute(
            "SELECT * FROM runs WHERE state NOT IN (?, ?) ORDER BY updated_at DESC LIMIT ?",
            (*ACTIVE, limit)).fetchall()

    def event(self, now, repo, issue, message):
        self.db.execute("INSERT INTO events (ts, repo, issue, message) VALUES (?, ?, ?, ?)",
                        (now, repo, issue, message))
        self.db.commit()

    def events(self, limit):
        rows = self.db.execute(
            "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return rows[::-1]

    def get_meta(self, key, default=""):
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def meta_with_prefix(self, prefix):
        rows = self.db.execute("SELECT key, value FROM meta WHERE key LIKE ? ESCAPE '\\'",
                               (prefix.replace("_", "\\_") + "%",)).fetchall()
        return {r["key"]: r["value"] for r in rows}

    def lift_pauses(self, provider=None):
        """End provider pauses (all, or one provider's). Returns the providers lifted."""
        keys = [k for k, v in self.meta_with_prefix("paused_until:").items()
                if float(v) > 0 and (provider is None or k == f"paused_until:{provider}")]
        for key in keys:
            self.set_meta(key, 0)
        if provider is None:
            self.set_meta("paused_until", 0)   # the single pause of older versions
        return [k.split(":", 1)[1] for k in keys]

    def set_meta(self, key, value):
        self.db.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))
        self.db.commit()
