"""File-backed storage for normalization jobs and approved participation changes."""
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


SCHEMA = """
BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS profiles (
    person_id TEXT PRIMARY KEY NOT NULL,
    context TEXT NOT NULL,
    source_key TEXT,
    source_version TEXT,
    source_sequencer TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS profiles_source_idx ON profiles(source_key);

CREATE TABLE IF NOT EXISTS source_rows (
    row_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    person_id TEXT NOT NULL REFERENCES profiles(person_id),
    raw TEXT NOT NULL,
    context TEXT NOT NULL,
    source_key TEXT,
    source_version TEXT,
    active INTEGER NOT NULL CHECK (active IN (0, 1)),
    removed INTEGER NOT NULL DEFAULT 0 CHECK (removed IN (0, 1)),
    PRIMARY KEY (row_id, revision),
    CHECK (removed = 0 OR active = 0)
);
CREATE INDEX IF NOT EXISTS source_rows_person_idx ON source_rows(person_id, row_id, revision);
CREATE UNIQUE INDEX IF NOT EXISTS source_rows_active_idx ON source_rows(row_id) WHERE active = 1;

CREATE TABLE IF NOT EXISTS row_jobs (
    job_id INTEGER PRIMARY KEY,
    row_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'failed', 'superseded')),
    error TEXT,
    lease_token TEXT,
    lease_until REAL,
    UNIQUE (row_id, revision),
    FOREIGN KEY (row_id, revision) REFERENCES source_rows(row_id, revision)
);
CREATE INDEX IF NOT EXISTS row_jobs_queue_idx ON row_jobs(status, job_id);

CREATE TABLE IF NOT EXISTS row_results (
    row_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    person_id TEXT NOT NULL REFERENCES profiles(person_id),
    result TEXT NOT NULL,
    PRIMARY KEY (row_id, revision),
    FOREIGN KEY (row_id, revision) REFERENCES source_rows(row_id, revision)
);
CREATE INDEX IF NOT EXISTS row_results_person_idx ON row_results(person_id, row_id, revision);

CREATE TABLE IF NOT EXISTS review_tasks (
    task_id INTEGER PRIMARY KEY,
    row_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    branch TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'resolved', 'changes_requested', 'superseded')),
    decision_revision INTEGER NOT NULL DEFAULT 1 CHECK (decision_revision > 0),
    UNIQUE (row_id, revision, branch),
    FOREIGN KEY (row_id, revision) REFERENCES source_rows(row_id, revision)
);
CREATE INDEX IF NOT EXISTS review_tasks_status_idx ON review_tasks(status, task_id);

CREATE TABLE IF NOT EXISTS decision_log (
    decision_id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES review_tasks(task_id),
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS participations (
    participation_id TEXT PRIMARY KEY NOT NULL,
    person_id TEXT NOT NULL REFERENCES profiles(person_id),
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS participations_person_idx ON participations(person_id, participation_id);

CREATE TABLE IF NOT EXISTS outbox (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER REFERENCES outbox(event_id),
    person_id TEXT NOT NULL REFERENCES profiles(person_id),
    participation_id TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('UPSERT', 'DELETE')),
    payload TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (event_type = 'DELETE' OR payload IS NOT NULL)
);

"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def decode(value):
    return json.loads(value) if value is not None else None


class Database:
    def __init__(self, path):
        self.path = Path(path)

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            with connection:
                connection.executescript(SCHEMA)
                columns = {row["name"] for row in connection.execute("PRAGMA table_info(outbox)")}
                if "batch_id" not in columns:
                    connection.execute("ALTER TABLE outbox ADD COLUMN batch_id INTEGER REFERENCES outbox(event_id)")
                    # Legacy events have no stored grouping, so each becomes a one-event batch.
                    connection.execute("UPDATE outbox SET batch_id = event_id")
                connection.execute("CREATE INDEX IF NOT EXISTS outbox_batch_idx ON outbox(batch_id, event_id)")

    @contextmanager
    def transaction(self, *, write=True):
        with closing(self._connect()) as connection:
            if not write:
                connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
