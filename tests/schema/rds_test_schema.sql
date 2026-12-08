-- CI 및 로컬 PostgreSQL 통합 테스트용 공용 RDS 스키마 (jeve-server Flyway V1~V9 동기화)
-- 원본: JevExplore/jeve-server@b9e13df, src/main/resources/db/migration/V1~V8 (V9는 jeve-server#153)

DO $$
BEGIN
    IF current_database() <> 'jeve_test' OR EXISTS (
        SELECT 1
        FROM pg_catalog.pg_namespace
        WHERE nspname IN (
            'auth', 'search', 'master', 'dictionary', 'source', 'identity',
            'work', 'final', 'ops', 'jev_api', 'jeve_test'
        )
    ) THEN
        RAISE EXCEPTION '비어 있는 테스트 전용 DB(jeve_test)가 필요합니다. (현재 DB: %)', current_database();
    END IF;
END;
$$;

CREATE SCHEMA IF NOT EXISTS identity;



-- ==================== V1__create_identity_app_user.sql ====================

-- 관리자가 발급하는 로그인 계정 (회원가입 없음)
CREATE TABLE identity.app_user (
    user_id       uuid          PRIMARY KEY DEFAULT gen_random_uuid(),
    login_id      varchar(100)  NOT NULL UNIQUE,
    password_hash varchar(100)  NOT NULL,   -- BCrypt
    display_name  varchar(100)  NOT NULL,
    user_role     varchar(20)   NOT NULL CHECK (user_role IN ('USER', 'ADMIN')),
    is_active     boolean       NOT NULL DEFAULT true,
    created_at    timestamptz   NOT NULL DEFAULT now(),
    updated_at    timestamptz   NOT NULL DEFAULT now()
);


-- ==================== V2__sync_latest_erd.sql ====================

-- 최신 JevE ERD 동기화 (정규화 DB 27개 + 로그인/채팅 DB 2개 = 29개 테이블 + 뷰 2개)
-- 대상 환경:
--   1) 신규 로컬/테스트 DB (V1 이후 실행) -> 29개 테이블 + 2개 뷰 전체 생성
--   2) 기존 RDS p2_3 (01/02/03 적재 후 Flyway V1 베이스라인) -> 기존 데이터 무손실 in-place 업그레이드 (talent_v2 미접촉)

CREATE SCHEMA IF NOT EXISTS auth;
CREATE SCHEMA IF NOT EXISTS search;
CREATE SCHEMA IF NOT EXISTS master;
CREATE SCHEMA IF NOT EXISTS dictionary;
CREATE SCHEMA IF NOT EXISTS source;
CREATE SCHEMA IF NOT EXISTS identity;
CREATE SCHEMA IF NOT EXISTS work;
CREATE SCHEMA IF NOT EXISTS final;
CREATE SCHEMA IF NOT EXISTS ops;

-- 1. 로그인 DB 논리 분리 (auth.app_user, search.query_history)
CREATE TABLE IF NOT EXISTS auth.app_user (
    user_id       uuid         PRIMARY KEY DEFAULT gen_random_uuid(),
    login_id      varchar(100) NOT NULL UNIQUE,
    password_hash varchar(100) NOT NULL,
    display_name  varchar(100) NOT NULL,
    user_role     varchar(20)  NOT NULL CHECK (user_role IN ('USER', 'ADMIN')),
    is_active     boolean      NOT NULL DEFAULT true,
    created_at    timestamptz  NOT NULL DEFAULT now(),
    updated_at    timestamptz  NOT NULL DEFAULT now()
);

DO $$
DECLARE
    rec record;
BEGIN
    IF to_regclass('identity.app_user') IS NOT NULL THEN
        INSERT INTO auth.app_user (
            user_id, login_id, password_hash, display_name,
            user_role, is_active, created_at, updated_at
        )
        SELECT user_id, login_id, password_hash, display_name,
               user_role, is_active, created_at, updated_at
        FROM identity.app_user
        ON CONFLICT (login_id) DO NOTHING;

        IF EXISTS (
            SELECT 1 FROM identity.app_user o
            WHERE NOT EXISTS (
                SELECT 1 FROM auth.app_user n WHERE n.user_id = o.user_id
            )
        ) THEN
            RAISE EXCEPTION 'identity.app_user migration conflict: user_id mismatch in auth.app_user';
        END IF;

        FOR rec IN
            SELECT n.nspname AS schema_name,
                   c.relname AS table_name,
                   con.conname AS constraint_name
            FROM pg_constraint con
            JOIN pg_class c ON c.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE con.contype = 'f'
              AND con.confrelid = 'identity.app_user'::regclass
        LOOP
            EXECUTE format(
                'ALTER TABLE %I.%I DROP CONSTRAINT IF EXISTS %I',
                rec.schema_name, rec.table_name, rec.constraint_name
            );
        END LOOP;

        DROP TABLE identity.app_user;
    END IF;
END $$;

-- 롤링 배포 중 예전 파드(identity.app_user 기준)가 계속 로그인·토큰 검증을 할 수 있게 남겨두는 호환 뷰.
-- 단순 뷰라 SELECT/INSERT/UPDATE가 auth.app_user로 그대로 간다. 롤아웃 끝나면 V3에서 지운다
CREATE OR REPLACE VIEW identity.app_user AS
SELECT user_id, login_id, password_hash, display_name,
       user_role, is_active, created_at, updated_at
FROM auth.app_user;

CREATE TABLE IF NOT EXISTS search.query_history (
    history_id    uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id       uuid        NOT NULL REFERENCES auth.app_user(user_id),
    question_text text        NOT NULL,
    cypher        text        NOT NULL,
    cypher_params jsonb       NOT NULL DEFAULT '{}'::jsonb,
    followups     jsonb       NOT NULL DEFAULT '[]'::jsonb,
    last_step     int         NOT NULL DEFAULT 1 CHECK (last_step >= 1),
    is_hidden     boolean     NOT NULL DEFAULT false,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_query_history_user_recent
    ON search.query_history (user_id, updated_at);

-- 2. 06 마스터
CREATE TABLE IF NOT EXISTS master.domain (
    domain_id varchar(10)  PRIMARY KEY,
    name      varchar(100) NOT NULL
);

CREATE TABLE IF NOT EXISTS master.client (
    client_id    varchar(10)  PRIMARY KEY,
    name         varchar(200) NOT NULL,
    display_name varchar(200) NOT NULL,
    abbr         varchar(30),
    dart_code    varchar(30),
    domain_id    varchar(10)  NOT NULL REFERENCES master.domain(domain_id),
    code_note    text
);

DO $$
BEGIN
    ALTER TABLE master.client ADD COLUMN IF NOT EXISTS abbr      varchar(30);
    ALTER TABLE master.client ADD COLUMN IF NOT EXISTS domain_id varchar(10);
    ALTER TABLE master.client ADD COLUMN IF NOT EXISTS code_note text;

    IF to_regclass('talent_v2.client') IS NOT NULL THEN
        UPDATE master.client c
           SET abbr         = COALESCE(c.abbr, t.abbr),
               domain_id    = COALESCE(c.domain_id, t.domain_id),
               display_name = COALESCE(c.display_name, t.display_name, c.name)
          FROM talent_v2.client t
         WHERE t.client_id = c.client_id;
    END IF;

    UPDATE master.client SET display_name = name WHERE display_name IS NULL;
    ALTER TABLE master.client ALTER COLUMN display_name SET NOT NULL;

    IF NOT EXISTS (SELECT 1 FROM master.client WHERE domain_id IS NULL) THEN
        ALTER TABLE master.client ALTER COLUMN domain_id SET NOT NULL;
    ELSE
        RAISE EXCEPTION 'master.client.domain_id contains NULL values; cannot enforce NOT NULL';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'master.client'::regclass
          AND contype = 'f'
          AND confrelid = 'master.domain'::regclass
    ) THEN
        ALTER TABLE master.client
            ADD CONSTRAINT fk_master_client_domain
            FOREIGN KEY (domain_id) REFERENCES master.domain(domain_id);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS master.program (
    program_id varchar(10)  PRIMARY KEY,
    name       varchar(300) NOT NULL,
    client_id  varchar(10)  NOT NULL REFERENCES master.client(client_id),
    type       varchar(20)  NOT NULL
               CHECK (type IN ('단계형', '일반', '연도별 운영', '연도별 용역', '대형'))
);

