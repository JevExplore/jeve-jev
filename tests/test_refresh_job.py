"""ops.refresh_job(RULE_CHANGE) 소비 및 재판정 워커 통합 테스트 (#60)."""

import unittest

from tests.test_fastapi_flow import (
    FIRST_ROW,
    PERSON_ID,
    PG_READY,
    PROFILE_PATH,
    SECOND_ROW,
    TEST_PERSONS,
    _reset_test_state,
    _seed_test_masters,
    ask_jev,
    profile,
)

if PG_READY:
    from fastapi.testclient import TestClient

    from app.db import Database, dsn_from_env
    from app.main import create_app
    from app.rds_resources import load_resources_from_rds
    from app.services.refresh import MAX_ATTEMPTS, process_next_refresh_job
    from app.workers import process_next
    from tests.test_jev_loop_project_row import RESOURCES


def _cleanup_refresh(conn):
    conn.execute("DELETE FROM ops.refresh_target WHERE row_id LIKE 'V999%%'")
    conn.execute(
        """DELETE FROM ops.refresh_job
            WHERE trigger_type = 'RULE_CHANGE'
              AND (rule_id IS NULL OR rule_id IN (
                  SELECT rule_id FROM dictionary.rule_version WHERE origin <> 'baseline'
              ))"""
    )
    conn.execute("DELETE FROM final.person_tech WHERE person_id = ANY(%s)", (list(TEST_PERSONS),))
    _reset_test_state(conn)


