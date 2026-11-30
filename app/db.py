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
    source_sequencer TEXT,
    profile_revision INTEGER NOT NULL DEFAULT 0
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
    created_at TEXT,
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
    created_at TEXT,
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

-- 운영 중 사전에 더한 표기 (채택 파이프라인). 시작 사전 n_data/dictionary(0.4.0)는 파일이고, 여기에는 그 뒤에 더하거나 막은 것만 둔다
CREATE TABLE IF NOT EXISTS dictionary_rules (
    rule_id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('client', 'tech', 'role')),
    alias_key TEXT NOT NULL,
    item_id TEXT,
    origin TEXT NOT NULL CHECK (origin IN ('jev', 'user2')),
    status TEXT NOT NULL CHECK (status IN ('active', 'blocked')),
    row_id TEXT,
    task_id INTEGER REFERENCES review_tasks(task_id),
    actor TEXT,
    reason TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (kind, alias_key),
    CHECK (status = 'blocked' OR item_id IS NOT NULL)
);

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
                for table in ("row_results", "review_tasks"):   # 예전 DB: 생성 시각 칸이 없었음 (#38 대기 일수, 처리 내역)
                    columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
                    if "created_at" not in columns:
                        connection.execute(f"ALTER TABLE {table} ADD COLUMN created_at TEXT")

                profile_columns = {row["name"] for row in connection.execute("PRAGMA table_info(profiles)")}
                if "profile_revision" not in profile_columns:   # 예전 DB: 프로필 버전 칸이 없었음
                    connection.execute("ALTER TABLE profiles ADD COLUMN profile_revision INTEGER NOT NULL DEFAULT 0")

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


# ---------------------------------------------------------------- 운영 중 사전 등록
# 규칙은 jev_loop/growth.py의 Dictionaries와 같다.
# - Jev가 조각(개수 "하나")이나 고객사 표기를 0.95 이상으로 고르면 등록한다 (워커)
# - User2가 카드에서 "승인 + 사전 추가"를 누른 표기를 등록한다 (같은 답 두 번이 아니라 User2가 직접 고른 것만)
# - 표기 하나는 코드 하나. Jev 등록이 다른 코드와 부딪히면 그 표기를 막고, User2 등록이 부딪히면 409로 알려 준다
# - 시작 사전에 있는 표기, 팀이 정할 수 없는 표기(팀장, Architect, 사업관리 등)는 건드리지 않는다
# - 프로젝트명은 자유기술이라 사전을 두지 않는다
DICTIONARY_BRANCH = {"client": "client_project", "tech": "tech", "role": "role"}


class AliasConflict(ValueError):
    pass


def base_dictionary(resources, kind):
    return resources[DICTIONARY_BRANCH[kind]]["dictionary"] or {}


def with_rules(connection, resources):
    """시작 사전에 운영 중 등록을 얹고 막은 표기를 뺀 resources 사본. 워커가 행마다 부른다."""
    rules = connection.execute("SELECT kind, alias_key, item_id, status FROM dictionary_rules").fetchall()
    if not rules:
        return resources
    effective = dict(resources)
    for kind, branch in DICTIONARY_BRANCH.items():
        merged = dict(base_dictionary(resources, kind))
        for rule in rules:
            if rule["kind"] == kind and rule["status"] == "active":
                merged[rule["alias_key"]] = rule["item_id"]
            elif rule["kind"] == kind:
                merged.pop(rule["alias_key"], None)
        effective[branch] = dict(resources[branch], dictionary=merged)
    return effective


def register_alias(connection, resources, kind, text, item_id, origin, *, row_id=None, task_id=None, actor=None):
    """표기 하나를 사전에 더한다. 'added', 'exists', 'skipped', 'blocked' 중 하나를 돌려준다.

    User2(origin='user2')가 넣으려는 표기가 막혀 있거나 다른 코드로 있으면 AliasConflict를 낸다.
    """
    from jev_loop.data import lookup_key
    from jev_loop.growth import NEVER_REGISTER

    key = lookup_key(text or "")
    if not key or not item_id:
        return "skipped"
    user2 = origin == "user2"
    if (kind, key) in NEVER_REGISTER:
        if user2:
            raise AliasConflict(f"'{text}'는 행마다 뜻이 달라 사전에 넣지 않는 표기입니다. 승인만 하세요.")
        return "skipped"
    if key in resources[DICTIONARY_BRANCH[kind]].get("excluded", ()):   # 시작 사전의 문맥 표기, 두 코드 표기
        if user2:
            raise AliasConflict(f"'{text}'는 시작 사전에서 문맥이 있어야 정하는 표기라 사전에 넣지 않습니다. 승인만 하세요.")
        return "skipped"
    base = base_dictionary(resources, kind)
    if key in base:
        if base[key] == item_id:
            return "exists"
        if user2:
            raise AliasConflict(f"'{text}'는 시작 사전에 {base[key]}로 있습니다.")
        return "skipped"
    rule = connection.execute(
        "SELECT rule_id, item_id, status FROM dictionary_rules WHERE kind = ? AND alias_key = ?", (kind, key)
    ).fetchone()
    if rule is None:
        connection.execute(
            """INSERT INTO dictionary_rules (kind, alias_key, item_id, origin, status, row_id, task_id, actor)
               VALUES (?, ?, ?, ?, 'active', ?, ?, ?)""",
            (kind, key, item_id, origin, row_id, task_id, actor),
        )
        return "added"
    if rule["status"] == "blocked":
        if user2:
            raise AliasConflict(f"'{text}'는 코드가 갈려 막아 둔 표기입니다. 승인만 하세요.")
        return "blocked"
    if rule["item_id"] == item_id:
        return "exists"
    if user2:
        raise AliasConflict(f"'{text}'는 이미 사전에 {rule['item_id']}로 등록돼 있습니다.")
    connection.execute(
        "UPDATE dictionary_rules SET status = 'blocked', item_id = NULL, reason = ? WHERE rule_id = ?",
        (f"{origin}이 {item_id}로 또 등록하려 해 막음 (row {row_id})", rule["rule_id"]),
    )
    return "blocked"