DO $$
DECLARE
    rec record;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM master.program WHERE client_id IS NULL) THEN
        ALTER TABLE master.program ALTER COLUMN client_id SET NOT NULL;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM master.program WHERE type IS NULL) THEN
        ALTER TABLE master.program ALTER COLUMN type SET NOT NULL;
    END IF;

    FOR rec IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'master.program'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) ILIKE '%type%'
    LOOP
        EXECUTE format('ALTER TABLE master.program DROP CONSTRAINT IF EXISTS %I', rec.conname);
    END LOOP;

    ALTER TABLE master.program
        ADD CONSTRAINT chk_master_program_type
        CHECK (type IN ('단계형', '일반', '연도별 운영', '연도별 용역', '대형'));
END $$;

CREATE TABLE IF NOT EXISTS master.project (
    project_id     varchar(10)  PRIMARY KEY,
    name           varchar(300) NOT NULL,
    client_id      varchar(10)  NOT NULL REFERENCES master.client(client_id),
    domain_id      varchar(10)  NOT NULL REFERENCES master.domain(domain_id),
    program_id     varchar(10)  REFERENCES master.program(program_id),
    contract_start date         NOT NULL,
    contract_end   date         NOT NULL,
    revision       bigint       NOT NULL DEFAULT 1,
    created_at     timestamptz  NOT NULL DEFAULT now(),
    updated_at     timestamptz  NOT NULL DEFAULT now()
);

-- 기존 RDS는 구버전 컬럼명(contract_start_date/contract_end_date)이라 CREATE TABLE IF NOT EXISTS 로는 안 바뀜. 최신 ERD 이름으로 맞춤
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'master' AND table_name = 'project' AND column_name = 'contract_start_date')
       AND NOT EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'master' AND table_name = 'project' AND column_name = 'contract_start') THEN
        ALTER TABLE master.project RENAME COLUMN contract_start_date TO contract_start;
    END IF;
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'master' AND table_name = 'project' AND column_name = 'contract_end_date')
       AND NOT EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'master' AND table_name = 'project' AND column_name = 'contract_end') THEN
        ALTER TABLE master.project RENAME COLUMN contract_end_date TO contract_end;
    END IF;
END $$;

ALTER TABLE master.project ADD COLUMN IF NOT EXISTS revision   bigint      NOT NULL DEFAULT 1;
ALTER TABLE master.project ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE master.project ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now();

CREATE TABLE IF NOT EXISTS master.role (
    role_id    varchar(10)  PRIMARY KEY,
    name       varchar(50)  NOT NULL,
    role_group varchar(10)  NOT NULL,
    full_name  varchar(100),
    ko_name    varchar(100)
);

CREATE TABLE IF NOT EXISTS master.tech (
    tech_id  varchar(10)  PRIMARY KEY,
    name     varchar(100) NOT NULL,
    category varchar(100) NOT NULL
);

CREATE TABLE IF NOT EXISTS master.change_log (
    change_id    uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    entity       varchar(30) NOT NULL,
    entity_key   varchar(10),
    change       varchar(30) NOT NULL,
    status       varchar(20) NOT NULL DEFAULT 'applied'
                 CHECK (status IN ('requested', 'applied', 'rejected')),
    task_id      uuid,
    before_value jsonb,
    after_value  jsonb,
    reason       text,
    requested_by uuid,
    changed_by   uuid,
    requested_at timestamptz,
    changed_at   timestamptz,
    CONSTRAINT chk_master_change_log_requested
        CHECK (status <> 'requested' OR requested_at IS NOT NULL),
    CONSTRAINT chk_master_change_log_applied
        CHECK (status <> 'applied' OR (entity_key IS NOT NULL AND changed_at IS NOT NULL))
);

-- 3. 01 원천
CREATE TABLE IF NOT EXISTS source.document (
    source_id     uuid         PRIMARY KEY DEFAULT gen_random_uuid(),
    bucket        varchar(100) NOT NULL,
    object_key    text         NOT NULL,
    s3_version_id text,
    content_hash  varchar(64)  NOT NULL,
    ingested_at   timestamptz  NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS identity.person (
    person_id     varchar(10)  PRIMARY KEY,
    person_name   varchar(100) NOT NULL,
    start_year    date         NOT NULL,
    ax_start_year date         NOT NULL,
    revision      bigint       NOT NULL DEFAULT 1,
    updated_at    timestamptz  NOT NULL DEFAULT now()
);

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'identity'
          AND table_name = 'person'
          AND column_name = 'start_year'
          AND data_type = 'integer'
    ) THEN
        ALTER TABLE identity.person
            ALTER COLUMN start_year    TYPE date USING to_date(start_year::text, 'YYYYMMDD'),
            ALTER COLUMN ax_start_year TYPE date USING to_date(ax_start_year::text, 'YYYYMMDD');
    END IF;

    IF NOT EXISTS (SELECT 1 FROM identity.person WHERE start_year IS NULL OR ax_start_year IS NULL) THEN
        ALTER TABLE identity.person
            ALTER COLUMN start_year    SET NOT NULL,
            ALTER COLUMN ax_start_year SET NOT NULL;
    ELSE
        RAISE EXCEPTION 'identity.person start_year/ax_start_year contains NULL values; cannot enforce NOT NULL';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS source."row" (
    row_id          varchar(20) NOT NULL,
    source_revision bigint      NOT NULL,
    source_id       uuid        NOT NULL REFERENCES source.document(source_id),
    person_id       varchar(10) NOT NULL REFERENCES identity.person(person_id),
    source_locator  text,
    raw_json        jsonb       NOT NULL,
    raw_hash        varchar(64) NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (row_id, source_revision)
);

-- 4. 07 사전
CREATE TABLE IF NOT EXISTS dictionary.catalog (
    catalog_id              int          PRIMARY KEY,
    revision                bigint       NOT NULL,
    schema_version          int          NOT NULL DEFAULT 3,
    dictionary_version      varchar(20)  NOT NULL DEFAULT '0.4.0',
    baseline_cutoff         date         NOT NULL DEFAULT DATE '2022-12-31',
    auto_confirm_threshold  decimal(3,2) NOT NULL DEFAULT 0.85,
    auto_register_threshold decimal(3,2) NOT NULL DEFAULT 0.95,
    updated_at              timestamptz  NOT NULL DEFAULT now()
);

ALTER TABLE dictionary.catalog ADD COLUMN IF NOT EXISTS schema_version          int          NOT NULL DEFAULT 3;
ALTER TABLE dictionary.catalog ADD COLUMN IF NOT EXISTS dictionary_version      varchar(20)  NOT NULL DEFAULT '0.4.0';
ALTER TABLE dictionary.catalog ADD COLUMN IF NOT EXISTS baseline_cutoff         date         NOT NULL DEFAULT DATE '2022-12-31';
ALTER TABLE dictionary.catalog ADD COLUMN IF NOT EXISTS auto_confirm_threshold  decimal(3,2) NOT NULL DEFAULT 0.85;
ALTER TABLE dictionary.catalog ADD COLUMN IF NOT EXISTS auto_register_threshold decimal(3,2) NOT NULL DEFAULT 0.95;

