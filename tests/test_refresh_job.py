"""ops.refresh_job(RULE_CHANGE) 소비 및 재판정 워커 통합 테스트 (#60)."""

import os
import unittest
from unittest.mock import patch

from tests.test_fastapi_flow import (
    FIRST_ROW,
    PERSON_ID,
    PG_READY,
    PROFILE_PATH,
    SECOND_ROW,
    TEST_DSN,
    TEST_PERSONS,
    _reset_test_state,
    _seed_test_masters,
    ask_jev,
    profile,
)

if PG_READY:
    from fastapi.testclient import TestClient

    from app.db import Database
    from app.main import create_app
    from app.rds_resources import load_resources_from_rds
    from app.services.refresh import (
        MAX_ATTEMPTS,
        _issue_matches_alias,
        _raw_matches_alias,
        _requeue_person_rows,
        process_next_refresh_job,
    )
    from app.workers import process_next
    from jev_loop.data import lookup_key
    from tests.test_jev_loop_project_row import RESOURCES


def _cleanup_test_refresh_rows(conn, rule_ids=(), job_ids=()):
    conn.execute("DELETE FROM ops.refresh_target WHERE row_id LIKE 'V999%%'")
    if job_ids:
        conn.execute("DELETE FROM ops.refresh_target WHERE job_id = ANY(%s)", (list(job_ids),))
        conn.execute("DELETE FROM ops.refresh_job WHERE job_id = ANY(%s)", (list(job_ids),))
    if rule_ids:
        conn.execute("DELETE FROM ops.refresh_job WHERE rule_id = ANY(%s)", (list(rule_ids),))
    conn.execute("DELETE FROM final.person_tech WHERE person_id = ANY(%s)", (list(TEST_PERSONS),))
    _reset_test_state(conn)