@unittest.skipUnless(PG_READY, "API 의존성(psycopg/fastapi/httpx)과 로컬 PostgreSQL이 필요합니다.")
class RefreshJobFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = Database(dsn_from_env(), min_size=1, max_size=4)
        cls.db.initialize()
        with cls.db.transaction() as conn:
            _seed_test_masters(conn)

    @classmethod
    def tearDownClass(cls):
        with cls.db.transaction() as conn:
            _cleanup_refresh(conn)
        cls.db.close()

    def setUp(self):
        with self.db.transaction() as conn:
            _cleanup_refresh(conn)
        client = TestClient(create_app(db=self.db, get_resources=lambda: RESOURCES))
        self.client = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)

    def _insert_alias_and_refresh_job(self, entity_type, col, alias_key, alias_text, target_id, *, rule_id=None, revision=1, status="active"):
        with self.db.transaction() as conn:
            if rule_id is None:
                rule_id = conn.execute("INSERT INTO dictionary.rule DEFAULT VALUES RETURNING rule_id").fetchone()["rule_id"]
            conn.execute(
                f"""INSERT INTO dictionary.rule_version
                      (rule_id, revision, entity_type, alias_key, alias_text, {col}, origin, status)
                    VALUES (%s, %s, %s, %s, %s, %s, 'user2', %s)""",
                (rule_id, revision, entity_type, alias_key, alias_text, target_id, status),
            )
            job_id = conn.execute(
                """INSERT INTO ops.refresh_job (trigger_type, rule_id, status)
                   VALUES ('RULE_CHANGE', %s, 'pending')
                   RETURNING job_id""",
                (rule_id,),
            ).fetchone()["job_id"]
        return rule_id, job_id

    def test_alias_add_and_deactivate_refresh_requeues_only_affected_rows(self):
        pending_row = dict(FIRST_ROW, row_id="V9999-001", tech="오라클DB")
        unrelated_row = dict(SECOND_ROW, row_id="V9999-002", tech="Java")
        self.assertEqual(self.client.put(PROFILE_PATH, json=profile(pending_row, unrelated_row)).status_code, 202)

        rds_resources = load_resources_from_rds(self.db)
        self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))
        self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))

        # 초기 상태: V9999-001은 tech 검토 대기, V9999-002는 자동 확정
        open_cards = self.client.get("/reviews").json()
        self.assertEqual([(c["row_id"], c["branch"]) for c in open_cards], [("V9999-001", "tech")])

        # 1) 관리자가 별칭 '오라클DB' -> S0070 추가 + ops.refresh_job(RULE_CHANGE) 적재
        rule_id, add_job_id = self._insert_alias_and_refresh_job(
            "tech", "tech_id", "오라클db", "오라클DB", "S0070", status="active"
        )
        self.assertTrue(process_next_refresh_job(self.db))
        self.assertFalse(process_next_refresh_job(self.db))

        with self.db.transaction(write=False) as conn:
            job_status = conn.execute("SELECT status FROM ops.refresh_job WHERE job_id = %s", (add_job_id,)).fetchone()["status"]
            targets = conn.execute("SELECT row_id, status FROM ops.refresh_target WHERE job_id = %s", (add_job_id,)).fetchall()
            revs = {
                r["row_id"]: r["revision"]
                for r in conn.execute(
                    "SELECT row_id, revision FROM jev_api.source_rows WHERE active = TRUE AND person_id = %s",
                    (PERSON_ID,),
                ).fetchall()
            }
        self.assertEqual(job_status, "done")
        self.assertEqual([(t["row_id"], t["status"]) for t in targets], [("V9999-001", "queued")])
        self.assertEqual(revs, {"V9999-001": 2, "V9999-002": 1})

        # 재큐잉된 V9999-001만 워커가 재판정 -> 최신 RDS 사전으로 자동 확정됨
        self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))
        self.assertFalse(process_next(self.db, rds_resources, ask_jev, "20261201"))
        self.assertEqual(self.client.get("/reviews").json(), [])
        with self.db.transaction(write=False) as conn:
            seg_techs = [
                r["tech_id"]
                for r in conn.execute("SELECT tech_id FROM final.segment_tech WHERE row_id = 'V9999-001'").fetchall()
            ]
        self.assertEqual(seg_techs, ["S0070"])

        # 2) 관리자가 '오라클DB' 별칭 비활성화 + ops.refresh_job(RULE_CHANGE) 적재
        _, deact_job_id = self._insert_alias_and_refresh_job(
            "tech", "tech_id", "오라클db", "오라클DB", "S0070", rule_id=rule_id, revision=2, status="inactive"
        )
        self.assertTrue(process_next_refresh_job(self.db))
        self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))

        with self.db.transaction(write=False) as conn:
            deact_status = conn.execute("SELECT status FROM ops.refresh_job WHERE job_id = %s", (deact_job_id,)).fetchone()["status"]
        self.assertEqual(deact_status, "done")
        reopened = self.client.get("/reviews").json()
        self.assertEqual([(c["row_id"], c["branch"]) for c in reopened], [("V9999-001", "tech")])

    def test_expired_lease_recovery_and_max_attempts_marks_failed(self):
        with self.db.transaction() as conn:
            rule_id = conn.execute("INSERT INTO dictionary.rule DEFAULT VALUES RETURNING rule_id").fetchone()["rule_id"]
            conn.execute(
                """INSERT INTO dictionary.rule_version
                     (rule_id, revision, entity_type, alias_key, alias_text, tech_id, origin, status)
                   VALUES (%s, 1, 'tech', 'missingalias', 'MissingAlias', 'S0070', 'user2', 'active')""",
                (rule_id,),
            )
            expired_id = conn.execute(
                """INSERT INTO ops.refresh_job (trigger_type, rule_id, status, attempt_count, lease_expires_at)
                   VALUES ('RULE_CHANGE', %s, 'running', 1, now() - interval '1 minute')
                   RETURNING job_id""",
                (rule_id,),
            ).fetchone()["job_id"]
            exhausted_id = conn.execute(
                """INSERT INTO ops.refresh_job (trigger_type, rule_id, status, attempt_count, lease_expires_at)
                   VALUES ('RULE_CHANGE', %s, 'running', %s, now() - interval '1 minute')
                   RETURNING job_id""",
                (rule_id, MAX_ATTEMPTS),
            ).fetchone()["job_id"]

        # 만료된 running 작업 복구 처리
        self.assertTrue(process_next_refresh_job(self.db))
        # 최대 시도 횟수 초과 작업은 failed로 전환 후 종료
        self.assertFalse(process_next_refresh_job(self.db))

        with self.db.transaction(write=False) as conn:
            s_expired = conn.execute("SELECT status, attempt_count FROM ops.refresh_job WHERE job_id = %s", (expired_id,)).fetchone()
            s_exhausted = conn.execute("SELECT status FROM ops.refresh_job WHERE job_id = %s", (exhausted_id,)).fetchone()
        self.assertEqual((s_expired["status"], s_expired["attempt_count"]), ("done", 2))
        self.assertEqual(s_exhausted["status"], "failed")