CREATE TABLE IF NOT EXISTS dictionary.rule (
    rule_id    uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS dictionary.rule_version (
    rule_id              uuid        NOT NULL REFERENCES dictionary.rule(rule_id),
    revision             bigint      NOT NULL,
    entity_type          varchar(20) NOT NULL,
    alias_key            text        NOT NULL,
    scope_key            text,
    conditions           jsonb,
    project_id           varchar(10) REFERENCES master.project(project_id),
    client_id            varchar(10) REFERENCES master.client(client_id),
    role_id              varchar(10) REFERENCES master.role(role_id),
    tech_id              varchar(10) REFERENCES master.tech(tech_id),
    origin               varchar(20) NOT NULL,
    evidence_decision_id uuid,
    status               varchar(20) NOT NULL DEFAULT 'active',
    block_reason         varchar(30),
    created_at           timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (rule_id, revision)
);

DO $$
DECLARE
    rec record;
BEGIN
    FOR rec IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'dictionary.rule_version'::regclass
          AND contype = 'c'
    LOOP
        EXECUTE format('ALTER TABLE dictionary.rule_version DROP CONSTRAINT IF EXISTS %I', rec.conname);
    END LOOP;

    ALTER TABLE dictionary.rule_version ADD COLUMN IF NOT EXISTS alias_key    text;
    ALTER TABLE dictionary.rule_version ADD COLUMN IF NOT EXISTS scope_key    text;
    ALTER TABLE dictionary.rule_version ADD COLUMN IF NOT EXISTS status       varchar(20) NOT NULL DEFAULT 'active';
    ALTER TABLE dictionary.rule_version ADD COLUMN IF NOT EXISTS block_reason varchar(30);
    ALTER TABLE dictionary.rule_version ALTER COLUMN conditions DROP NOT NULL;

    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'dictionary' AND table_name = 'rule' AND column_name = 'alias_key'
    ) THEN
        UPDATE dictionary.rule_version rv
           SET alias_key = COALESCE(rv.alias_key, r.alias_key),
               scope_key = COALESCE(rv.scope_key, NULLIF(r.scope_key, 'global'))
          FROM dictionary.rule r
         WHERE r.rule_id = rv.rule_id;

        -- 구버전 복합 FK(rule_id, entity_type) 및 dictionary.rule 의 구 제약 선행 제거
        FOR rec IN
            SELECT conname FROM pg_constraint
            WHERE conrelid = 'dictionary.rule_version'::regclass
              AND contype = 'f'
              AND confrelid = 'dictionary.rule'::regclass
        LOOP
            EXECUTE format('ALTER TABLE dictionary.rule_version DROP CONSTRAINT IF EXISTS %I', rec.conname);
        END LOOP;

        FOR rec IN
            SELECT conname FROM pg_constraint
            WHERE conrelid = 'dictionary.rule'::regclass
              AND contype IN ('f', 'c', 'u')
        LOOP
            EXECUTE format('ALTER TABLE dictionary.rule DROP CONSTRAINT IF EXISTS %I', rec.conname);
        END LOOP;

        ALTER TABLE dictionary.rule DROP COLUMN IF EXISTS entity_type;
        ALTER TABLE dictionary.rule DROP COLUMN IF EXISTS alias_key;
        ALTER TABLE dictionary.rule DROP COLUMN IF EXISTS scope_key;
        ALTER TABLE dictionary.rule DROP COLUMN IF EXISTS current_revision;
    END IF;

    -- 단일 열 FK(rule_id -> dictionary.rule.rule_id) 보장
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'dictionary.rule_version'::regclass
          AND contype = 'f'
          AND confrelid = 'dictionary.rule'::regclass
    ) THEN
        ALTER TABLE dictionary.rule_version
            ADD CONSTRAINT fk_rule_version_rule
            FOREIGN KEY (rule_id) REFERENCES dictionary.rule(rule_id);
    END IF;

    UPDATE dictionary.rule_version SET origin = 'baseline' WHERE origin = 'seed';

    IF NOT EXISTS (SELECT 1 FROM dictionary.rule_version WHERE alias_key IS NULL) THEN
        ALTER TABLE dictionary.rule_version ALTER COLUMN alias_key SET NOT NULL;
    ELSE
        RAISE EXCEPTION 'dictionary.rule_version.alias_key contains NULL values; cannot enforce NOT NULL';
    END IF;

    ALTER TABLE dictionary.rule_version DROP COLUMN IF EXISTS domain_id;
    ALTER TABLE dictionary.rule_version DROP COLUMN IF EXISTS created_by;

    ALTER TABLE dictionary.rule_version
        ADD CONSTRAINT chk_rule_version_entity_type
            CHECK (entity_type IN ('client', 'tech', 'role', 'project')),
        ADD CONSTRAINT chk_rule_version_origin
            CHECK (origin IN ('baseline', 'user2', 'jev')),
        ADD CONSTRAINT chk_rule_version_status
            CHECK (status IN ('active', 'blocked', 'inactive')),
        ADD CONSTRAINT chk_rule_version_block_reason
            CHECK (block_reason IS NULL OR block_reason IN ('AMBIGUOUS', 'CONFLICT')),
        ADD CONSTRAINT chk_rule_version_blocked_pair
            CHECK ((status = 'blocked') = (block_reason IS NOT NULL));
END $$;

-- 5. 02 판정과 User2
CREATE TABLE IF NOT EXISTS work.career (
    row_id                     varchar(20) NOT NULL,
    source_revision            bigint      NOT NULL,
    pre_hire                   boolean,
    performed_project_name     text,
    period_start               date,
    period_end                 date,
    duration_months            int         CHECK (duration_months > 0),
    period_end_type            varchar(20) CHECK (period_end_type IN ('recorded', 'planned')),
    load_phase                 varchar(20) CONSTRAINT chk_work_career_load_phase CHECK (load_phase IN ('baseline', 'incremental')),
    review_status              varchar(20) NOT NULL
                               CHECK (review_status IN ('auto', 'pending', 'approved', 'held')),
    pending_branches           text[],
    revision                   bigint      NOT NULL DEFAULT 1,
    evaluated_catalog_revision bigint,
    updated_at                 timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (row_id, source_revision),
    FOREIGN KEY (row_id, source_revision) REFERENCES source."row"(row_id, source_revision),
    CHECK ((period_start IS NOT NULL AND period_end IS NOT NULL) OR duration_months IS NOT NULL)
);

DO $$
BEGIN
    ALTER TABLE work.career ADD COLUMN IF NOT EXISTS load_phase varchar(20);
    ALTER TABLE work.career ALTER COLUMN pending_branches DROP NOT NULL;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'work.career'::regclass
          AND conname = 'chk_work_career_load_phase'
    ) THEN
        ALTER TABLE work.career
            ADD CONSTRAINT chk_work_career_load_phase
            CHECK (load_phase IS NULL OR load_phase IN ('baseline', 'incremental'));
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS work.norm_item (
    item_id                    uuid         PRIMARY KEY DEFAULT gen_random_uuid(),
    row_id                     varchar(20)  NOT NULL,
    source_revision            bigint       NOT NULL,
    source_locator             text,
    branch                     varchar(20)  NOT NULL
                               CHECK (branch IN ('client_project', 'tech', 'role', 'period')),
    field_name                 varchar(20)  NOT NULL
                               CHECK (field_name IN ('client', 'project', 'tech', 'role', 'period')),
    display_order              int          NOT NULL,
    raw_value                  text         NOT NULL DEFAULT '',
    alias_key                  text,
    status                     varchar(20)  NOT NULL
                               CHECK (status IN ('auto', 'pending', 'approved', 'rejected')),
    reason_code                varchar(30)
                               CHECK (reason_code IN (
                                   'LOW_PROB', 'UNSURE', 'NOT_LISTED', 'END_LOW', 'LIMIT',
                                   'NEW_CLIENT', 'NO_CANDIDATE', 'CLIENT_BLANK', 'DURATION_ONLY',
                                   'PERIOD_FORMAT', 'HIRE_DATE_UNKNOWN'
                               )),
    project_id                 varchar(10)  REFERENCES master.project(project_id),
    client_id                  varchar(10)  REFERENCES master.client(client_id),
    domain_id                  varchar(10)  REFERENCES master.domain(domain_id),
    role_id                    varchar(10)  REFERENCES master.role(role_id),
    tech_id                    varchar(10)  REFERENCES master.tech(tech_id),
    proposed_by                varchar(10)  CHECK (proposed_by IN ('dict', 'jev', 'user2')),
    confidence                 decimal(5,4),
    applied_rule_id            uuid,
    applied_rule_revision      bigint,
    evaluated_catalog_revision bigint,
    input_fingerprint          varchar(64),
    revision                   bigint       NOT NULL DEFAULT 1,
    updated_at                 timestamptz  NOT NULL DEFAULT now(),
    FOREIGN KEY (row_id, source_revision) REFERENCES work.career(row_id, source_revision),
    FOREIGN KEY (applied_rule_id, applied_rule_revision) REFERENCES dictionary.rule_version(rule_id, revision)
);

DO $$
DECLARE
    rec record;
BEGIN
    FOR rec IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'work.norm_item'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) ILIKE '%reason_code%'
    LOOP
        EXECUTE format('ALTER TABLE work.norm_item DROP CONSTRAINT IF EXISTS %I', rec.conname);
    END LOOP;

    ALTER TABLE work.norm_item ALTER COLUMN reason_code TYPE varchar(30);
    ALTER TABLE work.norm_item
        ADD CONSTRAINT chk_work_norm_item_reason_code
        CHECK (reason_code IS NULL OR reason_code IN (
            'LOW_PROB', 'UNSURE', 'NOT_LISTED', 'END_LOW', 'LIMIT',
            'NEW_CLIENT', 'NO_CANDIDATE', 'CLIENT_BLANK', 'DURATION_ONLY',
            'PERIOD_FORMAT', 'HIRE_DATE_UNKNOWN'
        ));
END $$;