@unittest.skipUnless(PG_READY, "API 의존성과 JEVE_TEST_DATABASE_URL(테스트 전용 스키마 적용 PostgreSQL)이 필요합니다.")
class RefreshJobFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = Database(TEST_DSN, min_size=1, max_size=4)
        cls.db.initialize()
        with cls.db.transaction() as conn:
            _seed_test_masters(conn)

    @classmethod
    def tearDownClass(cls):
        with cls.db.transaction() as conn:
            _cleanup_test_refresh_rows(conn)
        cls.db.close()

    def setUp(self):
        env_patch = patch.dict(os.environ, {"JEVE_API_MODE": "demo", "INTERNAL_API_TOKEN": ""})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self._created_rule_ids = []
        self._created_job_ids = []
        with self.db.transaction() as conn:
            _cleanup_test_refresh_rows(conn)
        client = TestClient(create_app(db=self.db, get_resources=lambda: RESOURCES))
        self.client = client.__enter__()
        self.addCleanup(self._cleanup_created)
        self.addCleanup(client.__exit__, None, None, None)

    def _cleanup_created(self):
        with self.db.transaction() as conn:
            _cleanup_test_refresh_rows(conn, self._created_rule_ids, self._created_job_ids)

    def _insert_alias_and_refresh_job(
        self, entity_type, col, alias_key, alias_text, target_id, *, rule_id=None, revision=1, status="active"
    ):
        with self.db.transaction() as conn:
            if rule_id is None:
                rule_id = conn.execute("INSERT INTO dictionary.rule DEFAULT VALUES RETURNING rule_id").fetchone()["rule_id"]
                self._created_rule_ids.append(rule_id)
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
            self._created_job_ids.append(job_id)
        return rule_id, job_id

    def test_alias_matches_only_what_normalizer_looks_up(self):
        """정규화기가 사전을 조회하는 표기(칸 전체, 구분자가 ', ' '/ ' ';'뿐인 조각)만 맞춘다."""
        self.assertTrue(_raw_matches_alias({"tech": "Java, Oracle"}, "tech", "oracle"))
        self.assertTrue(_raw_matches_alias({"tech": "CI/CD/ Oracle"}, "tech", "ci/cd/ oracle"))
        self.assertFalse(_raw_matches_alias({"tech": "Java, Spring"}, "tech", "oracle"))
        # 붙은 '/'가 있으면 원문 전체를 한 번에 판정해서 조각 별칭은 조회되지 않음
        self.assertFalse(_raw_matches_alias({"tech": "CI/CD; 오라클DB"}, "tech", "cd"))
        self.assertFalse(_raw_matches_alias({"tech": "CI/CD/ Oracle"}, "tech", "oracle"))
        self.assertTrue(_raw_matches_alias({"client": "뉴테크"}, "client", "뉴테크"))

    def test_client_alias_matches_raw_client_only(self):
        """고객사 사전은 원문 고객사 칸 전체로만 조회된다. 이슈 표기(CLIENT_BLANK의 프로젝트명 등)와 HTML 풀기는 보지 않는다."""
        blank = {"branches": {"client_project": {"issues": [
            {"field": "client", "reason": "CLIENT_BLANK", "target": "뉴테크"}]}}}
        self.assertFalse(_issue_matches_alias(blank, "client", "client_project", "뉴테크"))
        self.assertFalse(_raw_matches_alias({"client": "", "project_name": "뉴테크"}, "client", "뉴테크"))
        self.assertTrue(_raw_matches_alias({"client": "회사 &amp; 파트너스"}, "client", lookup_key("회사 &amp; 파트너스")))
        self.assertFalse(_raw_matches_alias({"client": "회사 &amp; 파트너스"}, "client", lookup_key("회사 & 파트너스")))
        # 기술·역할은 이슈 표기도 후보로 봄
        tech = {"branches": {"tech": {"issues": [{"target": "오라클DB"}]}}}
        self.assertTrue(_issue_matches_alias(tech, "tech", "tech", "오라클db"))

    def test_alias_add_and_deactivate_refresh_requeues_only_affected_rows(self):
        pending_row = dict(FIRST_ROW, row_id="V9999-001", tech="오라클DB")
        unrelated_row = dict(SECOND_ROW, row_id="V9999-002", tech="Java")
        self.assertEqual(self.client.put(PROFILE_PATH, json=profile(pending_row, unrelated_row)).status_code, 202)

        rds_resources = load_resources_from_rds(self.db)
        self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))
        self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))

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

        # 재큐잉된 V9999-001만 워커가 재판정 -> 최신 RDS 사전으로 자동 확정되고 refresh_target도 done으로 전이됨
        self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))
        self.assertFalse(process_next(self.db, rds_resources, ask_jev, "20261201"))
        self.assertEqual(self.client.get("/reviews").json(), [])
        with self.db.transaction(write=False) as conn:
            seg_techs = [
                r["tech_id"]
                for r in conn.execute("SELECT tech_id FROM final.segment_tech WHERE row_id = 'V9999-001'").fetchall()
            ]
            target_after = conn.execute(
                "SELECT status FROM ops.refresh_target WHERE job_id = %s AND row_id = 'V9999-001'",
                (add_job_id,),
            ).fetchone()["status"]
        self.assertEqual(seg_techs, ["S0070"])
        self.assertEqual(target_after, "done")

        # 2) 관리자가 '오라클DB' 별칭 비활성화 + ops.refresh_job(RULE_CHANGE) 적재
        _, deact_job_id = self._insert_alias_and_refresh_job(
            "tech", "tech_id", "오라클db", "오라클DB", "S0070", rule_id=rule_id, revision=2, status="inactive"
        )
        self.assertTrue(process_next_refresh_job(self.db))
        self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))

        with self.db.transaction(write=False) as conn:
            deact_status = conn.execute("SELECT status FROM ops.refresh_job WHERE job_id = %s", (deact_job_id,)).fetchone()["status"]
            deact_target = conn.execute(
                "SELECT status FROM ops.refresh_target WHERE job_id = %s AND row_id = 'V9999-001'",
                (deact_job_id,),
            ).fetchone()["status"]
        self.assertEqual(deact_status, "done")
        self.assertEqual(deact_target, "done")
        reopened = self.client.get("/reviews").json()
        self.assertEqual([(c["row_id"], c["branch"]) for c in reopened], [("V9999-001", "tech")])

    def test_stale_attempt_cannot_mutate_rows_and_transient_error_backs_off(self):
        row = dict(FIRST_ROW, row_id="V9999-001", tech="오라클DB")
        self.assertEqual(self.client.put(PROFILE_PATH, json=profile(row)).status_code, 202)
        rds_resources = load_resources_from_rds(self.db)
        self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))

        _, job_id = self._insert_alias_and_refresh_job("tech", "tech_id", "오라클db", "오라클DB", "S0070")

        # 1) 일시 오류 시 백오프 lease를 걸어 즉시 재선점(루프 3회 소진)을 막는다
        with patch("app.services.refresh._requeue_person_rows", side_effect=RuntimeError("transient")):
            self.assertTrue(process_next_refresh_job(self.db, retry_backoff_seconds=60))
        with self.db.transaction(write=False) as conn:
            job_row = conn.execute(
                "SELECT status, attempt_count, lease_expires_at > now() AS future_lease FROM ops.refresh_job WHERE job_id = %s",
                (job_id,),
            ).fetchone()
        self.assertEqual(job_row["status"], "running")
        self.assertEqual(job_row["attempt_count"], 1)
        self.assertTrue(job_row["future_lease"])
        # 백오프 중에는 다시 선점되지 않음
        self.assertFalse(process_next_refresh_job(self.db))

        # 2) 소유권 상실(attempt_count 불일치) 워커는 행을 수정하지 않음
        with self.db.transaction() as conn:
            queued, owned = _requeue_person_rows(
                conn,
                job_id=job_id,
                attempt_count=99,
                person_id=PERSON_ID,
                candidate_revisions={"V9999-001": 1},
            )
        self.assertEqual((queued, owned), (0, False))

    def test_expired_lease_recovery_and_max_attempts_marks_failed(self):
        with self.db.transaction() as conn:
            rule_id = conn.execute("INSERT INTO dictionary.rule DEFAULT VALUES RETURNING rule_id").fetchone()["rule_id"]
            self._created_rule_ids.append(rule_id)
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
            self._created_job_ids.extend([expired_id, exhausted_id])

        # 만료된 running 작업 복구 처리 (최대 시도 초과 작업이 앞에 있어도 failed 처리 후 이어서 처리)
        self.assertTrue(process_next_refresh_job(self.db))
        self.assertFalse(process_next_refresh_job(self.db))

        with self.db.transaction(write=False) as conn:
            s_expired = conn.execute("SELECT status, attempt_count FROM ops.refresh_job WHERE job_id = %s", (expired_id,)).fetchone()
            s_exhausted = conn.execute("SELECT status FROM ops.refresh_job WHERE job_id = %s", (exhausted_id,)).fetchone()
        self.assertEqual((s_expired["status"], s_expired["attempt_count"]), ("done", 2))
        self.assertEqual(s_exhausted["status"], "failed")

    def test_review_approve_with_register_alias_requeues_only_open_cards_with_same_alias(self):
        row_a = dict(FIRST_ROW, row_id="V9999-001", tech="오라클DB")
        row_b = dict(FIRST_ROW, row_id="V9999-002", tech="오라클DB")
        row_resolved = dict(FIRST_ROW, row_id="V9999-003", tech="오라클DB")
        row_other = dict(SECOND_ROW, row_id="V9999-004", tech="Java")
        self.assertEqual(
            self.client.put(PROFILE_PATH, json=profile(row_a, row_b, row_resolved, row_other)).status_code,
            202,
        )

        rds_resources = load_resources_from_rds(self.db)
        for _ in range(4):
            self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))

        open_cards = {c["row_id"]: c for c in self.client.get("/reviews").json()}
        self.assertEqual(set(open_cards.keys()), {"V9999-001", "V9999-002", "V9999-003"})

        # row_resolved는 사전 등록 없이 먼저 승인해 둠
        r_pre = self.client.post(
            f"/reviews/{open_cards['V9999-003']['task_id']}/decision",
            json={
                "action": "approve",
                "actor": "admin1",
                "decision_revision": open_cards["V9999-003"]["decision_revision"],
                "item_ids": ["S0070"],
                "register_alias": False,
            },
        )
        self.assertEqual(r_pre.status_code, 200)

        # row_a를 승인 + 별칭 등록 → 같은 표기의 열린 카드(row_b)만 재판정 대상이 되어야 함
        r_approve = self.client.post(
            f"/reviews/{open_cards['V9999-001']['task_id']}/decision",
            json={
                "action": "approve",
                "actor": "admin1",
                "decision_revision": open_cards["V9999-001"]["decision_revision"],
                "item_ids": ["S0070"],
                "register_alias": True,
            },
        )
        self.assertEqual(r_approve.status_code, 200)

        self.assertTrue(process_next_refresh_job(self.db))
        self.assertFalse(process_next_refresh_job(self.db))

        with self.db.transaction(write=False) as conn:
            revs = {
                r["row_id"]: r["revision"]
                for r in conn.execute(
                    "SELECT row_id, revision FROM jev_api.source_rows WHERE active = TRUE AND row_id LIKE 'V9999-%%'"
                ).fetchall()
            }
        self.assertEqual(
            revs,
            {"V9999-001": 1, "V9999-002": 2, "V9999-003": 1, "V9999-004": 1},
        )

        # 재큐잉된 row_b를 새 사전으로 처리하면 열린 카드 0건
        self.assertTrue(process_next(self.db, load_resources_from_rds(self.db), ask_jev, "20261201"))
        self.assertEqual(self.client.get("/reviews").json(), [])

    def test_open_cards_only_requeue_skips_card_approved_after_selection(self):
        """후보 선정 뒤 _requeue_person_rows 실행 전에 수동 승인된 카드는 잠금 아래에서 재확인해 건너뛴다."""
        row_a = dict(FIRST_ROW, row_id="V9999-001", tech="오라클DB")
        self.assertEqual(self.client.put(PROFILE_PATH, json=profile(row_a)).status_code, 202)
        self.assertTrue(process_next(self.db, load_resources_from_rds(self.db), ask_jev, "20261201"))
        card = self.client.get("/reviews").json()[0]

        # 후보 선정 이후 검토자가 먼저 승인
        r = self.client.post(
            f"/reviews/{card['task_id']}/decision",
            json={
                "action": "approve",
                "actor": "admin1",
                "decision_revision": card["decision_revision"],
                "item_ids": ["S0070"],
                "register_alias": False,
            },
        )
        self.assertEqual(r.status_code, 200)

        _, job_id = self._insert_alias_and_refresh_job("tech", "tech_id", "오라클db", "오라클DB", "S0070")
        with self.db.transaction() as conn:
            conn.execute("UPDATE ops.refresh_job SET status = 'running', attempt_count = 1 WHERE job_id = %s", (job_id,))
            queued, owned = _requeue_person_rows(
                conn,
                job_id=job_id,
                attempt_count=1,
                person_id=PERSON_ID,
                candidate_revisions={"V9999-001": 1},
                open_cards_only=True,
                branch="tech",
            )
        self.assertEqual((queued, owned), (0, True))

    def test_whole_field_role_alias_skips_card_with_other_confirmed_role(self):
        """역할 칸 전체('PM, 개발')를 단일 코드(R0003)로 등록해도 PM이 확정된 열린 카드는 건너뛴다 (기술과 같은 규칙)."""
        row_a = dict(FIRST_ROW, row_id="V9999-001", role="PM, 개발")
        row_b = dict(FIRST_ROW, row_id="V9999-002", role="PM, 개발")
        self.assertEqual(self.client.put(PROFILE_PATH, json=profile(row_a, row_b)).status_code, 202)
        rds_resources = load_resources_from_rds(self.db)
        self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))
        self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))

        open_roles = {c["row_id"]: c for c in self.client.get("/reviews").json() if c["branch"] == "role"}
        confirmed_ids = [item["id"] for item in open_roles["V9999-001"]["card"]["confirmed"]]
        self.assertIn("R0001", confirmed_ids)

        r = self.client.post(
            f"/reviews/{open_roles['V9999-001']['task_id']}/decision",
            json={
                "action": "approve",
                "actor": "admin1",
                "decision_revision": open_roles["V9999-001"]["decision_revision"],
                "item_ids": [*confirmed_ids, "R0003"],
                "register_alias": True,
                "aliases": [{"text": "PM, 개발", "item_id": "R0003"}],
            },
        )
        self.assertEqual(r.status_code, 200)
        while process_next_refresh_job(self.db):
            pass

        with self.db.transaction(write=False) as conn:
            rev_b = conn.execute(
                "SELECT revision FROM jev_api.source_rows WHERE row_id = 'V9999-002' AND active = TRUE"
            ).fetchone()["revision"]
        self.assertEqual(rev_b, 1)

    def test_whole_field_tech_alias_skips_card_with_other_confirmed_tech(self):
        """기술 칸 전체('Java, 오라클DB')를 단일 코드(S0070)로 등록해도 Java가 확정된 열린 카드는 건너뛴다."""
        row_a = dict(FIRST_ROW, row_id="V9999-001", tech="Java, 오라클DB")
        row_b = dict(FIRST_ROW, row_id="V9999-002", tech="Java, 오라클DB")
        self.assertEqual(self.client.put(PROFILE_PATH, json=profile(row_a, row_b)).status_code, 202)
        rds_resources = load_resources_from_rds(self.db)
        self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))
        self.assertTrue(process_next(self.db, rds_resources, ask_jev, "20261201"))

        open_cards = {c["row_id"]: c for c in self.client.get("/reviews").json()}
        confirmed_ids = [item["id"] for item in open_cards["V9999-001"]["card"]["confirmed"]]
        self.assertTrue(confirmed_ids)

        # 칸 전체 표기("Java, 오라클DB")를 S0070 별칭으로 등록
        r = self.client.post(
            f"/reviews/{open_cards['V9999-001']['task_id']}/decision",
            json={
                "action": "approve",
                "actor": "admin1",
                "decision_revision": open_cards["V9999-001"]["decision_revision"],
                "item_ids": [*confirmed_ids, "S0070"],
                "register_alias": True,
                "aliases": [
                    {"text": "Java, 오라클DB", "item_id": "S0070"},
                    {"text": "오라클DB", "item_id": "S0070"},
                ],
            },
        )
        self.assertEqual(r.status_code, 200)
        # 같은 승인으로 만든 작업을 모두 처리. 조각 표기 작업도 칸 전체 별칭이 있는 카드를 재큐잉하지 않아야 함
        self.assertTrue(process_next_refresh_job(self.db))
        while process_next_refresh_job(self.db):
            pass

        with self.db.transaction(write=False) as conn:
            rev_b = conn.execute(
                "SELECT revision FROM jev_api.source_rows WHERE row_id = 'V9999-002' AND active = TRUE"
            ).fetchone()["revision"]
        self.assertEqual(rev_b, 1)


