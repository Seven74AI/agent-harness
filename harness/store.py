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
    ("followup_sessions", "TEXT NOT NULL DEFAULT ''"),
    ("followup_at", "REAL"),
    ("head_sha", "TEXT NOT NULL DEFAULT ''"),
    ("head_at", "REAL"),
    ("exited_at", "REAL"),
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
    checks_none_sha TEXT NOT NULL DEFAULT '',  -- the head commit that timestamp belongs to
    followup_sessions TEXT NOT NULL DEFAULT '', -- sessions started as follow-ups, space-separated
    followup_at REAL,                       -- when the last follow-up was sent
    head_sha TEXT NOT NULL DEFAULT '',      -- the PR's head commit as last seen
    head_at REAL,                           -- when that head was first seen
    exited_at REAL                          -- building: when the agent was first seen exited
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    repo TEXT NOT NULL DEFAULT '',
    issue INTEGER,
    message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS costs (
    id INTEGER PRIMARY KEY,
    run_id INTEGER,
    repo TEXT NOT NULL DEFAULT '',
    issue INTEGER,
    provider TEXT NOT NULL,
    role TEXT NOT NULL,              -- build | review | follow_up | retrospective
    external_id TEXT NOT NULL,       -- provider session or agent id
    part_id TEXT NOT NULL DEFAULT '', -- one Cursor run; empty for a whole session
    url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending', -- pending | known | unreported | agent
    basis TEXT NOT NULL DEFAULT '',         -- cursor | estimate | ''
    charged_usd REAL,                -- billed dollars; 0 is a real zero, not "unknown"
    list_usd REAL,                   -- model price, or a local Claude estimate
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    reasoning_tokens INTEGER,
    model TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '', -- JSON list of per-model figures
    note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS costs_identity ON costs(provider, external_id, part_id);
"""


COST_FIELDS = {
    "run_id", "repo", "issue", "role", "url", "status", "basis", "charged_usd", "list_usd",
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
    "model", "detail", "note",
}


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(runs)")}
        for name, decl in ADDED_COLUMNS:  # database created by an older version
            if name not in cols:
                self.db.execute(f"ALTER TABLE runs ADD COLUMN {name} {decl}")
        self.backfill_followup_sessions()
        self.db.commit()

    def backfill_followup_sessions(self):
        """Give each run in flight the follow-up sessions the `costs` table names for it.

        `followup_sessions` is what keeps a second writer off a branch: a follow-up
        waits until every session listed there has exited. The column is newer than
        the follow-ups themselves, so a run that sent one under an older version has
        it empty, and the next follow-up would start beside a session still writing.
        Every follow-up has also been recorded as a cost line (`role = 'follow_up'`,
        with its `run_id`), so the list is rebuilt from those, oldest first.

        Done each time the database is opened and only adds what is missing, so it
        also repairs a run whose cost line was written but whose list was not. A
        Cursor follow-up is a run of the build agent itself: it has no id of its own
        to add.
        """
        rows = self.db.execute(
            "SELECT r.id, r.external_id, r.followup_sessions, c.external_id AS session "
            "FROM runs r JOIN costs c ON c.run_id = r.id AND c.provider = r.provider "
            "WHERE r.state IN (?, ?) AND c.role = 'follow_up' AND c.external_id != '' "
            "ORDER BY c.id", ACTIVE).fetchall()
        found = {}
        for row in rows:
            run = found.setdefault(row["id"], {"had": row["followup_sessions"].split(), "new": []})
            known = (row["external_id"], *run["had"], *run["new"])
            if row["session"] not in known and len(row["session"].split()) == 1:
                run["new"].append(row["session"])
        for run_id, run in found.items():
            if run["new"]:
                self.db.execute("UPDATE runs SET followup_sessions = ? WHERE id = ?",
                                (" ".join([*run["had"], *run["new"]]), run_id))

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

    def linked_events(self, repo):
        """Events that mention a session URL, oldest first."""
        return self.db.execute(
            "SELECT issue, message FROM events WHERE repo = ? AND instr(message, 'https://') > 0 "
            "ORDER BY id", (repo,)).fetchall()

    def ensure_cost(self, now, *, provider, external_id, part_id="", **fields):
        """Insert a cost line once. A line already recorded is left as it is."""
        row = self.db.execute(
            "SELECT id FROM costs WHERE provider = ? AND external_id = ? AND part_id = ?",
            (provider, external_id, part_id)).fetchone()
        if row:
            return row["id"]
        return self.upsert_cost(now, provider=provider, external_id=external_id,
                                part_id=part_id, **fields)

    def upsert_cost(self, now, *, provider, external_id, part_id="", **fields):
        """Insert or update one cost line. Only the fields passed are written."""
        unknown = set(fields) - COST_FIELDS
        if unknown:
            raise ValueError(f"unknown cost fields {sorted(unknown)}")
        row = self.db.execute(
            "SELECT id FROM costs WHERE provider = ? AND external_id = ? AND part_id = ?",
            (provider, external_id, part_id)).fetchone()
        fields["updated_at"] = now
        if row:
            sets = ", ".join(f"{name} = ?" for name in fields)
            self.db.execute(f"UPDATE costs SET {sets} WHERE id = ?", [*fields.values(), row["id"]])
            self.db.commit()
            return row["id"]
        if "role" not in fields:
            raise ValueError("role is required")
        fields.update(provider=provider, external_id=external_id, part_id=part_id, created_at=now)
        for name, default in (("repo", ""), ("url", ""), ("status", "pending"), ("basis", ""),
                              ("model", ""), ("detail", ""), ("note", "")):
            fields.setdefault(name, default)
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        cur = self.db.execute(f"INSERT INTO costs ({cols}) VALUES ({marks})", list(fields.values()))
        self.db.commit()
        return cur.lastrowid

    def costs(self):
        """Every cost line, with the harness run's state when it still has one."""
        return self.db.execute(
            "SELECT c.*, r.state AS run_state, r.updated_at AS run_updated "
            "FROM costs c LEFT JOIN runs r ON r.id = c.run_id ORDER BY c.id").fetchall()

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