DO $$
DECLARE
    cnt bigint;
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'work' AND table_name = 'review_task' AND column_name = 'item_id'
    ) THEN
        SELECT count(*) INTO cnt FROM work.review_task;
        IF cnt > 0 THEN
            RAISE EXCEPTION 'work.review_task has % existing rows; manual migration required', cnt;
        END IF;
        DROP TABLE work.review_task CASCADE;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS work.review_task (
    task_id                uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    row_id                 varchar(20) NOT NULL,
    source_revision        bigint      NOT NULL,
    branch                 varchar(20) NOT NULL
                           CHECK (branch IN ('client_project', 'tech', 'role', 'period')),
    status                 varchar(20) NOT NULL
                           CHECK (status IN ('open', 'answered', 'held')),
    reason_codes           text[]      NOT NULL,
    candidates             jsonb       NOT NULL DEFAULT '[]'::jsonb,
    context                jsonb,
    assignee_id            uuid,
    answer_action          varchar(20)
                           CHECK (answer_action IN ('approve', 'change', 'hold', 'reject', 'request_master')),
    answer_value           jsonb,
    answer_comment         text,
    register_alias         boolean     NOT NULL DEFAULT false,
    answered_by            uuid,
    answered_at            timestamptz,
    opened_career_revision bigint      NOT NULL,
    revision               bigint      NOT NULL DEFAULT 1,
    lease_expires_at       timestamptz,
    created_at             timestamptz NOT NULL DEFAULT now(),
    resolved_at            timestamptz,
    UNIQUE (row_id, source_revision, branch, opened_career_revision),
    FOREIGN KEY (row_id, source_revision) REFERENCES work.career(row_id, source_revision),
    CONSTRAINT chk_review_task_action_required
        CHECK (status = 'open' OR answer_action IS NOT NULL),
    CONSTRAINT chk_review_task_held_match
        CHECK ((status = 'held') = (answer_action IS NOT DISTINCT FROM 'hold'))
);

CREATE TABLE IF NOT EXISTS work.review_task_item (
    task_id uuid NOT NULL REFERENCES work.review_task(task_id),
    item_id uuid NOT NULL REFERENCES work.norm_item(item_id),
    PRIMARY KEY (task_id, item_id)
);

CREATE TABLE IF NOT EXISTS work.decision_log (
    decision_id       uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    item_id           uuid        NOT NULL REFERENCES work.norm_item(item_id),
    item_revision     bigint      NOT NULL,
    method            varchar(10) NOT NULL CHECK (method IN ('dict', 'jev', 'user2')),
    task_id           uuid        REFERENCES work.review_task(task_id),
    actor_id          uuid,
    before_value      jsonb,
    after_value       jsonb,
    input_fingerprint varchar(64),
    rule_id           uuid,
    rule_revision     bigint,
    catalog_revision  bigint,
    model_info        jsonb,
    reason            text,
    created_at        timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (rule_id, rule_revision) REFERENCES dictionary.rule_version(rule_id, revision)
);

DO $$
BEGIN
    ALTER TABLE work.decision_log ADD COLUMN IF NOT EXISTS task_id uuid;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'work.decision_log'::regclass
          AND contype = 'f'
          AND confrelid = 'work.review_task'::regclass
    ) THEN
        ALTER TABLE work.decision_log
            ADD CONSTRAINT fk_decision_log_task
            FOREIGN KEY (task_id) REFERENCES work.review_task(task_id);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'dictionary.rule_version'::regclass
          AND contype = 'f'
          AND confrelid = 'work.decision_log'::regclass
    ) THEN
        ALTER TABLE dictionary.rule_version
            ADD CONSTRAINT fk_rule_version_evidence_decision
            FOREIGN KEY (evidence_decision_id) REFERENCES work.decision_log(decision_id);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'master.change_log'::regclass
          AND contype = 'f'
          AND confrelid = 'work.review_task'::regclass
    ) THEN
        ALTER TABLE master.change_log
            ADD CONSTRAINT fk_master_change_log_task
            FOREIGN KEY (task_id) REFERENCES work.review_task(task_id);
    END IF;
END $$;

-- 6. 03 승인과 확정 참여
CREATE TABLE IF NOT EXISTS final.approval (
    approval_id       uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    row_id            varchar(20) NOT NULL,
    source_revision   bigint      NOT NULL,
    approved_by       uuid,
    career_revision   bigint      NOT NULL,
    catalog_revision  bigint,
    approved_snapshot jsonb       NOT NULL,
    snapshot_hash     varchar(64) NOT NULL,
    approved_at       timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (row_id, source_revision) REFERENCES work.career(row_id, source_revision)
);

