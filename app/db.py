"""PostgreSQL(RDS) storage for normalization jobs, dictionary rules, and approved participations."""
import datetime
import json
import os
from contextlib import contextmanager
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


SCHEMA = """
CREATE SCHEMA IF NOT EXISTS jev_api;

CREATE TABLE IF NOT EXISTS jev_api.profiles (
    person_id TEXT PRIMARY KEY NOT NULL,
    context TEXT NOT NULL,
    source_key TEXT,
    source_version TEXT,
    source_sequencer TEXT,
    profile_revision INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS profiles_source_idx
    ON jev_api.profiles(source_key) WHERE source_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS jev_api.source_rows (
    row_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    person_id TEXT NOT NULL REFERENCES jev_api.profiles(person_id),
    raw TEXT NOT NULL,
    context TEXT NOT NULL,
    source_key TEXT,
    source_version TEXT,
    active BOOLEAN NOT NULL,
    removed BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (row_id, revision),
    CHECK (NOT removed OR NOT active)
);
CREATE INDEX IF NOT EXISTS source_rows_person_idx ON jev_api.source_rows(person_id, row_id, revision);
CREATE UNIQUE INDEX IF NOT EXISTS source_rows_active_idx ON jev_api.source_rows(row_id) WHERE active;

CREATE TABLE IF NOT EXISTS jev_api.row_jobs (
    job_id BIGSERIAL PRIMARY KEY,
    row_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'failed', 'superseded')),
    error TEXT,
    lease_token TEXT,
    lease_until DOUBLE PRECISION,
    UNIQUE (row_id, revision),
    FOREIGN KEY (row_id, revision) REFERENCES jev_api.source_rows(row_id, revision)
);
CREATE INDEX IF NOT EXISTS row_jobs_queue_idx ON jev_api.row_jobs(status, job_id);

CREATE TABLE IF NOT EXISTS jev_api.row_results (
    row_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    person_id TEXT NOT NULL REFERENCES jev_api.profiles(person_id),
    result TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (row_id, revision),
    FOREIGN KEY (row_id, revision) REFERENCES jev_api.source_rows(row_id, revision)
);
CREATE INDEX IF NOT EXISTS row_results_person_idx ON jev_api.row_results(person_id, row_id, revision);

CREATE TABLE IF NOT EXISTS jev_api.review_tasks (
    task_id BIGSERIAL PRIMARY KEY,
    row_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    branch TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'resolved', 'changes_requested', 'superseded')),
    decision_revision INTEGER NOT NULL DEFAULT 1 CHECK (decision_revision > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (row_id, revision, branch),
    FOREIGN KEY (row_id, revision) REFERENCES jev_api.source_rows(row_id, revision)
);
CREATE INDEX IF NOT EXISTS review_tasks_status_idx ON jev_api.review_tasks(status, task_id);

CREATE TABLE IF NOT EXISTS jev_api.decision_log (
    decision_id BIGSERIAL PRIMARY KEY,
    task_id BIGINT NOT NULL REFERENCES jev_api.review_tasks(task_id),
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS jev_api.participations (
    participation_id TEXT PRIMARY KEY NOT NULL,
    person_id TEXT NOT NULL REFERENCES jev_api.profiles(person_id),
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS participations_person_idx ON jev_api.participations(person_id, participation_id);
"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def decode(value):
    return json.loads(value) if value is not None else None


def dsn_from_env():
    """환경변수에서 PostgreSQL 접속 문자열을 만든다.

    우선순위: JEVE_DATABASE_URL > DATABASE_URL > SPRING_DATASOURCE_URL(jdbc: 제거) > PGHOST/PGDATABASE.
    rds-credentials Secret(SPRING_DATASOURCE_URL, PGUSER, PGPASSWORD)을 그대로 받을 수 있다.
    """
    raw_url = (
        os.getenv("JEVE_DATABASE_URL", "").strip()
        or os.getenv("DATABASE_URL", "").strip()
        or os.getenv("SPRING_DATASOURCE_URL", "").strip()
    )
    user = os.getenv("PGUSER", "").strip() or os.getenv("SPRING_DATASOURCE_USERNAME", "").strip()
    password = os.getenv("PGPASSWORD", "").strip() or os.getenv("SPRING_DATASOURCE_PASSWORD", "").strip()
    sslmode = os.getenv("PGSSLMODE", "").strip()

    if raw_url:
        url = raw_url.removeprefix("jdbc:")
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        if sslmode and "sslmode" not in query:
            query["sslmode"] = sslmode
        netloc = parts.netloc
        if user and "@" not in netloc:
            q_user = quote(user, safe="")
            cred = f"{q_user}:{quote(password, safe='')}" if password else q_user
            netloc = f"{cred}@{netloc}"
        return urlunsplit((parts.scheme, netloc, parts.path, urlencode(query), parts.fragment))

    host = os.getenv("PGHOST", "").strip()
    if not host and os.getenv("JEVE_API_MODE", "").strip().lower() == "live":
        raise RuntimeError(
            "live 모드에서는 DB 접속 환경변수(JEVE_DATABASE_URL, DATABASE_URL, SPRING_DATASOURCE_URL 또는 PGHOST)가 필요합니다."
        )
    host = host or "127.0.0.1"
    port = os.getenv("PGPORT", "5432").strip()
    dbname = os.getenv("PGDATABASE", "jeve").strip()
    q_user = quote(user or "jeve", safe="")
    q_pass = quote(password or "jeve", safe="")
    query = {"sslmode": sslmode} if sslmode else {}
    return urlunsplit(("postgresql", f"{q_user}:{q_pass}@{host}:{port}", f"/{dbname}", urlencode(query), ""))


def configured_as_of():
    """JEVE_AS_OF를 검증해 YYYYMMDD 문자열로 돌려준다 (#66, jeve-server#139). 비면 None."""
    value = os.getenv("JEVE_AS_OF", "").strip()
    if not value:
        return None
    try:
        if len(value) != 8 or not value.isascii() or not value.isdigit():
            raise ValueError
        datetime.datetime.strptime(value, "%Y%m%d")
    except ValueError:
        raise ValueError("JEVE_AS_OF는 YYYYMMDD 날짜여야 합니다: {!r}".format(value)) from None
    return value


def session_options():
    """호환용: JEVE_AS_OF 설정값을 libpq options 사전으로 돌려준다."""
    value = configured_as_of()
    return {"options": "-c jeve.as_of=" + value} if value else {}


class Database:
    def __init__(self, dsn, *, min_size=1, max_size=4):
        self.dsn = dsn
        self.path = dsn.split("@")[-1] if "@" in dsn else dsn
        as_of = configured_as_of()

        def configure(connection):
            connection.execute("SELECT set_config('jeve.as_of', %s, false)", (as_of,))
            connection.commit()

        self._pool = ConnectionPool(
            dsn,
            min_size=min_size,
            max_size=max_size,
            open=False,
            kwargs={"row_factory": dict_row},
            configure=configure if as_of else None,
        )
        self._opened = False

    def _ensure_open(self):
        if not self._opened:
            self._pool.open(wait=True)
            self._opened = True

    def initialize(self):
        self._ensure_open()
        with self.transaction() as connection:
            connection.execute(SCHEMA)

    def close(self):
        if self._opened:
            self._pool.close()
            self._opened = False

    @contextmanager
    def transaction(self, *, write=True, snapshot=False):
        """snapshot=True면 REPEATABLE READ라 이 트랜잭션의 모든 조회가 같은 시점의 데이터를 본다.
        여러 번 읽어 서로 맞춰 세는 집계(관리자 홈 요약)용. 기본(READ COMMITTED)은 조회마다 새로 본다."""
        self._ensure_open()
        with self._pool.connection() as connection:
            with connection.transaction():
                if not write:
                    connection.execute("SET TRANSACTION READ ONLY")
                if snapshot:
                    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                yield connection


# ---------------------------------------------------------------- RDS 별칭 사전 (dictionary.*)
DICTIONARY_BRANCH = {"client": "client_project", "tech": "tech", "role": "role"}
TARGET_COLUMN = {"client": "client_id", "tech": "tech_id", "role": "role_id"}
MASTER_NAMES = {
    "client": "SELECT client_id AS item_id, unnest(ARRAY[name, display_name, abbr]) AS name FROM master.client",
    "tech": "SELECT tech_id AS item_id, name FROM master.tech",
    "role": "SELECT role_id AS item_id, unnest(ARRAY[name, full_name, ko_name]) AS name FROM master.role",
}

LATEST_RULES_SQL = """
SELECT v.rule_id, v.revision, v.entity_type AS kind, v.alias_key, v.alias_text,
       CASE v.entity_type
           WHEN 'client' THEN v.client_id
           WHEN 'tech' THEN v.tech_id
           WHEN 'role' THEN v.role_id
       END AS item_id,
       v.origin, v.status, v.block_reason, v.conditions, v.created_at
  FROM dictionary.rule_version v
 WHERE v.entity_type IN ('client', 'tech', 'role')
   AND NOT EXISTS (
       SELECT 1 FROM dictionary.rule_version newer
        WHERE newer.rule_id = v.rule_id AND newer.revision > v.revision
   )
"""


class AliasConflict(ValueError):
    pass


def base_dictionary(resources, kind):
    return resources[DICTIONARY_BRANCH[kind]]["dictionary"] or {}


def with_rules(connection, resources):
    """RDS dictionary.rule_version 최신 상태를 반영한 resources 사본. 워커가 행마다 부른다."""
    rules = connection.execute(LATEST_RULES_SQL).fetchall()
    if not rules:
        return resources
    effective = dict(resources)
    for kind, branch in DICTIONARY_BRANCH.items():
        merged = dict(base_dictionary(resources, kind))
        for rule in rules:
            if rule["kind"] != kind:
                continue
            if rule["status"] == "active" and rule["item_id"]:
                merged[rule["alias_key"]] = rule["item_id"]
            else:
                merged.pop(rule["alias_key"], None)
        effective[branch] = dict(resources[branch], dictionary=merged)
    return effective


def _bump_catalog(connection):
    connection.execute(
        """INSERT INTO dictionary.catalog (catalog_id, revision)
           VALUES (1, 1)
           ON CONFLICT (catalog_id) DO UPDATE
           SET revision = dictionary.catalog.revision + 1, updated_at = now()"""
    )


def register_alias(connection, resources, kind, text, item_id, origin, *, row_id=None, task_id=None, actor=None):
    """표기 하나를 RDS dictionary.rule_version에 등록한다. 'added', 'exists', 'skipped', 'blocked' 반환.

    V6 alias_text에 원래 표기를 함께 저장하고 dictionary.catalog.revision을 +1 한다.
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
    if key in resources[DICTIONARY_BRANCH[kind]].get("excluded", ()):
        if user2:
            raise AliasConflict(f"'{text}'는 시작 사전에서 문맥이 있어야 정하는 표기라 사전에 넣지 않습니다. 승인만 하세요.")
        return "skipped"

    # jeve-server와 동일한 잠금 순서(dict:catalog -> dict:{kind}:{key})로 교착 및 중복 rule 생성 방지
    connection.execute("SELECT pg_advisory_xact_lock(hashtext('dict:catalog'))")
    connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"dict:{kind}:{key}",))

    column = TARGET_COLUMN[kind]
    meta_fields = {k: v for k, v in (("row_id", row_id), ("task_id", task_id), ("actor", actor)) if v is not None}
    meta = encode({"meta": meta_fields} if meta_fields else {})
    existing = connection.execute(
        LATEST_RULES_SQL + " AND v.entity_type = %s AND v.alias_key = %s ORDER BY v.created_at DESC LIMIT 1",
        (kind, key),
    ).fetchone()

    would_block = (
        existing is not None and existing["status"] == "active" and existing["item_id"] != item_id
        and not user2 and existing["origin"] != "baseline"
    )
    needs_activation = existing is None or existing["status"] == "inactive"
    if needs_activation or would_block:
        names = connection.execute(MASTER_NAMES[kind]).fetchall()
        matching_ids = {row["item_id"] for row in names if lookup_key(row["name"] or "") == key}
        if needs_activation and matching_ids - {item_id}:
            if user2:
                raise AliasConflict(f"'{text}'는 다른 마스터 코드의 이름입니다. 승인만 하세요.")
            return "skipped"
        # 이미 활성인 별칭은 그 대상만 표기를 공식 이름으로 쓰는 경우에 보존한다.
        if would_block and matching_ids == {existing["item_id"]}:
            return "skipped"

    if existing is None:
        rule_id = connection.execute(
            "INSERT INTO dictionary.rule DEFAULT VALUES RETURNING rule_id"
        ).fetchone()["rule_id"]
        connection.execute(
            f"""INSERT INTO dictionary.rule_version
                  (rule_id, revision, entity_type, alias_key, alias_text, {column}, origin, status, conditions)
                VALUES (%s, 1, %s, %s, %s, %s, %s, 'active', %s::jsonb)""",
            (rule_id, kind, key, text, item_id, origin, meta),
        )
        _bump_catalog(connection)
        return "added"

    if existing["status"] == "blocked":
        if user2:
            raise AliasConflict(f"'{text}'는 코드가 갈려 막아 둔 표기입니다. 승인만 하세요.")
        return "blocked"

    if existing["status"] == "inactive":
        connection.execute(
            f"""INSERT INTO dictionary.rule_version
                  (rule_id, revision, entity_type, alias_key, alias_text, {column}, origin, status, conditions)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'active', %s::jsonb)""",
            (existing["rule_id"], existing["revision"] + 1, kind, key, text, item_id, origin, meta),
        )
        _bump_catalog(connection)
        return "added"

    if existing["item_id"] == item_id:
        return "exists"

    if user2:
        if existing["origin"] == "baseline":
            raise AliasConflict(f"'{text}'는 시작 사전에 {existing['item_id']}로 있습니다.")
        raise AliasConflict(f"'{text}'는 이미 사전에 {existing['item_id']}로 등록돼 있습니다.")

    if existing["origin"] == "baseline":
        return "skipped"

    connection.execute(
        """INSERT INTO dictionary.rule_version
             (rule_id, revision, entity_type, alias_key, alias_text, origin, status, block_reason, conditions)
           VALUES (%s, %s, %s, %s, %s, %s, 'blocked', 'CONFLICT', %s::jsonb)""",
        (existing["rule_id"], existing["revision"] + 1, kind, key, text, origin, meta),
    )
    _bump_catalog(connection)
    return "blocked"