CREATE TABLE IF NOT EXISTS final.participation (
    participation_id varchar(20) PRIMARY KEY,
    person_id        varchar(10) NOT NULL REFERENCES identity.person(person_id),
    pre_hire         boolean     NOT NULL DEFAULT false,
    project_id       varchar(10) REFERENCES master.project(project_id),
    program_id       varchar(10) REFERENCES master.program(program_id),
    client_id        varchar(10) NOT NULL REFERENCES master.client(client_id),
    domain_id        varchar(10) NOT NULL REFERENCES master.domain(domain_id),
    period_start     date,
    period_end       date,
    duration_months  int         CHECK (duration_months > 0),
    period_end_type  varchar(20) NOT NULL CHECK (period_end_type IN ('recorded', 'planned')),
    publish_revision bigint      NOT NULL,
    published_at     timestamptz,
    CHECK (pre_hire OR project_id IS NOT NULL),
    CHECK ((period_start IS NOT NULL AND period_end IS NOT NULL) OR duration_months IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_participation_person
    ON final.participation (person_id);

CREATE TABLE IF NOT EXISTS final.participation_segment (
    row_id                 varchar(20) PRIMARY KEY,
    approval_id            uuid        NOT NULL UNIQUE REFERENCES final.approval(approval_id),
    participation_id       varchar(20) NOT NULL REFERENCES final.participation(participation_id),
    segment_no             int         NOT NULL CHECK (segment_no >= 1),
    performed_project_name text,
    period_start           date,
    period_end             date,
    duration_months        int,
    period_end_type        varchar(20) NOT NULL CHECK (period_end_type IN ('recorded', 'planned')),
    UNIQUE (participation_id, segment_no)
);

CREATE INDEX IF NOT EXISTS idx_segment_participation
    ON final.participation_segment (participation_id);

CREATE TABLE IF NOT EXISTS final.segment_role (
    row_id  varchar(20) NOT NULL REFERENCES final.participation_segment(row_id),
    role_id varchar(10) NOT NULL REFERENCES master.role(role_id),
    PRIMARY KEY (row_id, role_id)
);

CREATE TABLE IF NOT EXISTS final.segment_tech (
    row_id  varchar(20) NOT NULL REFERENCES final.participation_segment(row_id),
    tech_id varchar(10) NOT NULL REFERENCES master.tech(tech_id),
    PRIMARY KEY (row_id, tech_id)
);

CREATE TABLE IF NOT EXISTS final.person_tech (
    person_id        varchar(10) NOT NULL REFERENCES identity.person(person_id),
    tech_id          varchar(10) NOT NULL REFERENCES master.tech(tech_id),
    proficiency      varchar(2)  NOT NULL CHECK (proficiency IN ('상', '중', '하')),
    project_count    int         NOT NULL DEFAULT 0,
    declared         boolean     NOT NULL DEFAULT false,
    publish_revision bigint      NOT NULL,
    PRIMARY KEY (person_id, tech_id)
);

CREATE OR REPLACE VIEW final.participation_role AS
SELECT DISTINCT ps.participation_id, sr.role_id
FROM final.participation_segment ps
JOIN final.segment_role sr ON sr.row_id = ps.row_id;

CREATE OR REPLACE VIEW final.participation_tech AS
SELECT DISTINCT ps.participation_id, st.tech_id
FROM final.participation_segment ps
JOIN final.segment_tech st ON st.row_id = ps.row_id;

-- 기존 work.career 행 load_phase 백필 (2022-12-31 기준)
UPDATE work.career c
   SET load_phase = CASE
       WHEN c.period_start IS NOT NULL THEN
           CASE WHEN c.period_start <= DATE '2022-12-31' THEN 'baseline' ELSE 'incremental' END
       ELSE (
           SELECT CASE WHEN mp.contract_start <= DATE '2022-12-31' THEN 'baseline' ELSE 'incremental' END
             FROM final.participation_segment ps
             JOIN final.participation fp ON fp.participation_id = ps.participation_id
             JOIN master.project mp      ON mp.project_id = fp.project_id
            WHERE ps.row_id = c.row_id
            LIMIT 1
       )
   END
 WHERE c.load_phase IS NULL;

-- 7. 04 그래프 반영 & 05 재판정
CREATE TABLE IF NOT EXISTS ops.outbox (
    event_id               uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate              varchar(20) NOT NULL CHECK (aggregate IN ('participation', 'person_tech')),
    aggregate_id           varchar(20) NOT NULL,
    person_id              varchar(10) NOT NULL REFERENCES identity.person(person_id),
    publish_revision       bigint      NOT NULL,
    event_type             varchar(10) NOT NULL CHECK (event_type IN ('UPSERT', 'DELETE')),
    payload_schema_version int         NOT NULL,
    payload                jsonb       NOT NULL,
    payload_hash           varchar(64) NOT NULL,
    status                 varchar(20) NOT NULL,
    attempt_count          int         NOT NULL DEFAULT 0,
    next_retry_at          timestamptz,
    locked_by              varchar(100),
    lease_token            uuid,
    lease_expires_at       timestamptz,
    last_error             text,
    created_at             timestamptz NOT NULL DEFAULT now(),
    sent_at                timestamptz,
    UNIQUE (aggregate, aggregate_id, publish_revision, event_type)
);

CREATE INDEX IF NOT EXISTS idx_outbox_pending
    ON ops.outbox (status, next_retry_at);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM ops.outbox WHERE payload IS NULL OR payload_hash IS NULL) THEN
        ALTER TABLE ops.outbox
            ALTER COLUMN payload      SET NOT NULL,
            ALTER COLUMN payload_hash SET NOT NULL;
    ELSE
        RAISE EXCEPTION 'ops.outbox payload/payload_hash contains NULL values; cannot enforce NOT NULL';
    END IF;
END $$;

DO $$
DECLARE
    cnt_job    bigint;
    cnt_target bigint;
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'ops' AND table_name = 'refresh_job'
          AND column_name = 'requested_catalog_revision'
    ) THEN
        SELECT count(*) INTO cnt_job FROM ops.refresh_job;
        SELECT count(*) INTO cnt_target FROM ops.refresh_target;
        IF cnt_job > 0 OR cnt_target > 0 THEN
            RAISE EXCEPTION 'ops.refresh_job/target has existing rows (%, %); manual migration required', cnt_job, cnt_target;
        END IF;
        DROP TABLE ops.refresh_target;
        DROP TABLE ops.refresh_job;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS ops.refresh_job (
    job_id           uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    trigger_type     varchar(30) NOT NULL
                     CHECK (trigger_type IN ('RULE_CHANGE', 'MASTER_CHANGE', 'SOURCE_CHANGE')),
    rule_id          uuid        REFERENCES dictionary.rule(rule_id),
    change_id        uuid        REFERENCES master.change_log(change_id),
    status           varchar(20) NOT NULL,
    attempt_count    int         NOT NULL DEFAULT 0,
    lease_expires_at timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS ops.refresh_target (
    job_id                    uuid        NOT NULL REFERENCES ops.refresh_job(job_id),
    row_id                    varchar(20) NOT NULL,
    expected_source_revision  bigint      NOT NULL,
    expected_career_revision  bigint,
    expected_catalog_revision bigint,
    status                    varchar(20) NOT NULL,
    PRIMARY KEY (job_id, row_id),
    FOREIGN KEY (row_id, expected_source_revision) REFERENCES work.career(row_id, source_revision)
);


-- ==================== V3__align_dev_and_erd.sql ====================

-- V3: dev(+V2)와 빈 DB(V1→V2) 스키마를 같은 모양으로 맞춤 (#28)
-- 기준: ERD에만 있던 NOT NULL, CHECK, 기본값은 dev에 추가. dev에만 있던 것(created_at, 기본값, UNIQUE, CASCADE FK, 인덱스)은 빈 DB에도 추가.
-- 두 쪽 어디서 돌아도 같은 결과가 나오게 전부 "없으면 추가" 또는 "지우고 다시 만들기"로 씀.
-- 2026-11-26 dev 덤프 복구본에서 새 NOT NULL, CHECK, UNIQUE 위반 0건 확인. 그 뒤 dev 데이터가 조건을 어기면 이 마이그레이션이 실패하고 롤백됨

-- 1. 롤링 배포용 호환 뷰 제거 (V2). 이 뒤로는 V2 이전 이미지로 롤백 불가
DROP VIEW IF EXISTS identity.app_user;

-- 2. 기본값 (dev에 있던 것 + ERD의 pre_hire)
ALTER TABLE dictionary.rule_version ALTER COLUMN conditions SET DEFAULT '{}'::jsonb;
ALTER TABLE final.participation ALTER COLUMN pre_hire SET DEFAULT false;
ALTER TABLE final.participation ALTER COLUMN publish_revision SET DEFAULT 1;
ALTER TABLE final.person_tech ALTER COLUMN publish_revision SET DEFAULT 1;
ALTER TABLE ops.outbox ALTER COLUMN payload_schema_version SET DEFAULT 1;
ALTER TABLE ops.outbox ALTER COLUMN status SET DEFAULT 'pending';
ALTER TABLE work.career ALTER COLUMN pending_branches SET DEFAULT '{}'::text[];
ALTER TABLE work.career ALTER COLUMN review_status SET DEFAULT 'pending';
ALTER TABLE work.norm_item ALTER COLUMN display_order SET DEFAULT 0;
ALTER TABLE work.norm_item ALTER COLUMN status SET DEFAULT 'pending';

-- 3. NOT NULL (ERD)
ALTER TABLE final.participation ALTER COLUMN client_id SET NOT NULL;
ALTER TABLE final.participation ALTER COLUMN domain_id SET NOT NULL;
ALTER TABLE final.person_tech ALTER COLUMN proficiency SET NOT NULL;
ALTER TABLE master.project ALTER COLUMN contract_start SET NOT NULL;
ALTER TABLE master.project ALTER COLUMN contract_end SET NOT NULL;
ALTER TABLE master.project ALTER COLUMN domain_id SET NOT NULL;
ALTER TABLE master.role ALTER COLUMN role_group SET NOT NULL;
ALTER TABLE master.tech ALTER COLUMN category SET NOT NULL;

-- 4. master.*.created_at (dev)
ALTER TABLE master.client ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE master.domain ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE master.program ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE master.role ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE master.tech ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now();

-- 5. CHECK, UNIQUE 없으면 추가
DO $$
DECLARE
    item record;
BEGIN
    FOR item IN
        SELECT *
        FROM (VALUES
            -- ERD
            ('final.participation', 'participation_check',
             'CHECK (pre_hire OR project_id IS NOT NULL)'),
            ('final.participation', 'participation_check1',
             'CHECK ((period_start IS NOT NULL AND period_end IS NOT NULL) OR duration_months IS NOT NULL)'),
            ('final.participation', 'participation_duration_months_check',
             'CHECK (duration_months > 0)'),
            ('final.participation_segment', 'participation_segment_segment_no_check',
             'CHECK (segment_no >= 1)'),
            ('final.participation_segment', 'participation_segment_approval_id_key',
             'UNIQUE (approval_id)'),
            ('work.career', 'career_check',
             'CHECK ((period_start IS NOT NULL AND period_end IS NOT NULL) OR duration_months IS NOT NULL)'),
            ('work.career', 'career_duration_months_check',
             'CHECK (duration_months > 0)'),
            -- dev
            ('final.approval', 'approval_approval_id_row_id_key',
             'UNIQUE (approval_id, row_id)'),
            ('ops.outbox', 'outbox_status_check',
             'CHECK (status IN (''pending'', ''sending'', ''sent'', ''failed''))'),
            ('source.document', 'document_bucket_object_key_content_hash_key',
             'UNIQUE (bucket, object_key, content_hash)')
        ) AS v(tbl, name, def)
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_constraint
                       WHERE conrelid = item.tbl::regclass AND conname = item.name) THEN
            EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I %s', item.tbl, item.name, item.def);
        END IF;
    END LOOP;
END $$;

-- 6. FK 이름을 PostgreSQL 기본 규칙(<테이블>_<컬럼>_fkey)으로 통일 (dev, 빈 DB가 서로 다른 이름을 씀)
DO $$
DECLARE
    item record;
BEGIN
    FOR item IN
        SELECT *
        FROM (VALUES
            ('dictionary.rule_version', 'fk_rule_version_rule', 'rule_version_rule_id_fkey'),
            ('dictionary.rule_version', 'fk_rule_version_evidence_decision', 'rule_version_evidence_decision_id_fkey'),
            ('master.client', 'fk_master_client_domain', 'client_domain_id_fkey'),
            ('work.decision_log', 'fk_decision_log_task', 'decision_log_task_id_fkey')
        ) AS v(tbl, old_name, new_name)
    LOOP
        IF EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conrelid = item.tbl::regclass AND conname = item.old_name) THEN
            EXECUTE format('ALTER TABLE %s RENAME CONSTRAINT %I TO %I', item.tbl, item.old_name, item.new_name);
        END IF;
    END LOOP;
END $$;

-- 7. 세그먼트 FK, UNIQUE는 dev 방식으로 다시 만듦
--    - 참여를 지우면 세그먼트, 세그먼트 역할·기술까지 같이 지움 (참여 재계산 때 통째로 바꿈)
--    - (participation_id, segment_no) UNIQUE와 참여 FK는 DEFERRABLE. 한 트랜잭션에서 세그먼트 번호를 다시 매길 때 중간 충돌 안 나게
--    - 승인 FK는 (approval_id, row_id) 묶음. 세그먼트의 row_id가 그 승인의 row_id와 같아야 함
ALTER TABLE final.participation_segment DROP CONSTRAINT IF EXISTS participation_segment_approval_id_fkey;
ALTER TABLE final.participation_segment DROP CONSTRAINT IF EXISTS participation_segment_approval_id_row_id_fkey;
ALTER TABLE final.participation_segment
    ADD CONSTRAINT participation_segment_approval_id_row_id_fkey
        FOREIGN KEY (approval_id, row_id) REFERENCES final.approval (approval_id, row_id);

ALTER TABLE final.participation_segment DROP CONSTRAINT IF EXISTS participation_segment_participation_id_fkey;
ALTER TABLE final.participation_segment
    ADD CONSTRAINT participation_segment_participation_id_fkey
        FOREIGN KEY (participation_id) REFERENCES final.participation (participation_id)
            ON UPDATE CASCADE ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE final.participation_segment DROP CONSTRAINT IF EXISTS participation_segment_participation_id_segment_no_key;
ALTER TABLE final.participation_segment
    ADD CONSTRAINT participation_segment_participation_id_segment_no_key
        UNIQUE (participation_id, segment_no) DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE final.segment_role DROP CONSTRAINT IF EXISTS segment_role_row_id_fkey;
ALTER TABLE final.segment_role
    ADD CONSTRAINT segment_role_row_id_fkey
        FOREIGN KEY (row_id) REFERENCES final.participation_segment (row_id) ON DELETE CASCADE;

ALTER TABLE final.segment_tech DROP CONSTRAINT IF EXISTS segment_tech_row_id_fkey;
ALTER TABLE final.segment_tech
    ADD CONSTRAINT segment_tech_row_id_fkey
        FOREIGN KEY (row_id) REFERENCES final.participation_segment (row_id) ON DELETE CASCADE;

-- 8. 조회 인덱스 (dev)
-- dev에만 있던 두 개는 V2의 idx_participation_person, idx_outbox_pending과 같은 컬럼이라 지움 (같은 인덱스 두 벌)
DROP INDEX IF EXISTS final.participation_person_id_idx;
DROP INDEX IF EXISTS ops.outbox_status_next_retry_at_idx;
CREATE INDEX IF NOT EXISTS approval_row_id_idx ON final.approval (row_id);
CREATE INDEX IF NOT EXISTS participation_project_id_idx ON final.participation (project_id);
CREATE INDEX IF NOT EXISTS project_client_id_idx ON master.project (client_id);
CREATE INDEX IF NOT EXISTS project_program_id_idx ON master.project (program_id);
CREATE INDEX IF NOT EXISTS row_person_id_idx ON source."row" (person_id);
CREATE INDEX IF NOT EXISTS career_review_status_idx ON work.career (review_status);
CREATE INDEX IF NOT EXISTS decision_log_item_id_idx ON work.decision_log (item_id);
CREATE INDEX IF NOT EXISTS norm_item_row_id_source_revision_idx ON work.norm_item (row_id, source_revision);
CREATE INDEX IF NOT EXISTS norm_item_status_idx ON work.norm_item (status);


-- ==================== V4__add_app_user_refresh_version.sql ====================

-- V4: 계정별 refresh token 버전 (#47)
-- 관리자가 계정을 막거나 비밀번호를 초기화하면 같은 트랜잭션에서 +1. 토큰은 발급 때의 버전을 Redis에 같이 저장하고
-- 재발급 때 DB 값과 다르면 거절. Redis 폐기가 실패하거나, 그 사이 진행 중이던 로그인이 늦게 토큰을 저장해도 막힘.
-- 기존 행, 기존 토큰(버전 없음)은 0이라 배포해도 로그인이 안 풀림
ALTER TABLE auth.app_user ADD COLUMN IF NOT EXISTS refresh_version bigint NOT NULL DEFAULT 0;


-- ==================== V5__add_query_history_display_columns.sql ====================

-- V5: 질문 기록 화면용 칸 (#81)
-- client 사이드바·최근 검색이 쓰는 이름 변경(title), 고정(is_pinned), 결과 인원(result_count)
-- 칸만 더하고 기존 칸 뜻은 그대로. 기존 행은 title NULL(화면은 question_text를 보여줌), 고정 안 함, 결과 인원 모름
-- cypher NOT NULL은 그대로 두고, 검색 에이전트가 Cypher를 안 돌려주는 동안은 ''로 저장

ALTER TABLE search.query_history ADD COLUMN IF NOT EXISTS title varchar(60);
ALTER TABLE search.query_history ADD COLUMN IF NOT EXISTS is_pinned boolean NOT NULL DEFAULT false;
ALTER TABLE search.query_history ADD COLUMN IF NOT EXISTS result_count int;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conrelid = 'search.query_history'::regclass
                     AND conname = 'query_history_result_count_check') THEN
        ALTER TABLE search.query_history
            ADD CONSTRAINT query_history_result_count_check CHECK (result_count IS NULL OR result_count >= 0);
    END IF;
END $$;

-- 내 기록 목록: 숨기지 않은 것을 최근 순으로 (고정은 화면에서 따로 묶음)
CREATE INDEX IF NOT EXISTS idx_query_history_user_visible_recent
    ON search.query_history (user_id, updated_at DESC)
    WHERE is_hidden = false;


-- ==================== V6__add_rule_version_alias_text.sql ====================

-- V6: 별칭 원래 표기 (#106)
-- rule_version은 정규화한 조회 키(alias_key: 앞뒤 공백 제거, 공백 하나로, 소문자)만 저장해서
-- 'SK Telecom', 'SKT' 같은 원래 표기가 사전 파일·검토 답(jev register_alias의 text)에만 있고 DB에서는 사라졌음.
-- 관리자 별칭 사전 화면이 원래 표기를 보여 주려고 칸을 더함. 매칭(판정)은 그대로 alias_key로만 함
-- NULL 허용, 기본값 없음: 기존 행과 지금 쓰는 쪽(jev 등)을 안 깨고, 비어 있으면 화면은 alias_key를 보여 줌.
-- 기본값 없는 NULL 칸 추가라 테이블을 다시 쓰지 않음 (dev에서도 바로 끝남)

ALTER TABLE dictionary.rule_version ADD COLUMN IF NOT EXISTS alias_text text;

COMMENT ON COLUMN dictionary.rule_version.alias_text IS
    '별칭 원래 표기 (화면 표시용). 매칭은 alias_key로만 함. NULL이면 alias_key를 보여 줌 (#106)';


-- ==================== V7__align_dev_column_types.sql ====================

-- V7: dev RDS 칼럼 타입을 ERD(빈 DB에 V1~V6을 돌린 결과)에 맞춤 (#110)
-- dev는 Flyway 전에 손으로 만든 스키마라 V2·V3로 칸·제약·FK는 맞췄지만 칼럼 타입 55개가 달랐음
-- (2026-12-01 dev 구조 덤프와 빈 DB 비교. ID 칸이 dev는 varchar(50)/(100), ERD는 varchar(10)/(20) 등).
-- 타입이 다른 칸만 바꿔서 빈 DB·로컬에서는 아무것도 안 함.
-- 좁히는 칸은 dev 데이터 최대 길이를 재서 모두 ERD 길이 안에 들어가는 걸 확인함 (넘는 행 0).
-- 그래도 안 맞는 값이 있으면 ALTER가 실패하고 이 마이그레이션 전체가 롤백돼서 dev는 그대로 남음 (PostgreSQL DDL은 트랜잭션)
-- 좁히는 ALTER는 테이블을 다시 써서 그 테이블에 잠금이 걸림. dev 테이블은 1만 행 남짓이라 금방 끝남

-- 칸을 쓰는 뷰는 타입을 못 바꿔서 지웠다 V2와 같은 정의로 다시 만듦
DROP VIEW IF EXISTS final.participation_role;
DROP VIEW IF EXISTS final.participation_tech;

DO $$
DECLARE
    target record;
    current_type text;
BEGIN
    FOR target IN
        SELECT * FROM (VALUES
            ('dictionary', 'rule_version', 'client_id', 'character varying(10)'),
            ('dictionary', 'rule_version', 'project_id', 'character varying(10)'),
            ('dictionary', 'rule_version', 'role_id', 'character varying(10)'),
            ('dictionary', 'rule_version', 'tech_id', 'character varying(10)'),
            ('final', 'approval', 'row_id', 'character varying(20)'),
            ('final', 'participation', 'client_id', 'character varying(10)'),
            ('final', 'participation', 'domain_id', 'character varying(10)'),
            ('final', 'participation', 'participation_id', 'character varying(20)'),
            ('final', 'participation', 'period_end_type', 'character varying(20)'),
            ('final', 'participation', 'person_id', 'character varying(10)'),
            ('final', 'participation', 'program_id', 'character varying(10)'),
            ('final', 'participation', 'project_id', 'character varying(10)'),
            ('final', 'participation_segment', 'participation_id', 'character varying(20)'),
            ('final', 'participation_segment', 'period_end_type', 'character varying(20)'),
            ('final', 'participation_segment', 'row_id', 'character varying(20)'),
            ('final', 'person_tech', 'person_id', 'character varying(10)'),
            ('final', 'person_tech', 'proficiency', 'character varying(2)'),
            ('final', 'person_tech', 'tech_id', 'character varying(10)'),
            ('final', 'segment_role', 'role_id', 'character varying(10)'),
            ('final', 'segment_role', 'row_id', 'character varying(20)'),
            ('final', 'segment_tech', 'row_id', 'character varying(20)'),
            ('final', 'segment_tech', 'tech_id', 'character varying(10)'),
            ('identity', 'person', 'person_id', 'character varying(10)'),
            ('master', 'client', 'client_id', 'character varying(10)'),
            ('master', 'domain', 'domain_id', 'character varying(10)'),
            ('master', 'program', 'client_id', 'character varying(10)'),
            ('master', 'program', 'program_id', 'character varying(10)'),
            ('master', 'program', 'type', 'character varying(20)'),
            ('master', 'project', 'client_id', 'character varying(10)'),
            ('master', 'project', 'domain_id', 'character varying(10)'),
            ('master', 'project', 'program_id', 'character varying(10)'),
            ('master', 'project', 'project_id', 'character varying(10)'),
            ('master', 'role', 'full_name', 'character varying(100)'),
            ('master', 'role', 'name', 'character varying(50)'),
            ('master', 'role', 'role_group', 'character varying(10)'),
            ('master', 'role', 'role_id', 'character varying(10)'),
            ('master', 'tech', 'tech_id', 'character varying(10)'),
            ('ops', 'outbox', 'aggregate', 'character varying(20)'),
            ('ops', 'outbox', 'aggregate_id', 'character varying(20)'),
            ('ops', 'outbox', 'event_type', 'character varying(10)'),
            ('ops', 'outbox', 'person_id', 'character varying(10)'),
            ('source', 'row', 'person_id', 'character varying(10)'),
            ('source', 'row', 'row_id', 'character varying(20)'),
            ('work', 'career', 'period_end_type', 'character varying(20)'),
            ('work', 'career', 'review_status', 'character varying(20)'),
            ('work', 'career', 'row_id', 'character varying(20)'),
            ('work', 'decision_log', 'method', 'character varying(10)'),
            ('work', 'norm_item', 'client_id', 'character varying(10)'),
            ('work', 'norm_item', 'confidence', 'numeric(5,4)'),
            ('work', 'norm_item', 'domain_id', 'character varying(10)'),
            ('work', 'norm_item', 'project_id', 'character varying(10)'),
            ('work', 'norm_item', 'proposed_by', 'character varying(10)'),
            ('work', 'norm_item', 'role_id', 'character varying(10)'),
            ('work', 'norm_item', 'row_id', 'character varying(20)'),
            ('work', 'norm_item', 'tech_id', 'character varying(10)')
        ) AS v(schema_name, table_name, column_name, erd_type)
    LOOP
        SELECT format_type(a.atttypid, a.atttypmod) INTO current_type
          FROM pg_attribute a
         WHERE a.attrelid = format('%I.%I', target.schema_name, target.table_name)::regclass
           AND a.attname = target.column_name
           AND NOT a.attisdropped;
        IF current_type IS NULL THEN
            RAISE EXCEPTION 'V7: %.%.% 칸이 없음', target.schema_name, target.table_name, target.column_name;
        END IF;
        IF current_type <> target.erd_type THEN
            EXECUTE format('ALTER TABLE %I.%I ALTER COLUMN %I TYPE %s',
                           target.schema_name, target.table_name, target.column_name, target.erd_type);
        END IF;
    END LOOP;
END $$;

CREATE VIEW final.participation_role AS
SELECT DISTINCT ps.participation_id, sr.role_id
FROM final.participation_segment ps
JOIN final.segment_role sr ON sr.row_id = ps.row_id;

CREATE VIEW final.participation_tech AS
SELECT DISTINCT ps.participation_id, st.tech_id
FROM final.participation_segment ps
JOIN final.segment_tech st ON st.row_id = ps.row_id;


-- ==================== V8__fill_duration_months.sql ====================

-- V8: 날짜가 있는 기간도 개월 수(duration_months)를 채움 (#114)
-- 지금은 날짜 없이 "N개월"로만 적힌 줄만 값이 있고, 날짜가 있는 줄(dev 4,042줄)은 비어 있었음.
-- 규칙 (팀 결정 2026-12-01)
--   - 다 채운 개월 수(종료일 포함. jeve-jev months_between과 같은 셈법) + 남은 일수가 15일 이상이면 1개월 올림, 0이면 1개월
--     예: 1/1~4/14 → 3, 1/1~4/16 → 4, 1/1~1/14 → 1, 1/1~1/18 → 1, 1/1~2/15 → 2
--   - 끝난 줄(period_end_type = 'recorded')은 종료일까지, 참여 중(planned)은 오늘(서울)까지. 예정 종료일을 넘기면 종료일에서 멈춤
--   - 여러 줄을 묶은 참여(final.participation)도 참여 시작일~끝일로 셈
--   - 날짜가 없는 "N개월" 줄은 손대지 않음
-- 새로 들어오거나 날짜가 바뀌는 줄은 트리거가 채우고, 참여 중 줄은 server가 매일 work.refresh_planned_durations()로 다시 셈

-- 두 날짜 사이 개월 수 (위 반올림 규칙). 날짜가 하나라도 없으면 NULL
CREATE OR REPLACE FUNCTION work.round_months(start_date date, end_date date)
    RETURNS integer
    LANGUAGE sql
    IMMUTABLE
AS $$
    SELECT CASE
               WHEN start_date IS NULL OR end_date IS NULL THEN NULL
               ELSE greatest(1, (extract(year FROM span) * 12 + extract(month FROM span))::integer
                                + CASE WHEN extract(day FROM span) >= 15 THEN 1 ELSE 0 END)
           END
      FROM (SELECT age(end_date + 1, start_date) AS span) s
$$;

-- 그 줄의 개월 수. 참여 중이면 as_of(오늘)까지만 셈
CREATE OR REPLACE FUNCTION work.period_months(start_date date, end_date date, end_type text, as_of date)
    RETURNS integer
    LANGUAGE sql
    IMMUTABLE
AS $$
    SELECT work.round_months(start_date,
                             CASE WHEN end_type = 'planned' THEN least(end_date, as_of) ELSE end_date END)
$$;

-- 날짜가 있으면 개월 수를 늘 계산값으로 맞춤 (쓰는 쪽이 넣은 값보다 날짜가 우선)
CREATE OR REPLACE FUNCTION work.fill_duration_months()
    RETURNS trigger
    LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.period_start IS NOT NULL AND NEW.period_end IS NOT NULL THEN
        NEW.duration_months := work.period_months(NEW.period_start, NEW.period_end, NEW.period_end_type,
                                                  (now() AT TIME ZONE 'Asia/Seoul')::date);
    END IF;
    RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS trg_fill_duration_months ON work.career;
CREATE TRIGGER trg_fill_duration_months
    BEFORE INSERT OR UPDATE OF period_start, period_end, period_end_type, duration_months ON work.career
    FOR EACH ROW EXECUTE FUNCTION work.fill_duration_months();

DROP TRIGGER IF EXISTS trg_fill_duration_months ON final.participation;
CREATE TRIGGER trg_fill_duration_months
    BEFORE INSERT OR UPDATE OF period_start, period_end, period_end_type, duration_months ON final.participation
    FOR EACH ROW EXECUTE FUNCTION work.fill_duration_months();

DROP TRIGGER IF EXISTS trg_fill_duration_months ON final.participation_segment;
CREATE TRIGGER trg_fill_duration_months
    BEFORE INSERT OR UPDATE OF period_start, period_end, period_end_type, duration_months ON final.participation_segment
    FOR EACH ROW EXECUTE FUNCTION work.fill_duration_months();

-- 참여 중 줄을 오늘 기준으로 다시 셈. 값이 바뀐 줄 수를 돌려줌 (server가 매일, 시작할 때 부름)
CREATE OR REPLACE FUNCTION work.refresh_planned_durations()
    RETURNS integer
    LANGUAGE plpgsql
AS $$
DECLARE
    today date := (now() AT TIME ZONE 'Asia/Seoul')::date;
    changed integer := 0;
    n integer;
BEGIN
    UPDATE work.career
       SET duration_months = work.period_months(period_start, period_end, period_end_type, today)
     WHERE period_end_type = 'planned' AND period_start IS NOT NULL AND period_end IS NOT NULL
       AND duration_months IS DISTINCT FROM work.period_months(period_start, period_end, period_end_type, today);
    GET DIAGNOSTICS n = ROW_COUNT;
    changed := changed + n;

    UPDATE final.participation
       SET duration_months = work.period_months(period_start, period_end, period_end_type, today)
     WHERE period_end_type = 'planned' AND period_start IS NOT NULL AND period_end IS NOT NULL
       AND duration_months IS DISTINCT FROM work.period_months(period_start, period_end, period_end_type, today);
    GET DIAGNOSTICS n = ROW_COUNT;
    changed := changed + n;

    UPDATE final.participation_segment
       SET duration_months = work.period_months(period_start, period_end, period_end_type, today)
     WHERE period_end_type = 'planned' AND period_start IS NOT NULL AND period_end IS NOT NULL
       AND duration_months IS DISTINCT FROM work.period_months(period_start, period_end, period_end_type, today);
    GET DIAGNOSTICS n = ROW_COUNT;
    changed := changed + n;

    RETURN changed;
END
$$;

-- 기존 줄 채우기 (날짜가 있는 줄만. 트리거가 같은 값으로 계산)
UPDATE work.career
   SET duration_months = work.period_months(period_start, period_end, period_end_type, (now() AT TIME ZONE 'Asia/Seoul')::date)
 WHERE period_start IS NOT NULL AND period_end IS NOT NULL;
UPDATE final.participation
   SET duration_months = work.period_months(period_start, period_end, period_end_type, (now() AT TIME ZONE 'Asia/Seoul')::date)
 WHERE period_start IS NOT NULL AND period_end IS NOT NULL;
UPDATE final.participation_segment
   SET duration_months = work.period_months(period_start, period_end, period_end_type, (now() AT TIME ZONE 'Asia/Seoul')::date)
 WHERE period_start IS NOT NULL AND period_end IS NOT NULL;

COMMENT ON COLUMN work.career.duration_months IS
    '개월 수. 날짜가 있으면 트리거가 계산(다 채운 개월 + 15일 이상 남으면 올림, 최소 1, 참여 중이면 오늘까지). 날짜 없으면 원천의 N개월';
COMMENT ON COLUMN final.participation.duration_months IS
    '개월 수. 날짜가 있으면 트리거가 계산(다 채운 개월 + 15일 이상 남으면 올림, 최소 1, 참여 중이면 오늘까지). 날짜 없으면 원천의 N개월';
COMMENT ON COLUMN final.participation_segment.duration_months IS
    '개월 수. 날짜가 있으면 트리거가 계산(다 채운 개월 + 15일 이상 남으면 올림, 최소 1, 참여 중이면 오늘까지). 날짜 없으면 원천의 N개월';

-- 테스트 전용 DB 판별 표식 (공용·개발·로컬 일반 DB 오삭제 방지)
CREATE SCHEMA IF NOT EXISTS jeve_test;
CREATE TABLE IF NOT EXISTS jeve_test.fixture_ready (id integer PRIMARY KEY);

-- ==================== V9__as_of_date_setting.sql ====================

-- V9: 참여 중 개월 수의 기준일을 jeve-jev와 맞춤 (#139)
-- V8은 트리거와 work.refresh_planned_durations()가 실제 오늘(서울)을 써서, JEVE_AS_OF(jeve-jev #65)로 고정한 jev 판정과 날마다 벌어짐
-- 테이블을 새로 만들지 않고 접속 설정값 jeve.as_of로 받음 (ERD 변경 없음)
--   - server: APP_AS_OF → Hikari connection-init-sql (SET jeve.as_of)
--   - jeve-jev: JEVE_AS_OF → 접속 옵션 (-c jeve.as_of=...)
--   - 값이 없거나 비면 오늘(서울). psql로 직접 고친 줄은 오늘 기준이고, 다음 refresh 때 앱 기준일로 다시 맞춰짐
-- 형식은 PostgreSQL date가 읽는 값(20261201, 2026-12-01)

-- 기준일. 설정값이 없거나 비면 오늘(서울)
CREATE OR REPLACE FUNCTION work.as_of_date()
    RETURNS date
    LANGUAGE sql
    STABLE
AS $$
    SELECT coalesce(nullif(current_setting('jeve.as_of', true), '')::date,
                    (now() AT TIME ZONE 'Asia/Seoul')::date)
$$;

CREATE OR REPLACE FUNCTION work.fill_duration_months()
    RETURNS trigger
    LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.period_start IS NOT NULL AND NEW.period_end IS NOT NULL THEN
        NEW.duration_months := work.period_months(NEW.period_start, NEW.period_end, NEW.period_end_type,
                                                  work.as_of_date());
    END IF;
    RETURN NEW;
END
$$;

-- 참여 중 줄을 기준일로 다시 셈. 값이 바뀐 줄 수를 돌려줌 (server가 매일, 시작할 때 부름)
CREATE OR REPLACE FUNCTION work.refresh_planned_durations()
    RETURNS integer
    LANGUAGE plpgsql
AS $$
DECLARE
    today date := work.as_of_date();
    changed integer := 0;
    n integer;
BEGIN
    UPDATE work.career
       SET duration_months = work.period_months(period_start, period_end, period_end_type, today)
     WHERE period_end_type = 'planned' AND period_start IS NOT NULL AND period_end IS NOT NULL
       AND duration_months IS DISTINCT FROM work.period_months(period_start, period_end, period_end_type, today);
    GET DIAGNOSTICS n = ROW_COUNT;
    changed := changed + n;

    UPDATE final.participation
       SET duration_months = work.period_months(period_start, period_end, period_end_type, today)
     WHERE period_end_type = 'planned' AND period_start IS NOT NULL AND period_end IS NOT NULL
       AND duration_months IS DISTINCT FROM work.period_months(period_start, period_end, period_end_type, today);
    GET DIAGNOSTICS n = ROW_COUNT;
    changed := changed + n;

    UPDATE final.participation_segment
       SET duration_months = work.period_months(period_start, period_end, period_end_type, today)
     WHERE period_end_type = 'planned' AND period_start IS NOT NULL AND period_end IS NOT NULL
       AND duration_months IS DISTINCT FROM work.period_months(period_start, period_end, period_end_type, today);
    GET DIAGNOSTICS n = ROW_COUNT;
    changed := changed + n;

    RETURN changed;
END
$$;

-- 기존 참여 중 줄을 기준일로 맞춤 (Flyway도 같은 Hikari 접속이라 APP_AS_OF를 씀)
SELECT work.refresh_planned_durations();

-- V11: 인물 상세용 비정규화 프로필 및 AI 3줄 요약
CREATE TABLE IF NOT EXISTS final.person_profile (
    person_id                varchar(10)  PRIMARY KEY REFERENCES identity.person(person_id),
    career_started_on       date,
    joined_company_on       date,
    has_source_profile      boolean      NOT NULL DEFAULT false,
    certifications           jsonb        NOT NULL DEFAULT '[]'::jsonb,
    expert_activities        text,
    awards                   text,
    summary                  text,
    summary_source_hash      varchar(64),
    summary_model            varchar(60),
    summary_prompt_version   varchar(30),
    summary_generated_at     timestamptz,
    summary_status           varchar(20)  NOT NULL DEFAULT 'pending'
                             CHECK (summary_status IN ('pending', 'processing', 'done', 'failed')),
    summary_attempt_count    int          NOT NULL DEFAULT 0,
    summary_lease_expires_at timestamptz,
    summary_last_error       text,
    updated_at               timestamptz  NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_person_profile_summary_pending
    ON final.person_profile (summary_status, summary_lease_expires_at)
    WHERE summary_status IN ('pending', 'processing');
