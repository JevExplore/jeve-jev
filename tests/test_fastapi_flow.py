"""API와 기존 정규화 엔진의 경계에서 상태 변경을 검사한다 (PostgreSQL RDS 통합)."""
import datetime
import io
import json
import os
import unittest
from importlib.util import find_spec
from unittest.mock import Mock, patch

from jev_loop.run import quiet_dry_run
from tests.test_jev_loop_project_row import RESOURCES, ROW

if find_spec("fastapi") and find_spec("botocore") and find_spec("psycopg") and (find_spec("httpx") or find_spec("httpx2")):
    from botocore.exceptions import ClientError
    from fastapi.testclient import TestClient

    from app.db import Database, dsn_from_env
    from app.main import create_app
    from app.rds_resources import load_resources_from_rds
    from app.s3_source import poll_sqs
    from app.services.master_refresh import claim_master_jobs, enqueue_master_refresh_jobs, process_next_master_refresh
    from app.services.normalization import ingest_profile
    from app.services.profile_summary import (
        MAX_SUMMARY_ATTEMPTS,
        build_summary_input,
        process_next_profile_summary,
        sync_person_profile_from_db,
    )
    from app.services.publication import rebuild_participations
    from app.workers import (
        WorkerResources,
        api_mode,
        claim_job,
        database_from_env,
        finish_job,
        master_check_interval,
        process_next,
        run_normalizer,
    )
else:
    TestClient = None


TEST_DSN = os.environ.get("JEVE_TEST_DATABASE_URL", "").strip()


def _pg_available():
    if not TestClient or not TEST_DSN:
        return False
    db = Database(TEST_DSN, min_size=1, max_size=2)
    try:
        with db.transaction(write=False) as conn:
            row = conn.execute(
                """SELECT current_database() = 'jeve_test'
                          AND to_regclass('jeve_test.fixture_ready') IS NOT NULL AS ready"""
            ).fetchone()
            return bool(row and row["ready"])
    except Exception:
        return False
    finally:
        db.close()


PG_READY = _pg_available()
PERSON_ID = "V9999"
TEST_PERSONS = ("V9999", "V9998")
FIRST_ROW = dict(ROW, role="PM", tech="Java")
SECOND_ROW = dict(FIRST_ROW, row_id="V9999-002", period="20240701 - 20240831")
PROFILE_PATH = "/normalization/profiles/" + PERSON_ID
PARTICIPATIONS_PATH = f"/normalization/people/{PERSON_ID}/participations"
SUMMARY_AWARD = "- 2023년 올해의 PL (2023-11-06 / 사내)"


def profile(*rows):
    return {"person_id": PERSON_ID, "ax_start_year": "20200101", "project": list(rows)}


def ask_jev(state, questions):
    if "project" in questions:
        option = "P1 SKT 상담 AI 도입"
        return {"project": {"choice": option, "probabilities": {option: 0.9}}}
    return quiet_dry_run(state, questions)


def _seed_test_masters(conn):
    conn.execute(
        """INSERT INTO master.domain (domain_id, name) VALUES
             ('D1', '통신'), ('D2', '반도체'), ('D9', '지주')
           ON CONFLICT (domain_id) DO NOTHING"""
    )
    conn.execute(
        """INSERT INTO master.client (client_id, name, display_name, abbr, domain_id) VALUES
             ('C1', 'SK텔레콤', 'SK텔레콤', 'SKT', 'D1'),
             ('C2', 'SK하이닉스', 'SK하이닉스', NULL, 'D2'),
             ('C9', 'SK', 'SK(주)', NULL, 'D9')
           ON CONFLICT (client_id) DO NOTHING"""
    )
    conn.execute(
        """INSERT INTO master.program (program_id, name, client_id, type) VALUES
             ('B1', 'SKT 상담 AI 프로그램', 'C1', '일반')
           ON CONFLICT (program_id) DO NOTHING"""
    )
    conn.execute(
        """INSERT INTO master.project (project_id, name, client_id, domain_id, program_id, contract_start, contract_end) VALUES
             ('P1', 'SKT 상담 AI 도입', 'C1', 'D1', 'B1', '2024-01-01', '2024-12-31'),
             ('P2', 'SKT 망 고도화', 'C1', 'D1', NULL, '2024-03-01', '2024-09-30'),
             ('P3', '하이닉스 MES 구축', 'C2', 'D2', NULL, '2024-01-01', '2024-12-31'),
             ('P9', 'SK(주) 통신 플랫폼 운영', 'C9', 'D1', NULL, '2024-01-01', '2024-12-31')
           ON CONFLICT (project_id) DO NOTHING"""
    )
    conn.execute(
        """INSERT INTO master.tech (tech_id, name, category) VALUES
             ('S0041', 'Java', '언어'),
             ('S0070', 'Oracle', 'DB')
           ON CONFLICT (tech_id) DO NOTHING"""
    )
    conn.execute(
        """INSERT INTO master.role (role_id, name, role_group, full_name, ko_name) VALUES
             ('R0001', 'PM', 'MGMT', 'Project Manager', '프로젝트 관리자'),
             ('R0003', '개발자', 'DEV', 'Developer', '개발자')
           ON CONFLICT (role_id) DO NOTHING"""
    )
    conn.execute(
        """INSERT INTO dictionary.catalog (catalog_id, revision) VALUES (1, 1)
           ON CONFLICT (catalog_id) DO NOTHING"""
    )
    for entity_type, col, alias_key, alias_text, target_id in (
        ("client", "client_id", "skt", "SKT", "C1"),
        ("tech", "tech_id", "java", "Java", "S0041"),
        ("role", "role_id", "pm", "PM", "R0001"),
    ):
        exists = conn.execute(
            "SELECT 1 FROM dictionary.rule_version WHERE entity_type = %s AND alias_key = %s AND origin = 'baseline'",
            (entity_type, alias_key),
        ).fetchone()
        if exists is None:
            rule_id = conn.execute("INSERT INTO dictionary.rule DEFAULT VALUES RETURNING rule_id").fetchone()["rule_id"]
            conn.execute(
                f"""INSERT INTO dictionary.rule_version
                      (rule_id, revision, entity_type, alias_key, alias_text, {col}, origin, status)
                    VALUES (%s, 1, %s, %s, %s, %s, 'baseline', 'active')""",
                (rule_id, entity_type, alias_key, alias_text, target_id),
            )


def _reset_test_state(conn):
    conn.execute(
        """TRUNCATE jev_api.participations, jev_api.decision_log, jev_api.review_tasks,
                    jev_api.row_results, jev_api.row_jobs, jev_api.source_rows, jev_api.profiles
           RESTART IDENTITY CASCADE"""
    )
    conn.execute("DELETE FROM final.segment_role WHERE row_id LIKE 'V999%%'")
    conn.execute("DELETE FROM final.segment_tech WHERE row_id LIKE 'V999%%'")
    conn.execute("DELETE FROM final.participation_segment WHERE row_id LIKE 'V999%%'")
    conn.execute("DELETE FROM final.participation WHERE person_id = ANY(%s)", (list(TEST_PERSONS),))
    conn.execute("DELETE FROM final.person_tech WHERE person_id = ANY(%s)", (list(TEST_PERSONS),))
    conn.execute("DELETE FROM final.approval WHERE row_id LIKE 'V999%%'")
    conn.execute(
        """DELETE FROM ops.refresh_target
           WHERE row_id LIKE 'V999%%'
              OR job_id IN (
                  SELECT j.job_id FROM ops.refresh_job j
                  JOIN dictionary.rule_version v ON v.rule_id = j.rule_id
                  WHERE v.origin <> 'baseline'
              )"""
    )
    conn.execute("DELETE FROM work.career WHERE row_id LIKE 'V999%%'")
    conn.execute('DELETE FROM source."row" WHERE person_id = ANY(%s)', (list(TEST_PERSONS),))
    conn.execute("DELETE FROM ops.outbox WHERE person_id = ANY(%s)", (list(TEST_PERSONS),))
    conn.execute("DELETE FROM final.person_profile WHERE person_id = ANY(%s)", (list(TEST_PERSONS),))
    conn.execute("DELETE FROM identity.person WHERE person_id = ANY(%s)", (list(TEST_PERSONS),))
    conn.execute(
        """DELETE FROM ops.refresh_job
           WHERE rule_id IN (SELECT rule_id FROM dictionary.rule_version WHERE origin <> 'baseline')"""
    )
    conn.execute("DELETE FROM dictionary.rule_version WHERE origin <> 'baseline'")
    conn.execute(
        """DELETE FROM dictionary.rule r
           WHERE NOT EXISTS (SELECT 1 FROM dictionary.rule_version v WHERE v.rule_id = r.rule_id)"""
    )


@unittest.skipUnless(PG_READY, "API 의존성과 JEVE_TEST_DATABASE_URL(테스트 전용 스키마 적용 PostgreSQL)이 필요합니다.")
class FastApiFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = Database(TEST_DSN, min_size=1, max_size=4)
        cls.db.initialize()
        with cls.db.transaction() as conn:
            _seed_test_masters(conn)

    @classmethod
    def tearDownClass(cls):
        with cls.db.transaction() as conn:
            _reset_test_state(conn)
        cls.db.close()

    def setUp(self):
        env_patch = patch.dict(os.environ, {"JEVE_API_MODE": "demo", "INTERNAL_API_TOKEN": ""})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        with self.db.transaction() as conn:
            _reset_test_state(conn)
        client = TestClient(create_app(db=self.db, get_resources=lambda: RESOURCES))
        self.client = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)

    def submit(self, *rows):
        response = self.client.put(PROFILE_PATH, json=profile(*rows))
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def process(self):
        self.assertTrue(process_next(self.db, RESOURCES, ask_jev, "20261201"))

    def events(self, after=0):
        """ops.outbox의 참여 이벤트를 쓴 순서대로. event_id는 1부터 매긴 순번이라 after로 그 뒤만 본다 (#66)."""
        with self.db.transaction(write=False) as conn:
            rows = conn.execute(
                """SELECT aggregate_id, event_type, payload FROM ops.outbox
                   WHERE aggregate = 'participation' AND person_id = ANY(%s)
                   ORDER BY created_at, CASE event_type WHEN 'DELETE' THEN 0 ELSE 1 END, aggregate_id""",
                (list(TEST_PERSONS),),
            ).fetchall()
        events = [
            {"event_id": number, "participation_id": row["aggregate_id"], "event_type": row["event_type"],
             "payload": row["payload"]}
            for number, row in enumerate(rows, start=1)
        ]
        return events[after:]

    def participations(self):
        return self.client.get(PARTICIPATIONS_PATH).json()["participations"]

    def decide(self, card, **values):
        return self.client.post(f"/reviews/{card['task_id']}/decision", json={
            "decision_revision": card["decision_revision"], "actor": "reviewer", **values,
        })

    def test_profile_only_update_is_published_and_checks_revision_without_enqueuing_projects(self):
        initial = self.submit(FIRST_ROW)
        updated_profile = dict(profile(FIRST_ROW), certifications=["AWS"], awards="포상")
        update = self.client.put(PROFILE_PATH, json=updated_profile, headers={"If-Match": str(initial["profile_revision"])})
        self.assertEqual(update.status_code, 202, update.text)
        self.assertEqual(update.json()["job_ids"], [])
        self.assertEqual(update.json()["profile_revision"], initial["profile_revision"] + 1)
        stale = self.client.put(PROFILE_PATH, json=profile(FIRST_ROW), headers={"If-Match": str(initial["profile_revision"])})
        self.assertEqual(stale.status_code, 412)
        with self.db.transaction(write=False) as conn:
            detail = conn.execute(
                "SELECT certifications, awards FROM final.person_profile WHERE person_id = %s", (PERSON_ID,),
            ).fetchone()
        self.assertEqual(detail["certifications"][0]["cert_name"], "AWS")
        self.assertEqual(detail["awards"], "포상")

    def test_old_summary_worker_cannot_overwrite_a_reclaimed_lease(self):
        ingest_profile(self.db, dict(profile(), awards=SUMMARY_AWARD))

        def finish_old_input(payload):
            self.assertEqual(payload["awards"], [{"title": "올해의 PL", "year": 2023}])
            ingest_profile(self.db, profile())
            from app.services.profile_summary import _claim_next_summary

            new_work = _claim_next_summary(self.db)
            self.assertEqual(new_work["person_id"], PERSON_ID)
            with self.db.transaction(write=False) as conn:
                self.assertEqual(conn.execute(
                    "SELECT awards FROM final.person_profile WHERE person_id = %s", (PERSON_ID,),
                ).fetchone()["awards"], None)
            return "이전 요약"

        self.assertTrue(process_next_profile_summary(self.db, call_llm=finish_old_input))
        with self.db.transaction(write=False) as conn:
            saved = conn.execute(
                "SELECT summary, summary_status FROM final.person_profile WHERE person_id = %s", (PERSON_ID,),
            ).fetchone()
        self.assertEqual(saved, {"summary": None, "summary_status": "processing"})

    def test_profile_dates_and_model_input_have_separate_contracts(self):
        ingest_profile(self.db, {
            "person_id": PERSON_ID,
            "start_year": "20180701",
            "project": [],
            "certifications": ["원천 자격명"],
            "expert_activities": "원천 전문활동 문구",
            "awards": SUMMARY_AWARD + "\n  - 원천 포상 설명",
        })
        with self.db.transaction(write=False) as conn:
            dates = conn.execute(
                "SELECT career_started_on, joined_company_on FROM final.person_profile WHERE person_id = %s",
                (PERSON_ID,),
            ).fetchone()
            model_input = build_summary_input(conn, PERSON_ID)
        self.assertEqual(dates, {
            "career_started_on": datetime.date(2018, 7, 1), "joined_company_on": None,
        })
        self.assertEqual(model_input, {
            "project_count": 0, "participations": [], "skills": [],
            "certifications": [{"name": "원천 자격명", "year": None}],
            "awards": [{"title": "올해의 PL", "year": 2023}],
        })

    def test_profile_edits_with_same_summary_evidence_keep_completed_summary(self):
        ingest_profile(self.db, dict(profile(), awards=SUMMARY_AWARD))
        model = Mock(return_value="첫 줄\n둘째 줄\n셋째 줄")
        self.assertTrue(process_next_profile_summary(self.db, call_llm=model))

        edited_awards = SUMMARY_AWARD + "\n  - 수정된 포상 설명"
        ingest_profile(self.db, dict(profile(), start_year="20190101", awards=edited_awards))
        with self.db.transaction() as conn:
            rebuild_participations(conn, PERSON_ID)
            saved = conn.execute(
                "SELECT summary_status, awards, career_started_on FROM final.person_profile WHERE person_id = %s",
                (PERSON_ID,),
            ).fetchone()

        self.assertEqual(saved, {
            "summary_status": "done", "awards": edited_awards, "career_started_on": datetime.date(2019, 1, 1),
        })
        self.assertFalse(process_next_profile_summary(self.db, call_llm=model))
        self.assertEqual(model.call_count, 1)

        newer_award = "- 2024년 우수 프로젝트상 (2024-12-01 / 사내)"
        ingest_profile(self.db, dict(profile(), start_year="20190101", awards=newer_award + "\n" + edited_awards))
        self.assertTrue(process_next_profile_summary(self.db, call_llm=model))
        self.assertEqual(model.call_args.args[0]["awards"], [{"title": "우수 프로젝트상", "year": 2024}])

    def test_backfill_marks_source_availability_only_after_snapshot_is_received(self):
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO identity.person (person_id, person_name, start_year, ax_start_year)
                   VALUES (%s, '테스트 인물', DATE '2000-01-01', DATE '2000-01-01')""",
                (PERSON_ID,),
            )
            sync_person_profile_from_db(conn, PERSON_ID)
            before = conn.execute(
                "SELECT has_source_profile FROM final.person_profile WHERE person_id = %s", (PERSON_ID,),
            ).fetchone()
        self.assertEqual(before, {"has_source_profile": False})

        ingest_profile(self.db, {"person_id": PERSON_ID, "project": []})
        with self.db.transaction(write=False) as conn:
            after = conn.execute(
                "SELECT has_source_profile FROM final.person_profile WHERE person_id = %s", (PERSON_ID,),
            ).fetchone()
        self.assertEqual(after, {"has_source_profile": True})

    def test_profile_summary_worker_does_not_claim_when_final_sync_is_disabled(self):
        ingest_profile(self.db, dict(profile(), awards="포상"))
        model = Mock()
        with patch.dict(os.environ, {"JEVE_SYNC_FINAL_RDS": "false"}):
            self.assertFalse(process_next_profile_summary(self.db, call_llm=model))
        model.assert_not_called()
        with self.db.transaction(write=False) as conn:
            saved = conn.execute(
                "SELECT summary_status, summary_attempt_count FROM final.person_profile WHERE person_id = %s",
                (PERSON_ID,),
            ).fetchone()
        self.assertEqual(saved, {"summary_status": "pending", "summary_attempt_count": 0})

    def test_summary_retry_waits_after_temporary_provider_failure(self):
        ingest_profile(self.db, dict(profile(), awards=SUMMARY_AWARD))
        model = Mock(side_effect=[RuntimeError("OpenAI HTTP 429"), "첫 줄\n둘째 줄\n셋째 줄"])
        self.assertTrue(process_next_profile_summary(self.db, call_llm=model))
        self.assertFalse(process_next_profile_summary(self.db, call_llm=model))
        self.assertEqual(model.call_count, 1)
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE final.person_profile SET updated_at = now() - interval '31 seconds' WHERE person_id = %s",
                (PERSON_ID,),
            )
        self.assertTrue(process_next_profile_summary(self.db, call_llm=model))
        self.assertEqual(model.call_count, 2)

    def test_summary_reuses_identical_input_and_force_recomputes(self):
        ingest_profile(self.db, dict(profile(), awards=SUMMARY_AWARD))
        model = Mock(return_value="첫 줄\n둘째 줄\n셋째 줄")
        self.assertTrue(process_next_profile_summary(self.db, call_llm=model))
        with self.db.transaction() as conn:
            sync_person_profile_from_db(conn, PERSON_ID, mark_summary_pending=True)
        self.assertTrue(process_next_profile_summary(self.db, call_llm=model))
        self.assertEqual(model.call_count, 1)
        with self.db.transaction() as conn:
            sync_person_profile_from_db(conn, PERSON_ID, force_resummarize=True)
        self.assertTrue(process_next_profile_summary(self.db, call_llm=model))
        self.assertEqual(model.call_count, 2)

    def test_summary_input_marks_work_in_the_last_three_years(self):
        """기준일 2026-12-01. 3년 안에 끝난 것과 진행 중인 것만 최근이고, 아직 시작 안 했거나 날짜를 모르면 아니다."""
        ingest_profile(self.db, profile())
        works = [("P1", "2023-01-01", "2023-12-01", "recorded", False), ("P2", "2023-01-01", "2023-12-02", "recorded", True),
                 ("P3", "2026-06-01", "2027-06-30", "planned", True), ("P9", "2027-01-01", "2027-06-30", "planned", False),
                 ("P1", None, None, "recorded", False), ("P9", "2026-01-01", "2026-06-30", "planned", True)]
        with self.db.transaction() as conn:
            conn.execute("SELECT set_config('jeve.as_of', '20261201', true)")
            for i, (project, start, end, kind, _) in enumerate(works):
                conn.execute(
                    """INSERT INTO final.participation (participation_id, person_id, project_id, client_id, domain_id, period_start,
                                                         period_end, duration_months, period_end_type, publish_revision)
                       VALUES (%s, %s, %s, 'C1', 'D1', %s, %s, 5, %s, 1)""",
                    (f"T{i}", PERSON_ID, project, start, end, kind),
                )
            summary_input = build_summary_input(conn, PERSON_ID)
            found = conn.execute("SELECT participation_id FROM final.participation WHERE person_id = %s AND participation_id <> 'T3' "
                                 "ORDER BY period_end DESC NULLS LAST, period_start DESC NULLS LAST, participation_id", (PERSON_ID,)).fetchall()
        recent = {row["participation_id"]: work["recent"] for row, work in zip(found, summary_input["participations"])}
        ongoing = [row["participation_id"] for row, work in zip(found, summary_input["participations"]) if work["ongoing"]]
        self.assertEqual(recent, {f"T{i}": expected for i, (*_, expected) in enumerate(works) if i != 3})
        self.assertEqual(ongoing, ["T2"])  # 예정 종료일이 지난 T5는 끝난 일이다
        self.assertEqual(summary_input["project_count"], 4)  # 같은 프로젝트를 두 번 참여해도 하나, 시작 안 한 것은 뺌

    def _summary(self):
        with self.db.transaction(write=False) as conn:
            return conn.execute(
                """SELECT summary, summary_model, summary_prompt_version, summary_status, summary_source_hash
                     FROM final.person_profile WHERE person_id = %s""",
                (PERSON_ID,),
            ).fetchone()

    def test_rule_summary_without_api_key(self):
        """키가 없으면 규칙으로 요약하고, 키가 생긴 뒤 다시 요약하면 AI 요약으로 바뀐다."""
        ingest_profile(self.db, dict(profile(), awards=SUMMARY_AWARD))
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            self.assertTrue(process_next_profile_summary(self.db))
            saved = self._summary()
            self.assertEqual((saved["summary"], saved["summary_model"], saved["summary_prompt_version"], saved["summary_status"]),
                             ("대표 포상은 올해의 PL(2023년)입니다.", "rule", "rule-v1", "done"))
            ingest_profile(self.db, dict(profile(), awards="- 2024년 우수 프로젝트상 (2024-12-01 / 사내)"))
            self.assertTrue(process_next_profile_summary(self.db))
            self.assertEqual(self._summary()["summary"], "대표 포상은 우수 프로젝트상(2024년)입니다.")
        with self.db.transaction() as conn:
            sync_person_profile_from_db(conn, PERSON_ID, mark_summary_pending=True)
        self.assertTrue(process_next_profile_summary(self.db, call_llm=Mock(return_value="첫 줄\n둘째 줄\n셋째 줄")))
        self.assertEqual(self._summary()["summary"], "첫 줄\n둘째 줄\n셋째 줄")

    def test_rule_summary_keeps_existing_ai_summary(self):
        ingest_profile(self.db, dict(profile(), awards=SUMMARY_AWARD))
        self.assertTrue(process_next_profile_summary(self.db, call_llm=Mock(return_value="첫 줄\n둘째 줄\n셋째 줄")))
        before = self._summary()
        ingest_profile(self.db, dict(profile(), awards="- 2024년 우수 프로젝트상 (2024-12-01 / 사내)"))
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            self.assertTrue(process_next_profile_summary(self.db))
        self.assertEqual(self._summary(), before)
        # 입력 해시를 안 바꿔서, 키가 있을 때 다시 대기열에 넣으면 새 이력으로 다시 만든다
        with self.db.transaction() as conn:
            sync_person_profile_from_db(conn, PERSON_ID, mark_summary_pending=True)
        model = Mock(return_value="새 첫 줄\n둘째 줄\n셋째 줄")
        self.assertTrue(process_next_profile_summary(self.db, call_llm=model))
        self.assertEqual(model.call_count, 1)

    def test_api_key_decides_who_writes_the_summary(self):
        ingest_profile(self.db, dict(profile(), awards=SUMMARY_AWARD))
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}), \
                patch("app.services.profile_summary.call_openai_summary", return_value="첫 줄\n둘째 줄\n셋째 줄") as openai:
            self.assertTrue(process_next_profile_summary(self.db))
            self.assertEqual((openai.call_count, self._summary()["summary"]), (1, "첫 줄\n둘째 줄\n셋째 줄"))

    def test_worker_summarizes_without_calling_models_in_dry_run(self):
        """demo 모드로 한 번 돌려도 규칙 요약은 만들고, 키가 있어도 외부 모델은 안 부른다."""
        ingest_profile(self.db, dict(profile(), awards=SUMMARY_AWARD))
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}), patch("app.services.profile_summary.call_openai_summary") as openai:
            run_normalizer(self.db, dry_run=True, once=True)
        openai.assert_not_called()
        self.assertEqual((self._summary()["summary_model"], self._summary()["summary_status"]), ("rule", "done"))

    def test_summary_can_be_turned_off(self):
        ingest_profile(self.db, dict(profile(), awards=SUMMARY_AWARD))
        with patch.dict(os.environ, {"OPENAI_API_KEY": "", "JEVE_PROFILE_SUMMARY_ENABLED": "false"}):
            self.assertFalse(process_next_profile_summary(self.db))
        self.assertEqual(self._summary()["summary_status"], "pending")

    def test_last_expired_summary_lease_is_marked_failed(self):
        ingest_profile(self.db, dict(profile(), awards="포상"))
        with self.db.transaction() as conn:
            conn.execute(
                """UPDATE final.person_profile SET summary_status = 'processing', summary_attempt_count = %s,
                          summary_lease_expires_at = now() - interval '1 second' WHERE person_id = %s""",
                (MAX_SUMMARY_ATTEMPTS, PERSON_ID),
            )
        model = Mock()
        self.assertFalse(process_next_profile_summary(self.db, call_llm=model))
        model.assert_not_called()
        with self.db.transaction(write=False) as conn:
            saved = conn.execute(
                "SELECT summary_status FROM final.person_profile WHERE person_id = %s", (PERSON_ID,),
            ).fetchone()
        self.assertEqual(saved["summary_status"], "failed")

    def test_profile_summary_backfill_respects_final_sync_switch(self):
        with patch.dict(os.environ, {"JEVE_SYNC_FINAL_RDS": "false"}):
            response = self.client.post("/normalization/profile-summaries/backfill?force=true")
        self.assertEqual(response.status_code, 409)

    def test_only_changed_row_runs_and_review_updates_merged_participation(self):
        initial = self.submit(FIRST_ROW)
        self.assertEqual(self.client.get(f"/normalization/jobs/{initial['job_ids'][0]}").json()["status"], "queued")
        self.process()
        event = self.events()[0]
        self.assertEqual(event["payload"]["source_row_ids"], [FIRST_ROW["row_id"]])

        needs_review = dict(SECOND_ROW, role="영문 약칭 확인")
        diff = self.submit(FIRST_ROW, needs_review)
        self.assertEqual(diff["changed_row_ids"], [SECOND_ROW["row_id"]])
        self.assertEqual(diff["unchanged_count"], 1)
        self.process()
        self.assertEqual(self.events(event["event_id"]), [])

        card, = self.client.get("/reviews").json()
        self.assertEqual(card["branch"], "role")
        self.assertEqual(self.decide(card, action="approve", item_ids=["invalid"]).status_code, 422)
        self.assertEqual(self.decide(card, action="approve", item_ids=["R0003"]).status_code, 200)
        self.assertEqual(self.decide(card, action="approve", item_ids=["R0001"]).status_code, 409)
        updated, = self.events(event["event_id"])
        self.assertEqual(updated["event_type"], "UPSERT")
        self.assertEqual(updated["participation_id"], FIRST_ROW["row_id"])
        self.assertEqual(updated["payload"]["source_row_ids"], [FIRST_ROW["row_id"], SECOND_ROW["row_id"]])
        self.assertEqual(updated["payload"]["role_ids"], ["R0001", "R0003"])

    def test_augmented_row_uses_the_whole_alias_before_splitting(self):
        self.submit(FIRST_ROW)
        self.process()
        alias = "단위업무 분석/설계자"
        resources = {
            **RESOURCES,
            "role": {**RESOURCES["role"], "dictionary": {**RESOURCES["role"]["dictionary"], alias: "R0003"}},
        }
        summary = self.submit(FIRST_ROW, dict(SECOND_ROW, role=alias))
        self.assertEqual(summary["changed_row_ids"], [SECOND_ROW["row_id"]])
        self.assertEqual(summary["removed_row_ids"], [])
        self.assertTrue(process_next(self.db, resources, ask_jev, "20261201"))
        row = self.client.get("/normalization/rows/V9999-002").json()
        role = row["result"]["branches"]["role"]
        self.assertEqual([item["id"] for item in role["confirmed"]], ["R0003"])
        self.assertEqual(role["trace"]["calls"], 0)
        self.assertEqual(self.participations()[0]["source_row_ids"], [FIRST_ROW["row_id"], SECOND_ROW["row_id"]])

    def test_requested_correction_stays_pending_until_author_saves(self):
        self.submit(dict(FIRST_ROW, role="영문 약칭 확인"))
        self.process()
        card, = self.client.get("/reviews").json()
        requested = self.decide(card, action="changes_requested", note="수행 역할을 확인해 주세요.")
        self.assertEqual(requested.status_code, 200)
        self.assertEqual(requested.json()["status"], "changes_requested")
        self.assertEqual(self.events(), [])

        self.submit(FIRST_ROW)
        self.assertEqual(self.decide(card, action="approve", item_ids=["R0001"]).status_code, 409)
        self.process()
        self.assertEqual(self.participations()[0]["role_ids"], ["R0001"])
        self.assertEqual(self.client.get("/normalization/rows/V9999-001").json()["revision"], 2)

    def test_pending_revision_retains_last_approval_and_delete_clears_it(self):
        self.submit(FIRST_ROW)
        self.process()
        self.submit(dict(FIRST_ROW, role="영문 약칭 확인"))
        self.process()
        self.assertEqual(self.participations()[0]["role_ids"], ["R0001"])
        self.assertEqual(len(self.events()), 1)

        removed = self.submit()
        self.assertEqual(removed["removed_row_ids"], [FIRST_ROW["row_id"]])
        self.assertEqual(self.participations(), [])
        self.assertEqual([record["event_type"] for record in self.events()], ["UPSERT", "DELETE"])
        self.submit(dict(FIRST_ROW, role="영문 약칭 확인"))
        self.process()
        self.assertEqual(self.participations(), [])
        self.assertEqual(len(self.events()), 2)

    def test_automatic_decision_can_be_corrected_without_editing_raw(self):
        self.submit(FIRST_ROW)
        self.process()
        body = {"row_id": FIRST_ROW["row_id"], "source_revision": 1, "branch": "role"}
        response = self.client.post("/reviews", json=body)
        self.assertEqual(response.status_code, 200)
        card = response.json()
        self.assertEqual(self.client.post("/reviews", json=body).json(), card)
        self.assertEqual(len(self.events()), 1)

        self.assertEqual(self.decide(card, action="approve", item_ids=["R0003"]).status_code, 200)
        row = self.client.get("/normalization/rows/V9999-001").json()
        self.assertEqual(row["revision"], 1)
        self.assertEqual(self.participations()[0]["role_ids"], ["R0003"])

    def test_stale_running_job_cannot_record_a_result_after_edit(self):
        initial = self.submit(FIRST_ROW)
        stale = claim_job(self.db)
        self.assertEqual(stale["job_id"], initial["job_ids"][0])
        self.submit(dict(FIRST_ROW, role="영문 약칭 확인"))
        finish_job(self.db, stale, result={"unusable": "old result"})
        self.process()
        self.assertEqual(self.events(), [])
        self.assertEqual(self.client.get(f"/normalization/jobs/{stale['job_id']}").json()["status"], "superseded")

    def test_worker_can_claim_another_person_while_first_person_is_running(self):
        self.submit(FIRST_ROW, SECOND_ROW)
        other = dict(profile(dict(FIRST_ROW, row_id="V9998-001")), person_id="V9998")
        ingest_profile(self.db, other)
        first_worker = claim_job(self.db)
        second_worker = claim_job(self.db)
        self.assertEqual(first_worker["row_id"], "V9999-001")
        self.assertEqual(second_worker["row_id"], "V9998-001")
        self.assertIsNone(claim_job(self.db))
        finish_job(self.db, first_worker, error="test")
        self.assertEqual(claim_job(self.db)["row_id"], "V9999-002")

    def test_dsn_from_env_parses_spring_datasource_and_sslmode(self):
        with patch.dict(os.environ, {
            "JEVE_DATABASE_URL": "",
            "DATABASE_URL": "",
            "SPRING_DATASOURCE_URL": "jdbc:postgresql://rds.example.internal:5432/jeve",
            "PGUSER": "jeve_app",
            "PGPASSWORD": "secret",
            "PGSSLMODE": "require",
        }, clear=False):
            self.assertEqual(
                dsn_from_env(),
                "postgresql://jeve_app:secret@rds.example.internal:5432/jeve?sslmode=require",
            )
            self.assertEqual(api_mode(dry_run=True), "demo")
            db = database_from_env()
            self.assertIn("rds.example.internal:5432/jeve", db.dsn)

    def test_correction_request_blocks_edits_to_other_branches(self):
        self.submit(FIRST_ROW)
        self.process()
        selection = {"row_id": FIRST_ROW["row_id"], "source_revision": 1}
        role = self.client.post("/reviews", json={**selection, "branch": "role"}).json()
        tech = self.client.post("/reviews", json={**selection, "branch": "tech"}).json()
        self.assertEqual(self.decide(role, action="changes_requested", note="원천 수정 필요").status_code, 200)
        self.assertEqual(self.decide(tech, action="approve", item_ids=["S0070"]).status_code, 409)
        row = self.client.get("/normalization/rows/V9999-001").json()
        self.assertEqual(row["approval_status"], "changes_requested")
        self.assertEqual(len(self.events()), 1)

    def test_user2_cannot_approve_shorter_contract(self):
        uncommon_dates = dict(FIRST_ROW, period="20241001 - 20241101")
        self.submit(uncommon_dates)
        self.process()
        card = self.client.post("/reviews", json={
            "row_id": FIRST_ROW["row_id"], "source_revision": 1, "branch": "client_project",
        }).json()
        self.assertEqual(self.decide(card, action="approve", project_id="P2").status_code, 422)
        self.assertEqual(self.decide(card, action="approve", project_id="P1").status_code, 200)
        self.assertEqual(len(self.events()), 1)

    def test_outbox_has_both_events_when_participation_id_changes(self):
        self.submit(SECOND_ROW)
        self.process()
        first, = self.events()
        self.assertEqual(first["participation_id"], "V9999-002")

        self.submit(FIRST_ROW, SECOND_ROW)
        self.process()
        removed, inserted = self.events(first["event_id"])
        self.assertEqual((removed["event_type"], removed["participation_id"]), ("DELETE", "V9999-002"))
        self.assertEqual((inserted["event_type"], inserted["participation_id"]), ("UPSERT", "V9999-001"))
        self.assertEqual(inserted["payload"]["source_row_ids"], ["V9999-001", "V9999-002"])

    def test_legacy_outbox_api_is_removed(self):
        """옛 jev_api.outbox 호환 API는 지웠다. GraphDB 전달 대기열은 ops.outbox 하나 (#66)."""
        self.assertEqual(self.client.get("/normalization/outbox").status_code, 404)
        self.assertEqual(self.client.get("/normalization/outbox/batches").status_code, 404)

    def test_evidence_uses_published_revision_until_new_raw_is_approved(self):
        path = "/normalization/rows/V9999-001/evidence/"
        self.submit(FIRST_ROW)
        self.process()
        self.assertEqual(self.participations()[0]["segments"][0]["source_revision"], 1)
        self.assertEqual(self.client.get(path + "1").json()["raw"], FIRST_ROW)

        edited = dict(FIRST_ROW, role="영문 약칭 확인")
        self.submit(edited)
        self.process()
        self.assertEqual(self.client.get(path + "2").status_code, 404)
        self.assertEqual(self.client.get(path + "1").json()["raw"], FIRST_ROW)
        self.assertEqual(self.participations()[0]["segments"][0]["source_revision"], 1)

        card, = self.client.get("/reviews").json()
        self.assertEqual(self.decide(card, action="approve", item_ids=["R0001"]).status_code, 200)
        self.assertEqual(self.client.get(path + "2").json()["raw"], edited)
        self.assertEqual(self.events()[-1]["payload"]["segments"][0]["source_revision"], 2)

    def test_s3_versions_and_duplicate_events_only_enqueue_latest_snapshot(self):
        def message(version, sequence):
            event = {"Records": [{"eventName": "ObjectCreated:Put", "s3": {
                "bucket": {"name": "raw"}, "object": {
                    "key": "profiles/a+b.json", "versionId": version, "sequencer": sequence,
                },
            }}]}
            return {"Body": json.dumps(event), "ReceiptHandle": version}

        s3, sqs = Mock(), Mock()
        sqs.receive_message.return_value = {
            "Messages": [message("latest", "0B"), message("old", "A"), message("latest", "B")],
        }

        def get_object(*, Bucket, Key, VersionId):
            self.assertEqual((Bucket, Key), ("raw", "profiles/a b.json"))
            rows = [FIRST_ROW] if VersionId == "latest" else [FIRST_ROW, SECOND_ROW]
            return {"Body": io.BytesIO(json.dumps(profile(*rows)).encode())}

        s3.get_object.side_effect = get_object
        processed = poll_sqs(self.db, s3, sqs, "queue", bucket="raw", prefix="profiles/")
        self.assertEqual([entry["ignored_stale"] for entry in processed], [False, True, True])
        self.assertEqual(sqs.delete_message.call_count, 3)
        self.assertEqual(s3.get_object.call_count, 1)
        self.process()
        self.assertFalse(process_next(self.db, RESOURCES, ask_jev, "20261201"))
        self.assertEqual(len(self.participations()), 1)


    def test_deleting_an_old_s3_version_during_fetch_only_acks_if_superseded(self):
        source_key = "s3://raw/profiles/person.json"
        s3, sqs = Mock(), Mock()

        def message(version, sequencer):
            event = {"Records": [{"eventName": "ObjectCreated:Put", "s3": {
                "bucket": {"name": "raw"}, "object": {
                    "key": "profiles/person.json", "versionId": version, "sequencer": sequencer,
                },
            }}]}
            return {"Body": json.dumps(event), "ReceiptHandle": version}

        def get_object(*, Bucket, Key, VersionId):
            if VersionId == "old":
                ingest_profile(self.db, profile(FIRST_ROW), source_key=source_key, source_version="current",
                               source_sequencer="B")
            raise ClientError({"Error": {"Code": "NoSuchVersion"}}, "GetObject")

        sqs.receive_message.return_value = {"Messages": [message("old", "A"), message("missing", "C")]}
        s3.get_object.side_effect = get_object
        with self.assertLogs("app.s3_source", level="ERROR"):
            processed = poll_sqs(self.db, s3, sqs, "queue", bucket="raw", prefix="profiles/")
        self.assertEqual([item["ignored_stale"] for item in processed], [True])
        sqs.delete_message.assert_called_once_with(QueueUrl="queue", ReceiptHandle="old")

    # ------------------------------------------------------------ 운영 중 사전 등록 (채택 파이프라인)
    def dictionary(self):
        return self.client.get("/normalization/dictionary").json()["rules"]

    def test_jev_pick_at_095_is_registered_and_next_row_uses_dictionary(self):
        def confident(state, questions):
            if state.get("조각") == "개발 담당":
                return {"pick": {"choice": "R0003 개발자", "probabilities": {"R0003 개발자": 0.97}},
                        "count": {"choice": "하나", "probabilities": {"하나": 0.95}}}
            return ask_jev(state, questions)

        self.submit(dict(FIRST_ROW, role="개발 담당"))
        self.assertTrue(process_next(self.db, RESOURCES, confident, "20261201"))
        rule, = self.dictionary()
        self.assertEqual((rule["kind"], rule["alias_key"], rule["item_id"], rule["origin"]),
                         ("role", "개발 담당", "R0003", "jev"))

        self.submit(dict(FIRST_ROW, role="개발 담당"), dict(SECOND_ROW, role="개발 담당"))
        self.process()
        role = self.client.get("/normalization/rows/V9999-002").json()["result"]["branches"]["role"]
        self.assertEqual([(item["id"], item["via"]) for item in role["confirmed"]], [("R0003", "dict")])
        self.assertEqual(role["trace"]["calls"], 0)

    def test_auto_registration_preserves_matching_master_alias_added_during_normalization(self):
        self._assert_auto_registration_with_master_name("R0001", "active")

    def test_auto_registration_blocks_existing_alias_if_name_belongs_to_another_master(self):
        with self.db.transaction() as conn:
            conn.execute("""
                INSERT INTO master.role (role_id, name, role_group, full_name)
                VALUES ('RZT2', '테스트 역할', '실무', '기존 역할 표기')
                """)

        def remove_role():
            with self.db.transaction() as conn:
                conn.execute("DELETE FROM master.role WHERE role_id = 'RZT2'")

        self.addCleanup(remove_role)
        self._assert_auto_registration_with_master_name("RZT2", "blocked")

    def _assert_auto_registration_with_master_name(self, master_id, expected_status):
        notation = "개발 담당"
        self.submit(dict(FIRST_ROW, role=notation))
        registered = False

        def confident(state, questions):
            nonlocal registered
            if state.get("조각") == notation:
                if not registered:
                    # 사전 조회 뒤 다른 트랜잭션이 반영된 상태를 구성한다.
                    with self.db.transaction() as conn:
                        conn.execute("UPDATE master.role SET full_name = %s WHERE role_id = %s", (notation, master_id))
                        rule_id = conn.execute("INSERT INTO dictionary.rule DEFAULT VALUES RETURNING rule_id").fetchone()["rule_id"]
                        conn.execute(
                            """INSERT INTO dictionary.rule_version
                                 (rule_id, revision, entity_type, alias_key, alias_text, role_id, origin, status)
                               VALUES (%s, 1, 'role', %s, %s, 'R0001', 'user2', 'active')""",
                            (rule_id, notation, notation),
                        )
                    registered = True
                return {"pick": {"choice": "R0003 개발자", "probabilities": {"R0003 개발자": 0.97}},
                        "count": {"choice": "하나", "probabilities": {"하나": 0.95}}}
            return ask_jev(state, questions)

        with self.db.transaction(write=False) as conn:
            original_name = conn.execute("SELECT full_name FROM master.role WHERE role_id = %s", (master_id,)).fetchone()["full_name"]

        def restore_name():
            with self.db.transaction() as conn:
                conn.execute("UPDATE master.role SET full_name = %s WHERE role_id = %s", (original_name, master_id))

        self.addCleanup(restore_name)
        self.assertTrue(process_next(self.db, RESOURCES, confident, "20261201"))
        self.assertTrue(registered)
        rule, = self.dictionary()
        self.assertEqual(rule["status"], expected_status)
        self.assertEqual(rule["item_id"], "R0001" if expected_status == "active" else None)
        role = self.client.get("/normalization/rows/V9999-001").json()["result"]["branches"]["role"]
        self.assertEqual(role["confirmed"][0]["id"], "R0003")

    def test_user2_approve_and_register_alias(self):
        self.submit(dict(FIRST_ROW, role="영문 약칭 확인"))
        self.process()
        card, = self.client.get("/reviews").json()
        response = self.decide(card, action="approve", item_ids=["R0003"], register_alias=True)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["last_decision"]["registered"],
                         [{"kind": "role", "text": "영문 약칭 확인", "item_id": "R0003", "outcome": "added"}])
        rule, = self.dictionary()
        self.assertEqual((rule["origin"], rule["actor"], rule["task_id"]), ("user2", "reviewer", card["task_id"]))

        self.submit(dict(FIRST_ROW, role="영문 약칭 확인"), dict(SECOND_ROW, role="영문 약칭 확인"))
        self.process()
        self.assertEqual(self.client.get("/reviews").json(), [])

    def test_user2_cannot_register_another_master_name(self):
        self.submit(dict(FIRST_ROW, role="영문 약칭 확인"))
        self.process()
        card, = self.client.get("/reviews").json()
        with self.db.transaction() as connection:
            connection.execute(
                """INSERT INTO master.role (role_id, name, role_group, full_name)
                   VALUES ('RZT1', '테스트 역할', '실무', '영문  약칭 확인')"""
            )

        def remove_role():
            with self.db.transaction() as connection:
                connection.execute("DELETE FROM master.role WHERE role_id = 'RZT1'")

        self.addCleanup(remove_role)
        refused = self.decide(card, action="approve", item_ids=["R0003"], register_alias=True)
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(refused.json()["detail"]["code"], "ALIAS_CONFLICT")
        self.assertEqual(self.dictionary(), [])
        self.assertEqual(self.client.get("/reviews").json()[0]["status"], "open")
        self.assertEqual(self.decide(card, action="approve", item_ids=["R0003"]).status_code, 200)

    def test_plain_approve_does_not_register(self):
        self.submit(dict(FIRST_ROW, role="영문 약칭 확인"))
        self.process()
        card, = self.client.get("/reviews").json()
        self.assertEqual(self.decide(card, action="approve", item_ids=["R0003"]).status_code, 200)
        self.assertEqual(self.dictionary(), [])

    def test_ambiguous_notation_cannot_be_registered_and_nothing_changes(self):
        self.submit(dict(FIRST_ROW, role="팀장"))
        self.process()
        card, = self.client.get("/reviews").json()
        refused = self.decide(card, action="approve", item_ids=["R0001"], register_alias=True)
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(self.dictionary(), [])
        self.assertEqual(self.client.get("/reviews").json()[0]["status"], "open")
        self.assertEqual(self.decide(card, action="approve", item_ids=["R0001"]).status_code, 200)

    def test_user2_alias_on_blocked_notation_is_refused(self):
        self.submit(dict(FIRST_ROW, role="영문 약칭 확인"))
        self.process()
        with self.db.transaction() as connection:     # Jev 등록이 다른 코드와 부딪혀 막힌 표기
            rule_id = connection.execute("INSERT INTO dictionary.rule DEFAULT VALUES RETURNING rule_id").fetchone()["rule_id"]
            connection.execute(
                """INSERT INTO dictionary.rule_version
                     (rule_id, revision, entity_type, alias_key, alias_text, origin, status, block_reason)
                   VALUES (%s, 1, 'role', '영문 약칭 확인', '영문 약칭 확인', 'jev', 'blocked', 'CONFLICT')""",
                (rule_id,),
            )
        card, = self.client.get("/reviews").json()
        refused = self.decide(card, action="approve", item_ids=["R0003"], register_alias=True)
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(self.client.get("/reviews").json()[0]["status"], "open")

    def test_alias_must_be_a_flagged_notation_of_the_card(self):
        self.submit(dict(FIRST_ROW, role="PM, 영문 약칭 확인"))
        self.process()
        card, = self.client.get("/reviews").json()
        wrong = self.decide(card, action="approve", item_ids=["R0001", "R0003"], register_alias=True,
                            aliases=[{"text": "PM", "item_id": "R0003"}])
        self.assertEqual(wrong.status_code, 422)

    def test_project_name_is_never_registered(self):
        def unsure_project(state, questions):
            if "project" in questions:
                return {"project": {"choice": "판단 불가", "probabilities": {"판단 불가": 0.9}}}
            return ask_jev(state, questions)

        self.submit(FIRST_ROW)
        self.assertTrue(process_next(self.db, RESOURCES, unsure_project, "20261201"))
        card, = self.client.get("/reviews").json()
        self.assertEqual(card["branch"], "client_project")
        refused = self.decide(card, action="approve", project_id="P1", register_alias=True)
        self.assertEqual(refused.status_code, 422)

    def test_dashboard_cells_count_every_branch_card_while_rows_count_once(self):
        # 한 행에서 역할과 기술 카드가 같이 뜨면 rows.pending은 1, cells.pending은 2
        self.submit(dict(FIRST_ROW, role="영문 약칭 확인", tech="알 수 없는 기술표기"))
        self.process()
        summary = self.client.get("/dashboard/summary").json()
        cards = self.client.get("/reviews").json()
        self.assertEqual(summary["rows"]["pending"], 1)
        self.assertGreaterEqual(len(cards), 2)
        self.assertEqual(summary["cells"]["pending"], len(cards))
        self.assertEqual(summary["cells"]["pending"], sum(summary["pending_by_branch"].values()))
        self.assertEqual(summary["cells"]["total"], 3)

    def test_dashboard_cells_split_open_and_held_cards(self):
        # 한 행에서 역할·기술 카드가 같이 뜬 뒤 하나에 수정 요청을 보내면 열린 카드와 수정 요청 카드가 갈린다
        self.submit(dict(FIRST_ROW, role="영문 약칭 확인", tech="알 수 없는 기술표기"))
        self.process()
        cards = self.client.get("/reviews").json()
        self.assertEqual(len(cards), 2)
        self.assertEqual(self.decide(cards[0], action="changes_requested", note="원천 수정 필요").status_code, 200)
        summary = self.client.get("/dashboard/summary").json()
        listed = self.client.get("/reviews")
        self.assertEqual((summary["cells"]["pending"], summary["cells"]["held"]), (1, 1))
        self.assertEqual(summary["cells"]["pending"], int(listed.headers["X-Total-Count"]))  # 열린 카드만 검토 대기 목록에 나온다
        self.assertEqual(sum(summary["pending_by_branch"].values()), 2)  # 갈래별 대기는 수정 요청까지 합친 값
        self.assertEqual(summary["rows"]["pending"], 1)

    # ------------------------------------------------------------ #38 관리자 홈 요약, 처리 내역, 사전
    def test_dashboard_summary_and_changes(self):
        self.submit(FIRST_ROW, dict(SECOND_ROW, role="영문 약칭 확인"))
        self.process()
        self.process()
        summary = self.client.get("/dashboard/summary").json()
        self.assertEqual(summary["rows"], {"total": 2, "in_progress": 0, "auto": 1, "reviewed": 0, "pending": 1})
        self.assertEqual(summary["pending_by_branch"], {"client_project": 0, "tech": 0, "role": 1})
        # 칸 단위: 행 2개 × 갈래 3칸. 검토 대기 목록의 카드 수(1)와 pending이 같다
        self.assertEqual(summary["cells"], {"total": 6, "in_progress": 0, "auto": 5, "reviewed": 0, "pending": 1, "held": 0})
        self.assertEqual(summary["cells"]["pending"], len(self.client.get("/reviews").json()))
        self.assertEqual(summary["confidence_by_branch"]["client_project"], {"high": 0, "medium": 0, "low": 0})
        self.assertEqual(summary["confidence_by_branch"]["tech"], {"high": 0, "medium": 0, "low": 0})
        self.assertEqual(sum(summary["confidence_by_branch"]["role"].values()), 1)
        self.assertEqual(summary["confidence_by_branch"]["role"], summary["confidence_bands"])
        self.assertEqual(summary["repeated_notations"], [{"branch": "role", "text": "영문 약칭 확인", "count": 1}])
        self.assertEqual(len(summary["daily_approvals"]), 7)
        self.assertEqual(summary["oldest_waiting_days"], 0)
        self.assertEqual(summary["oldest_waiting_days_by_branch"], {"client_project": None, "tech": None, "role": 0})

        card, = self.client.get("/reviews").json()
        self.assertEqual(self.decide(card, action="approve", item_ids=["R0003"], register_alias=True).status_code, 200)
        summary = self.client.get("/dashboard/summary").json()
        self.assertEqual((summary["rows"]["reviewed"], summary["rows"]["pending"]), (1, 0))
        self.assertEqual(summary["cells"], {"total": 6, "in_progress": 0, "auto": 5, "reviewed": 1, "pending": 0, "held": 0})
        self.assertEqual(summary["oldest_waiting_days"], None)
        self.assertEqual(summary["oldest_waiting_days_by_branch"], {"client_project": None, "tech": None, "role": None})
        self.assertEqual(summary["daily_approvals"][-1]["approved"], 1)

        # rev 1 active -> rev 2 inactive(끄기) 이력이 둘 다 남고, blocked(막기)와 구분되는지 검증 (#51)
        with self.db.transaction() as conn:
            toggled_id = conn.execute("INSERT INTO dictionary.rule DEFAULT VALUES RETURNING rule_id").fetchone()["rule_id"]
            conn.execute(
                """INSERT INTO dictionary.rule_version
                     (rule_id, revision, entity_type, alias_key, alias_text, role_id, origin, status)
                   VALUES (%s, 1, 'role', 'deact_test', 'DeactTest', 'R0003', 'user2', 'active'),
                          (%s, 2, 'role', 'deact_test', 'DeactTest', 'R0003', 'user2', 'inactive')""",
                (toggled_id, toggled_id),
            )
            blocked_id = conn.execute("INSERT INTO dictionary.rule DEFAULT VALUES RETURNING rule_id").fetchone()["rule_id"]
            conn.execute(
                """INSERT INTO dictionary.rule_version
                     (rule_id, revision, entity_type, alias_key, alias_text, origin, status, block_reason)
                   VALUES (%s, 1, 'role', 'block_test', 'BlockTest', 'jev', 'blocked', 'CONFLICT')""",
                (blocked_id,),
            )

        changes = self.client.get("/changes", params={"limit": 50}).json()["changes"]
        sources = {(c["source"], c["action"]) for c in changes}
        self.assertTrue(
            {
                ("review", "approve"),
                ("dictionary", "alias_add"),
                ("dictionary", "alias_deactivate"),
                ("dictionary", "alias_block"),
                ("auto", "auto_confirm"),
            } <= sources
        )
        toggled_events = {c["id"]: c["action"] for c in changes if c["id"].startswith(f"dictionary:{toggled_id}:")}
        self.assertEqual(
            toggled_events,
            {f"dictionary:{toggled_id}:1": "alias_add", f"dictionary:{toggled_id}:2": "alias_deactivate"},
        )
        review = next(c for c in changes if c["source"] == "review")
        self.assertEqual((review["actor"], review["results"]), ("reviewer", [{"id": "R0003", "name": "개발자"}]))
        first = self.client.get("/changes", params={"limit": 1}).json()
        rest = self.client.get("/changes", params={"limit": 50, "before": first["next_before"]}).json()["changes"]
        self.assertEqual(len(first["changes"]) + len(rest), len(changes))

    def test_changes_filters_apply_before_cursor_and_counts(self):
        self.submit(FIRST_ROW, dict(SECOND_ROW, role="영문 약칭 확인"))
        self.process()
        self.process()
        card, = self.client.get("/reviews").json()
        self.assertEqual(self.decide(card, action="approve", item_ids=["R0003"], register_alias=True).status_code, 200)
        everything = self.client.get("/changes", params={"limit": 200}).json()
        counts = everything["counts"]
        self.assertEqual(counts["all"], len(everything["changes"]))
        self.assertEqual(counts["all"], counts["review"] + counts["auto"] + counts["dictionary"])

        # 출처 조건을 먼저 걸고 그 결과 기준으로 커서. 한 건씩 넘겨도 다른 출처가 섞이지 않음
        reviewed, cursor = [], None
        while True:
            params = {"limit": 1, "source": "review", **({"before": cursor} if cursor else {})}
            page = self.client.get("/changes", params=params).json()
            reviewed += page["changes"]
            self.assertEqual(page["counts"], counts)   # counts는 출처 조건과 상관없음
            cursor = page["next_before"]
            if not cursor:
                break
        self.assertEqual(len(reviewed), counts["review"])
        self.assertTrue(reviewed and all(c["source"] == "review" for c in reviewed))

        two = self.client.get("/changes", params=[("source", "review"), ("source", "dictionary"), ("limit", 200)]).json()
        self.assertEqual(len(two["changes"]), counts["review"] + counts["dictionary"])

        by_action = self.client.get("/changes", params={"action": "auto_confirm", "limit": 200}).json()
        self.assertTrue(by_action["changes"] and all(c["action"] == "auto_confirm" for c in by_action["changes"]))
        self.assertEqual(by_action["counts"]["review"], 0)

        by_actor = self.client.get("/changes", params={"actor": "reviewer", "limit": 200}).json()["changes"]
        self.assertTrue(by_actor and all(c["actor"] == "reviewer" for c in by_actor))

        # 검색어: 결과 이름(개발자), 표기, 대소문자 무시. 처리자 이름은 server가 찾은 ID(q_actor)로
        by_name = self.client.get("/changes", params={"q": "개발자", "limit": 200}).json()["changes"]
        self.assertTrue(by_name and all(any(r["name"] == "개발자" for r in c["results"]) for c in by_name))
        self.assertEqual(self.client.get("/changes", params={"q": "REVIEWER"}).json()["counts"]["review"], counts["review"])
        self.assertEqual(self.client.get("/changes", params={"q": "없는검색어"}).json()["counts"]["all"], 0)
        via_actor = self.client.get("/changes", params={"q": "김검토", "q_actor": "reviewer"}).json()
        self.assertEqual(via_actor["counts"]["review"], counts["review"])

        future = self.client.get("/changes", params={"since": "2999-01-01T00:00:00+09:00"}).json()
        self.assertEqual((future["changes"], future["next_before"], future["counts"]["all"]), ([], None, 0))
        past = self.client.get("/changes", params={"since": "2000-01-01T00:00:00"}).json()   # 시간대 없으면 KST
        self.assertEqual(past["counts"], counts)
        self.assertEqual(self.client.get("/changes", params={"source": "nope"}).status_code, 422)

    def test_changes_include_master_create(self):
        # 관리자가 추가한 마스터(master.change_log의 applied create)만 처리 내역에 master 출처로 나온다 (#77)
        self.submit(FIRST_ROW)
        self.process()
        admin = "11111111-1111-1111-1111-111111111111"
        with self.db.transaction() as conn:
            program_id, project_id, client_id, numeric_id, requested_id, updated_id = (conn.execute(
                """INSERT INTO master.change_log
                     (entity, entity_key, change, status, after_value, changed_by, changed_at, requested_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, now()) RETURNING change_id""",
                values,
            ).fetchone()["change_id"] for values in (
                ("program", "B9001", "create", "applied", '{"name":"새 사업 묶음","client_id":"C9001","type":"일반"}',
                 admin, "2026-12-05T09:59:00+09:00"),
                ("project", "P9001", "create", "applied", '{"name": "새 물류 시스템 구축"}', admin, "2026-12-05T10:00:00+09:00"),
                ("client", "C9001", "create", "applied", '{"name": "주식회사 새고객", "display_name": "새고객"}', admin,
                 "2026-12-05T10:05:00+09:00"),
                ("client", "C9002", "create", "applied", '{"name": "숫자표시명고객", "display_name": 1}', admin,
                 "2026-12-05T09:00:00+09:00"),
                ("tech", None, "create", "requested", '{"name": "요청만 한 기술"}', None, None),
                ("role", "R0003", "update", "applied", '{"name": "개발자"}', admin, "2026-12-05T10:10:00+09:00"),
            ))
        self.addCleanup(self._delete_master_changes, [program_id, project_id, client_id, numeric_id, requested_id, updated_id])

        # 문자열이 아닌 표시명은 쓰지 않고 name으로. 검색(q)도 깨지지 않는다
        self.assertEqual(self.client.get("/changes", params={"source": "review", "q": "검색"}).status_code, 200)
        numeric = self.client.get("/changes", params={"q": "숫자표시명"}).json()["changes"]
        self.assertEqual([(c["id"], c["target"]) for c in numeric], [(f"master:{numeric_id}", "숫자표시명고객")])
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM master.change_log WHERE change_id = %s", (numeric_id,))

        everything = self.client.get("/changes", params={"limit": 200}).json()
        masters = [c for c in everything["changes"] if c["source"] == "master"]
        self.assertEqual(everything["counts"]["master"], 3)
        self.assertEqual(everything["counts"]["all"], sum(everything["counts"][s] for s in ("review", "auto", "dictionary", "master")))
        self.assertEqual([c["id"] for c in masters], [f"master:{client_id}", f"master:{project_id}", f"master:{program_id}"])   # 최신 순
        client, project, program = masters
        self.assertEqual((program["branch"], program["results"]),
                         ("client_project", [{"id": "B9001", "name": "새 사업 묶음"}]))
        self.assertEqual((client["branch"], client["action"], client["target"], client["results"], client["actor"]),
                         ("client_project", "master_create", "새고객", [{"id": "C9001", "name": "새고객"}], admin))
        self.assertEqual((project["branch"], project["target"], project["results"]),
                         ("client_project", "새 물류 시스템 구축", [{"id": "P9001", "name": "새 물류 시스템 구축"}]))
        self.assertEqual((project["row_id"], project["person_id"], project["note"]), (None, None, None))
        self.assertFalse({f"master:{requested_id}", f"master:{updated_id}"} & {c["id"] for c in everything["changes"]})

        only = self.client.get("/changes", params={"source": "master", "limit": 1}).json()
        self.assertEqual(only["changes"], [client])
        rest = self.client.get("/changes", params={"source": "master", "before": only["next_before"]}).json()
        self.assertEqual((rest["changes"], rest["next_before"]), ([project, program], None))
        self.assertEqual(self.client.get("/changes", params={"action": "master_create"}).json()["counts"]["master"], 3)
        self.assertEqual(self.client.get("/changes", params={"actor": admin}).json()["counts"]["master"], 3)
        self.assertEqual([c["id"] for c in self.client.get("/changes", params={"q": "물류"}).json()["changes"]],
                         [f"master:{project_id}"])
        self.assertEqual(self.client.get("/changes", params={"q": "c9001"}).json()["counts"]["master"], 1)
        later = self.client.get("/changes", params={"source": "master", "since": "2026-12-05T10:03:00"}).json()
        self.assertEqual(later["changes"], [client])

    def _delete_master_changes(self, change_ids):
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM master.change_log WHERE change_id = ANY(%s)", (change_ids,))

    def test_reviews_filter_by_branch_and_confidence(self):
        rows = [dict(FIRST_ROW, row_id=f"V9999-00{n}", role="영문 약칭 확인",
                     period=f"2024{n:02d}01 - 2024{n:02d}20") for n in (1, 2)]
        self.submit(*rows)
        for _ in rows:
            self.process()
        cards = self.client.get("/reviews").json()
        self.assertEqual({c["branch"] for c in cards}, {"role"})
        self.assertEqual(self.client.get("/reviews", params={"branch": "tech"}).headers["X-Total-Count"], "0")
        self.assertEqual(self.client.get("/reviews", params=[("branch", "tech"), ("branch", "role")])
                         .headers["X-Total-Count"], str(len(cards)))

        bands = {band: self.client.get("/reviews", params={"confidence": band}) for band in ("high", "medium", "low")}
        self.assertEqual(sum(int(r.headers["X-Total-Count"]) for r in bands.values()), len(cards))
        band, response = next((b, r) for b, r in bands.items() if r.json())
        first = self.client.get("/reviews", params={"confidence": band, "limit": 1})
        self.assertEqual(first.headers["X-Total-Count"], response.headers["X-Total-Count"])
        if int(response.headers["X-Total-Count"]) > 1:
            second = self.client.get("/reviews", params={"confidence": band, "limit": 1,
                                                          "cursor": first.headers["X-Next-Cursor"]})
            self.assertNotEqual(first.json()[0]["task_id"], second.json()[0]["task_id"])
        by_offset = self.client.get("/reviews", params={"confidence": band, "branch": "role", "offset": 1})
        self.assertEqual(len(by_offset.json()), int(response.headers["X-Total-Count"]) - 1)
        self.assertEqual(self.client.get("/reviews", params={"confidence": "unknown"}).status_code, 422)

    def test_dictionary_listing_can_include_starting_dictionary(self):
        only_runtime = self.client.get("/normalization/dictionary").json()["rules"]
        with_base = self.client.get("/normalization/dictionary", params={"include_base": "true"}).json()["rules"]
        self.assertEqual(only_runtime, [])
        self.assertIn({"kind": "role", "alias_key": "pm", "item_id": "R0001", "origin": "baseline"},
                      [{k: r[k] for k in ("kind", "alias_key", "item_id", "origin")} for r in with_base])

    # ------------------------------------------------------------ #37 검토 목록 커서
    def test_cursor_pages_do_not_skip_cards_when_earlier_card_is_resolved(self):
        rows = [dict(FIRST_ROW, row_id=f"V9999-00{n}", role="영문 약칭 확인",
                     period=f"2024{n:02d}01 - 2024{n:02d}20") for n in (1, 2, 3)]
        self.submit(*rows)
        for _ in rows:
            self.process()
        first = self.client.get("/reviews", params={"limit": 1})
        self.assertEqual(first.headers["X-Total-Count"], "3")
        cursor = first.headers["X-Next-Cursor"]
        card, = first.json()
        self.assertEqual(self.decide(card, action="approve", item_ids=["R0003"]).status_code, 200)   # 앞 카드가 처리됨
        second = self.client.get("/reviews", params={"limit": 1, "cursor": cursor})
        self.assertEqual(second.headers["X-Total-Count"], "2")
        third = self.client.get("/reviews", params={"limit": 1, "cursor": second.headers["X-Next-Cursor"]})
        self.assertEqual([c["row_id"] for c in second.json() + third.json()], ["V9999-002", "V9999-003"])
        self.assertNotIn("X-Next-Cursor", third.headers)
        self.assertEqual(self.client.get("/reviews", params={"cursor": "bad"}).status_code, 422)

        # offset과 person_id/status 필터에도 limit과 무관하게 조건 전체 건수 반환 (#49)
        by_offset = self.client.get("/reviews", params={"limit": 1, "offset": 1})
        self.assertEqual(len(by_offset.json()), 1)
        self.assertEqual(by_offset.headers["X-Total-Count"], "2")
        resolved = self.client.get("/reviews", params={"status": "resolved", "limit": 1})
        self.assertEqual(resolved.headers["X-Total-Count"], "1")
        other_person = self.client.get("/reviews", params={"person_id": "V9998", "limit": 1})
        self.assertEqual(other_person.headers["X-Total-Count"], "0")

    # ------------------------------------------------------------ #32 보안과 정합성
    def test_internal_token_is_required_except_health(self):
        with TestClient(create_app(db=self.db, get_resources=lambda: RESOURCES, internal_token="secret")) as client:
            self.assertEqual(client.get("/health").status_code, 200)
            self.assertEqual(client.get("/reviews").status_code, 401)
            self.assertEqual(client.get("/reviews", headers={"X-Internal-Token": "wrong"}).status_code, 401)
            self.assertEqual(client.get("/reviews", headers={"X-Internal-Token": "secret"}).status_code, 200)

    def test_late_retry_of_an_old_profile_cannot_delete_newer_rows(self):
        first = self.client.put(PROFILE_PATH, json=profile(FIRST_ROW), headers={"If-Match": "0"})
        self.assertEqual(first.json()["profile_revision"], 1)
        second = self.client.put(PROFILE_PATH, json=profile(FIRST_ROW, SECOND_ROW), headers={"If-Match": "1"})
        self.assertEqual(second.json()["profile_revision"], 2)
        late = self.client.put(PROFILE_PATH, json=profile(FIRST_ROW), headers={"If-Match": "0"})   # 첫 요청이 늦게 다시 옴
        self.assertEqual(late.status_code, 412)
        self.assertEqual(self.client.get("/normalization/rows/V9999-002").status_code, 200)
        unchanged = self.client.put(PROFILE_PATH, json=profile(FIRST_ROW, SECOND_ROW), headers={"If-Match": "2"})
        self.assertEqual(unchanged.json()["profile_revision"], 2)   # 바뀐 게 없으면 버전도 그대로

    def test_context_required_notation_in_starting_dictionary_is_not_registered(self):
        resources = {**RESOURCES, "role": {**RESOURCES["role"], "excluded": {"영문 약칭 확인"}}}
        with TestClient(create_app(db=self.db, get_resources=lambda: resources)) as client:
            self.submit(dict(FIRST_ROW, role="영문 약칭 확인"))
            self.process()
            card, = client.get("/reviews").json()
            refused = client.post(f"/reviews/{card['task_id']}/decision", json={
                "decision_revision": card["decision_revision"], "actor": "reviewer", "action": "approve",
                "item_ids": ["R0003"], "register_alias": True})
            self.assertEqual(refused.status_code, 409)
            self.assertEqual(client.get("/normalization/dictionary").json()["rules"], [])

    # ------------------------------------------------------------ #46 RDS(PostgreSQL) 통합 검증
    def test_load_resources_from_rds_matches_master_and_dictionary_tables(self):
        loaded = load_resources_from_rds(self.db)
        masters = loaded["client_project"]["masters"]
        self.assertEqual(masters["client_name"]["C1"], "SK텔레콤")
        self.assertEqual(masters["project_by_id"]["P1"]["start_date"], "20240101")
        self.assertEqual(masters["project_by_id"]["P1"]["end_date"], "20241231")
        self.assertEqual(masters["program_of"]["P1"], "B1")
        self.assertEqual(loaded["client_project"]["dictionary"]["skt"], "C1")
        self.assertEqual(loaded["tech"]["dictionary"]["java"], "S0041")
        self.assertEqual(loaded["role"]["dictionary"]["pm"], "R0001")
        self.assertIn("S0041 Java", loaded["tech"]["catalog"])
        self.assertIn("R0001 PM", loaded["role"]["catalog"])

    def test_worker_reloads_masters_when_project_is_inserted_directly(self):
        # 변경 기록 없이 마스터 행만 늘어도 확인 주기가 지난 뒤 다시 읽는다 (#76)
        now = [0.0]
        worker = WorkerResources(self.db, interval=10, clock=lambda: now[0])
        first = worker.get()
        self.assertNotIn("P9002", first["client_project"]["masters"]["project_by_id"])
        self.addCleanup(self._delete_test_masters)
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO master.project (project_id, name, client_id, domain_id, contract_start, contract_end)
                   VALUES ('P9002', 'SKT 새 상담 플랫폼', 'C1', 'D1', '2025-01-01', '2025-12-31')"""
            )
        self.assertIs(worker.get(), first)   # 확인 주기 전에는 그대로
        now[0] = 10
        second = worker.get()
        self.assertEqual(second["client_project"]["masters"]["project_by_id"]["P9002"]["name"], "SKT 새 상담 플랫폼")
        now[0] = 20
        self.assertIs(worker.get(), second)   # 바뀐 게 없으면 다시 읽지 않는다

    def test_worker_reloads_masters_when_change_log_is_applied(self):
        # 마스터 행 수는 그대로여도 관리자 변경 기록(applied)이 늘면 다시 읽는다 (#76)
        now = [0.0]
        worker = WorkerResources(self.db, interval=10, clock=lambda: now[0])
        first = worker.get()
        self.addCleanup(self._delete_test_masters)
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO master.change_log (entity, entity_key, change, status, after_value, changed_at)
                   VALUES ('project', 'P9002', 'create', 'applied', '{"name": "SKT 새 상담 플랫폼"}', now())"""
            )
        now[0] = 10
        self.assertIsNot(worker.get(), first)

    def test_worker_starts_even_if_first_master_check_fails(self):
        now = [0.0]
        with patch("app.workers.master_signature", side_effect=RuntimeError("권한 없음")):
            worker = WorkerResources(self.db, interval=10, clock=lambda: now[0])
        first = worker.get()
        self.assertIn("P1", first["client_project"]["masters"]["project_by_id"])   # 확인은 실패해도 마스터는 읽고 시작
        now[0] = 10
        second = worker.get()   # 확인이 되면 한 번 다시 읽고
        self.assertIsNot(second, first)
        now[0] = 20
        self.assertIs(worker.get(), second)   # 그 뒤로는 바뀔 때만

    def test_worker_keeps_masters_when_check_fails(self):
        now = [0.0]
        worker = WorkerResources(self.db, interval=0, clock=lambda: now[0])
        first = worker.get()
        with patch("app.workers.master_signature", side_effect=RuntimeError("db down")):
            self.assertIs(worker.get(), first)

    # ------------------------------------------------------------ #80 고객사, 기술 마스터 추가 시 그 갈래 카드 다시 판정
    def _add_master(self, entity, key):
        """마스터 행과 관리자 추가 기록. 정리는 테스트 상태를 지운 뒤 (참여가 새 고객사를 가리킬 수 있어서)"""
        self.addCleanup(self._delete_refresh_masters)
        with self.db.transaction() as conn:
            if entity == "client":
                conn.execute(
                    """INSERT INTO master.client (client_id, name, display_name, abbr, domain_id)
                       VALUES (%s, '뉴테크', '뉴테크', NULL, 'D1')""", (key,))
            elif entity == "tech":
                conn.execute("INSERT INTO master.tech (tech_id, name, category) VALUES (%s, 'Kotlin', '언어')", (key,))
            conn.execute(
                """INSERT INTO master.change_log (entity, entity_key, change, status, after_value, changed_at)
                   VALUES (%s, %s, 'create', 'applied', '{"name": "새 마스터"}', now())""", (entity, key))

    def _delete_refresh_masters(self):
        with self.db.transaction() as conn:
            _reset_test_state(conn)
            conn.execute("""DELETE FROM ops.refresh_job WHERE change_id IN
                            (SELECT change_id FROM master.change_log WHERE entity_key IN ('C9001', 'S9001', 'R9001'))""")
            conn.execute("DELETE FROM master.change_log WHERE entity_key IN ('C9001', 'S9001', 'R9001')")
            conn.execute("DELETE FROM master.client WHERE client_id = 'C9001'")
            conn.execute("DELETE FROM master.tech WHERE tech_id = 'S9001'")

    def test_client_master_create_closes_open_client_cards(self):
        def jev(state, questions):
            # 고객사 '뉴테크'가 보기에 있으면 고르고, 없으면 목록에 없음
            if "client" in questions:
                labels = [label for label in questions["client"]["criteria"] if label.endswith(" 뉴테크")]
                choice = labels[0] if labels else "목록에 없음"
                return {"client": {"choice": choice, "probabilities": {choice: 0.97}}}
            return ask_jev(state, questions)

        before_hire = dict(FIRST_ROW, client="뉴테크", period="20180101 - 20180630")
        rows = (before_hire, dict(before_hire, row_id="V9999-002", period="20180701 - 20181231"),
                dict(before_hire, row_id="V9999-003", period="20190101 - 20190630", role="영문 약칭 확인"))
        self.submit(*rows)
        for _ in rows:
            self.assertTrue(process_next(self.db, RESOURCES, jev, "20261201"))
        cards = self.client.get("/reviews").json()
        self.assertEqual(sorted(card["branch"] for card in cards), ["client_project"] * 3 + ["role"])
        role_card, = [card for card in cards if card["branch"] == "role"]

        self._add_master("client", "C9001")
        self._add_master("role", "R9001")   # 역할 추가는 대상이 아니다
        self.assertEqual(enqueue_master_refresh_jobs(self.db), 1)
        self.assertEqual(enqueue_master_refresh_jobs(self.db), 0)
        self.assertTrue(process_next_master_refresh(self.db, jev, "20261201"))
        self.assertFalse(process_next_master_refresh(self.db, jev, "20261201"))

        open_cards = self.client.get("/reviews").json()
        self.assertEqual([(card["task_id"], card["decision_revision"]) for card in open_cards],
                         [(role_card["task_id"], role_card["decision_revision"])])   # 다른 갈래 카드는 그대로
        closed = self.client.get("/reviews", params={"status": "resolved"}).json()
        self.assertEqual(len(closed), 3)
        for card in closed:
            self.assertEqual(card["last_decision"]["action"], "master_refresh")
            self.assertEqual(card["card"]["client_id"], "C9001")
            self.assertEqual(card["source_revision"], 1)   # 행 revision은 올리지 않는다
        row = self.client.get("/normalization/rows/V9999-003").json()
        self.assertEqual(row["result"]["branches"]["role"]["issues"][0]["target"], "영문 약칭 확인")
        with self.db.transaction(write=False) as conn:
            alias = conn.execute(
                "SELECT client_id, origin FROM dictionary.rule_version WHERE entity_type = 'client' AND alias_key = '뉴테크'"
            ).fetchone()
            jobs = conn.execute(
                "SELECT status FROM ops.refresh_job WHERE trigger_type = 'MASTER_CHANGE'").fetchall()
        self.assertEqual((alias["client_id"], alias["origin"]), ("C9001", "jev"))   # Jev 0.95 이상이라 사전에도
        self.assertEqual([job["status"] for job in jobs], ["done"])
        changes = self.client.get("/changes", params={"action": "master_refresh"}).json()["changes"]
        self.assertEqual(len(changes), 3)
        everything = self.client.get("/changes", params={"limit": 200}).json()["changes"]
        self.assertEqual([c for c in everything if c["action"] == "auto_confirm" and c["branch"] == "client_project"],
                         [])   # 재판정으로 닫힌 칸을 자동 확정으로 한 번 더 세지 않는다

    def test_tech_master_create_keeps_card_when_still_unsure(self):
        self.submit(dict(FIRST_ROW, tech="코틀린 멀티플랫폼"))
        self.process()
        card, = self.client.get("/reviews").json()
        self.assertEqual(card["branch"], "tech")
        self._add_master("tech", "S9001")
        self.assertEqual(enqueue_master_refresh_jobs(self.db), 1)
        self.assertTrue(process_next_master_refresh(self.db, ask_jev, "20261201"))   # 이번에도 판단 불가
        again, = self.client.get("/reviews").json()
        self.assertEqual((again["task_id"], again["decision_revision"]), (card["task_id"], card["decision_revision"]))
        self.assertIsNone(again["last_decision"])   # 보던 카드는 바뀌지 않는다
        self.assertFalse(process_next_master_refresh(self.db, ask_jev, "20261201"))

    def _tech_card_with_java(self):
        self.submit(dict(FIRST_ROW, tech="Java, 코틀린 멀티플랫폼"))
        self.process()
        card, = self.client.get("/reviews").json()
        self.assertEqual(card["branch"], "tech")
        self.assertEqual([item["id"] for item in card["card"]["confirmed"]], ["S0041"])
        self._add_master("tech", "S9001")
        self.assertEqual(enqueue_master_refresh_jobs(self.db), 1)
        return card

    def _rejudged_tech(self, ids):
        def fake(row, profile, resources, ask_jev, branches, **_):
            confirmed = [{"id": item_id, "name": item_id, "prob": 0.97, "via": "jev"} for item_id in ids]
            return {"row_id": row["row_id"], "common": {},
                    "branches": {"tech": {"raw": row["tech"], "confirmed": confirmed, "issues": [], "dropped": []}}}
        return patch("app.services.master_refresh.normalize_project_row", side_effect=fake)

    def test_master_refresh_keeps_card_when_confirmed_tech_would_change(self):
        card = self._tech_card_with_java()
        with self._rejudged_tech(["S9001"]):   # 다시 판정에서 이미 확정된 Java가 빠짐
            self.assertTrue(process_next_master_refresh(self.db, ask_jev, "20261201"))
        again, = self.client.get("/reviews").json()
        self.assertEqual((again["task_id"], again["decision_revision"]), (card["task_id"], card["decision_revision"]))

    def test_master_refresh_keeps_previously_confirmed_tech(self):
        card = self._tech_card_with_java()
        with self._rejudged_tech(["S0041", "S9001"]):
            self.assertTrue(process_next_master_refresh(self.db, ask_jev, "20261201"))
        self.assertEqual(self.client.get("/reviews").json(), [])
        tech = self.client.get("/normalization/rows/" + FIRST_ROW["row_id"]).json()["result"]["branches"]["tech"]
        self.assertEqual([item["id"] for item in tech["confirmed"]], ["S0041", "S9001"])
        self.assertEqual(tech["confirmed"][0], card["card"]["confirmed"][0])   # 처음 확정 그대로

    def test_master_refresh_stops_when_another_worker_took_the_job(self):
        def jev(state, questions):
            if "client" in questions:
                with self.db.transaction() as conn:   # 임대가 끝나 다른 워커가 다시 잡은 상황
                    conn.execute("UPDATE ops.refresh_job SET attempt_count = attempt_count + 1 WHERE trigger_type = 'MASTER_CHANGE'")
                labels = [label for label in questions["client"]["criteria"] if label.endswith(" 뉴테크")]
                choice = labels[0] if labels else "목록에 없음"
                return {"client": {"choice": choice, "probabilities": {choice: 0.97}}}
            return ask_jev(state, questions)

        self.submit(dict(FIRST_ROW, client="뉴테크", period="20180101 - 20180630"))
        self.assertTrue(process_next(self.db, RESOURCES, jev, "20261201"))
        card, = self.client.get("/reviews").json()
        self._add_master("client", "C9001")
        self.assertEqual(enqueue_master_refresh_jobs(self.db), 1)
        self.assertTrue(process_next_master_refresh(self.db, jev, "20261201"))
        again, = self.client.get("/reviews").json()
        self.assertEqual(again["decision_revision"], card["decision_revision"])   # 이전 워커는 쓰지 않는다
        with self.db.transaction(write=False) as conn:
            job = conn.execute("SELECT status FROM ops.refresh_job WHERE trigger_type = 'MASTER_CHANGE'").fetchone()
        self.assertEqual(job["status"], "running")   # 새 워커 몫을 done으로 바꾸지 않는다

    def _new_client_jev(self, fail_project=None):
        def jev(state, questions):
            if "client" in questions:
                if fail_project and state.get("프로젝트명") == fail_project:
                    raise RuntimeError("이 카드만 Jev 오류")
                labels = [label for label in questions["client"]["criteria"] if label.endswith(" 뉴테크")]
                choice = labels[0] if labels else "목록에 없음"
                return {"client": {"choice": choice, "probabilities": {choice: 0.97}}}
            return ask_jev(state, questions)
        return jev

    def _reopen(self, branch):
        response = self.client.post("/reviews", json={"row_id": FIRST_ROW["row_id"], "source_revision": 1, "branch": branch})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_master_refresh_leaves_card_opened_by_admin(self):
        self.submit(FIRST_ROW)
        self.process()
        card = self._reopen("client_project")   # 자동 확정된 칸을 관리자가 확인하려고 연 카드
        self._add_master("client", "C9001")
        self.assertEqual(enqueue_master_refresh_jobs(self.db), 1)
        self.assertTrue(process_next_master_refresh(self.db, self._new_client_jev(), "20261201"))
        again, = self.client.get("/reviews").json()
        self.assertEqual((again["task_id"], again["decision_revision"]), (card["task_id"], card["decision_revision"]))
        self.assertEqual(again["card"]["project_id"], "P1")

    def test_master_refresh_goes_on_after_one_card_fails(self):
        jev = self._new_client_jev(fail_project="실패할 이력")
        self.submit(dict(FIRST_ROW, client="뉴테크", period="20180101 - 20180630", project_name="실패할 이력"),
                    dict(FIRST_ROW, row_id="V9999-002", client="뉴테크", period="20180701 - 20181231"))
        self.assertTrue(process_next(self.db, RESOURCES, self._new_client_jev(), "20261201"))
        self.assertTrue(process_next(self.db, RESOURCES, self._new_client_jev(), "20261201"))
        self._add_master("client", "C9001")
        self.assertEqual(enqueue_master_refresh_jobs(self.db), 1)
        self.assertTrue(process_next_master_refresh(self.db, jev, "20261201", retry_backoff_seconds=0))
        still, = self.client.get("/reviews").json()
        self.assertEqual(still["row_id"], FIRST_ROW["row_id"])   # 실패한 카드만 남고 뒤 카드는 닫힘
        with self.db.transaction(write=False) as conn:
            job = conn.execute("SELECT status, attempt_count FROM ops.refresh_job WHERE trigger_type = 'MASTER_CHANGE'").fetchone()
        self.assertEqual((job["status"], job["attempt_count"]), ("running", 1))   # 재시도로 돌림

    def test_changes_keep_auto_confirm_of_card_opened_by_admin(self):
        self.submit(FIRST_ROW)
        self.process()
        card = self._reopen("client_project")
        self.assertEqual(self.decide(card, action="approve", project_id="P2").status_code, 200)
        changes = self.client.get("/changes", params={"limit": 200}).json()["changes"]
        auto, = [c for c in changes if c["action"] == "auto_confirm" and c["branch"] == "client_project"]
        self.assertIn("P1", [item["id"] for item in auto["results"]])   # 처음 자동 확정 그대로
        review, = [c for c in changes if c["action"] == "approve"]
        self.assertIn("P2", [item["id"] for item in review["results"]])

    def test_second_worker_waits_while_same_kind_is_running(self):
        self._add_master("client", "C9001")
        self.assertEqual(enqueue_master_refresh_jobs(self.db), 1)
        self.assertIsNotNone(claim_master_jobs(self.db))   # 워커 A
        self._add_master("tech", "S9001")
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO master.change_log (entity, entity_key, change, status, changed_at)
                   VALUES ('client', 'R9001', 'create', 'applied', now())""")   # 고객사 추가가 하나 더
        self.assertEqual(enqueue_master_refresh_jobs(self.db), 2)
        entity, jobs = claim_master_jobs(self.db)   # 워커 B는 기술만 잡는다
        self.assertEqual((entity, len(jobs)), ("tech", 1))
        self.assertIsNone(claim_master_jobs(self.db))

    def test_master_refresh_skips_card_answered_meanwhile(self):
        def jev(state, questions):
            if "client" in questions:
                labels = [label for label in questions["client"]["criteria"] if label.endswith(" 뉴테크")]
                choice = labels[0] if labels else "목록에 없음"
                return {"client": {"choice": choice, "probabilities": {choice: 0.97}}}
            return ask_jev(state, questions)

        self.submit(dict(FIRST_ROW, client="뉴테크", period="20180101 - 20180630"))
        self.assertTrue(process_next(self.db, RESOURCES, jev, "20261201"))
        card, = self.client.get("/reviews").json()
        self._add_master("client", "C9001")
        self.assertEqual(enqueue_master_refresh_jobs(self.db), 1)
        original = jev

        def answer_first(state, questions):
            # 다시 판정하는 사이 User2가 먼저 답한 경우
            if "client" in questions and not getattr(answer_first, "done", False):
                answer_first.done = True
                self.assertEqual(self.decide(card, action="approve", client_id="C9", pre_hire=True).status_code, 200)
            return original(state, questions)

        self.assertTrue(process_next_master_refresh(self.db, answer_first, "20261201"))
        resolved, = self.client.get("/reviews", params={"status": "resolved"}).json()
        self.assertEqual(resolved["last_decision"]["action"], "approve")
        self.assertEqual(resolved["card"]["client_id"], "C9")   # User2 답이 남는다

    def _delete_test_masters(self):
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM master.change_log WHERE entity_key = 'P9002'")
            conn.execute("DELETE FROM master.project WHERE project_id = 'P9002'")

    def test_approval_syncs_canonical_rds_tables_v6_alias_and_v8_duration(self):
        with self.db.transaction(write=False) as conn:
            before_cat = conn.execute("SELECT revision FROM dictionary.catalog WHERE catalog_id = 1").fetchone()["revision"]

        self.submit(dict(FIRST_ROW, role="영문 약칭 확인"))
        self.process()
        card, = self.client.get("/reviews").json()
        resp = self.decide(card, action="approve", item_ids=["R0003"], register_alias=True)
        self.assertEqual(resp.status_code, 200, resp.text)

        with self.db.transaction(write=False) as conn:
            person = conn.execute("SELECT person_id FROM identity.person WHERE person_id = %s", (PERSON_ID,)).fetchone()
            self.assertIsNotNone(person)

            src_row = conn.execute('SELECT row_id, source_revision FROM source."row" WHERE row_id = %s', (FIRST_ROW["row_id"],)).fetchone()
            self.assertEqual((src_row["row_id"], src_row["source_revision"]), (FIRST_ROW["row_id"], 1))

            career = conn.execute(
                "SELECT review_status, duration_months FROM work.career WHERE row_id = %s AND source_revision = 1",
                (FIRST_ROW["row_id"],),
            ).fetchone()
            self.assertEqual(career["review_status"], "approved")
            self.assertGreater(career["duration_months"], 0)

            part = conn.execute(
                """SELECT participation_id, project_id, client_id, domain_id, program_id, duration_months
                   FROM final.participation WHERE person_id = %s""",
                (PERSON_ID,),
            ).fetchone()
            self.assertEqual((part["participation_id"], part["project_id"], part["client_id"], part["domain_id"], part["program_id"]),
                             (FIRST_ROW["row_id"], "P1", "C1", "D1", "B1"))
            self.assertGreater(part["duration_months"], 0)  # V8 trg_fill_duration_months 트리거 검증

            roles = [r["role_id"] for r in conn.execute("SELECT role_id FROM final.segment_role WHERE row_id = %s", (FIRST_ROW["row_id"],)).fetchall()]
            techs = [r["tech_id"] for r in conn.execute("SELECT tech_id FROM final.segment_tech WHERE row_id = %s", (FIRST_ROW["row_id"],)).fetchall()]
            self.assertEqual(roles, ["R0003"])
            self.assertEqual(techs, ["S0041"])

            outbox = conn.execute(
                "SELECT aggregate, event_type, aggregate_id FROM ops.outbox WHERE person_id = %s ORDER BY created_at, aggregate",
                (PERSON_ID,),
            ).fetchall()
            self.assertEqual(
                {(o["aggregate"], o["event_type"], o["aggregate_id"]) for o in outbox},
                {("participation", "UPSERT", FIRST_ROW["row_id"]), ("person_tech", "UPSERT", f"{PERSON_ID}:S0041")},
            )

            rv = conn.execute(
                "SELECT alias_text, role_id, origin FROM dictionary.rule_version WHERE entity_type = 'role' AND origin = 'user2'"
            ).fetchone()
            self.assertEqual((rv["alias_text"], rv["role_id"], rv["origin"]), ("영문 약칭 확인", "R0003", "user2"))

            after_cat = conn.execute("SELECT revision FROM dictionary.catalog WHERE catalog_id = 1").fetchone()["revision"]
            self.assertEqual(after_cat, before_cat + 1)

    def test_dsn_encodes_special_password_and_fails_in_live_without_db_env(self):
        with patch.dict(os.environ, {
            "JEVE_DATABASE_URL": "",
            "DATABASE_URL": "",
            "SPRING_DATASOURCE_URL": "jdbc:postgresql://rds.example.internal:5432/jeve",
            "PGUSER": "jeve_app",
            "PGPASSWORD": "p@ss:w/rd?#%",
            "PGSSLMODE": "require",
        }, clear=False):
            self.assertEqual(
                dsn_from_env(),
                "postgresql://jeve_app:p%40ss%3Aw%2Frd%3F%23%25@rds.example.internal:5432/jeve?sslmode=require",
            )
        with patch.dict(os.environ, {
            "JEVE_API_MODE": "live",
            "JEVE_DATABASE_URL": "",
            "DATABASE_URL": "",
            "SPRING_DATASOURCE_URL": "",
            "PGHOST": "",
        }, clear=False):
            with self.assertRaises(RuntimeError):
                dsn_from_env()

    def test_person_upsert_preserves_existing_real_name_and_dates(self):
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO identity.person (person_id, person_name, start_year, ax_start_year, revision)
                   VALUES (%s, '홍길동', '2018-03-01', '2020-01-01', 5)""",
                (PERSON_ID,),
            )
        # 이름과 start_year가 없는 프로필을 접수해도 기존 실명·입사일이 덮어쓰이지 않고 revision도 유지됨
        self.submit(FIRST_ROW)
        with self.db.transaction(write=False) as conn:
            row = conn.execute(
                "SELECT person_name, start_year, ax_start_year, revision FROM identity.person WHERE person_id = %s",
                (PERSON_ID,),
            ).fetchone()
        self.assertEqual(row["person_name"], "홍길동")
        self.assertEqual(row["start_year"].isoformat(), "2018-03-01")
        self.assertEqual(row["ax_start_year"].isoformat(), "2020-01-01")
        self.assertEqual(row["revision"], 5)

    def test_final_sync_flag_preserves_existing_final_and_emits_delete_when_enabled(self):
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO identity.person (person_id, person_name, start_year, ax_start_year)
                   VALUES (%s, '기존인력', '2019-01-01', '2020-01-01')""",
                (PERSON_ID,),
            )
            conn.execute(
                """INSERT INTO final.participation
                     (participation_id, person_id, pre_hire, project_id, program_id, client_id, domain_id,
                      period_start, period_end, duration_months, period_end_type, publish_revision)
                   VALUES ('V9999-LEGACY', %s, FALSE, 'P2', NULL, 'C1', 'D1',
                           '2024-03-01', '2024-06-30', 4, 'recorded', 1)""",
                (PERSON_ID,),
            )

        # JEVE_SYNC_FINAL_RDS=false일 때는 기존 final.participation이 그대로 유지됨
        with patch.dict(os.environ, {"JEVE_SYNC_FINAL_RDS": "false"}):
            self.submit(FIRST_ROW)
            self.process()
        with self.db.transaction(write=False) as conn:
            ids = [r["participation_id"] for r in conn.execute(
                "SELECT participation_id FROM final.participation WHERE person_id = %s", (PERSON_ID,)
            ).fetchall()]
        self.assertEqual(ids, ["V9999-LEGACY"])

        # JEVE_SYNC_FINAL_RDS=true로 전환해 재계산하면 사라진 기존 참여에 대한 DELETE가 ops.outbox에 기록됨
        from app.services.publication import rebuild_participations
        with patch.dict(os.environ, {"JEVE_SYNC_FINAL_RDS": "true"}):
            with self.db.transaction() as conn:
                rebuild_participations(conn, PERSON_ID)
        with self.db.transaction(write=False) as conn:
            outbox = [
                (r["event_type"], r["aggregate_id"])
                for r in conn.execute(
                    "SELECT event_type, aggregate_id FROM ops.outbox WHERE person_id = %s ORDER BY event_id",
                    (PERSON_ID,),
                ).fetchall()
            ]
        self.assertIn(("DELETE", "V9999-LEGACY"), outbox)

    def test_concurrent_rebuild_participations_serializes_cleanly(self):
        import concurrent.futures

        from app.services.publication import rebuild_participations

        self.submit(FIRST_ROW)
        self.process()

        def run_rebuild():
            with self.db.transaction() as conn:
                rebuild_participations(conn, PERSON_ID)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(run_rebuild)
            f2 = pool.submit(run_rebuild)
            f1.result()
            f2.result()

        with self.db.transaction(write=False) as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM final.participation WHERE person_id = %s", (PERSON_ID,)
            ).fetchone()["cnt"]
        self.assertEqual(count, 1)

    def test_person_tech_sync_and_outbox_events(self):
        """참여 확정·변경·삭제 및 held_tech 변경 시 final.person_tech와 ops.outbox가 동기화된다 (#57)."""
        p1_row = dict(FIRST_ROW, row_id="V9999-001", tech="Java")
        p2_row = dict(FIRST_ROW, row_id="V9999-002", project_name="SKT 망 고도화", period="20240301 - 20240630", tech="Java")
        p3_row = dict(FIRST_ROW, row_id="V9999-003", client="SK하이닉스", project_name="하이닉스 MES 구축",
                      period="20240101 - 20240630", tech="Java")

        def ask_by_project(state, questions):
            if "client" in questions:
                opt = "C2 SK하이닉스"
                return {"client": {"choice": opt, "probabilities": {opt: 0.9}}}
            if "project" in questions:
                name = state.get("프로젝트명", "")
                if "망 고도화" in name:
                    opt = "P2 SKT 망 고도화"
                elif "MES" in name:
                    opt = "P3 하이닉스 MES 구축"
                else:
                    opt = "P1 SKT 상담 AI 도입"
                return {"project": {"choice": opt, "probabilities": {opt: 0.9}}}
            return quiet_dry_run(state, questions)

        rds_resources = load_resources_from_rds(self.db)
        # 3개 서로 다른 프로젝트에서 Java 사용(project_count=3 -> '중') + held_tech에 Oracle 선언(declared=True, '하')
        body = dict(profile(p1_row, p2_row, p3_row), held_tech=[{"tech": "Oracle"}])
        self.assertEqual(self.client.put(PROFILE_PATH, json=body).status_code, 202)
        for _ in range(3):
            self.assertTrue(process_next(self.db, rds_resources, ask_by_project, "20261201"))

        with self.db.transaction(write=False) as conn:
            pt = {
                r["tech_id"]: dict(r)
                for r in conn.execute(
                    "SELECT tech_id, proficiency, project_count, declared, publish_revision "
                    "FROM final.person_tech WHERE person_id = %s",
                    (PERSON_ID,),
                ).fetchall()
            }
            outbox_after_3 = conn.execute(
                "SELECT aggregate_id, event_type, publish_revision, payload "
                "FROM ops.outbox WHERE aggregate = 'person_tech' AND person_id = %s ORDER BY created_at, publish_revision",
                (PERSON_ID,),
            ).fetchall()

        self.assertEqual(set(pt.keys()), {"S0041", "S0070"})
        self.assertEqual(pt["S0041"]["proficiency"], "중")
        self.assertEqual(pt["S0041"]["project_count"], 3)
        self.assertFalse(pt["S0041"]["declared"])
        self.assertEqual(pt["S0070"]["proficiency"], "하")
        self.assertEqual(pt["S0070"]["project_count"], 0)
        self.assertTrue(pt["S0070"]["declared"])
        self.assertEqual(pt["S0070"]["publish_revision"], 1)
        self.assertTrue(any(e["aggregate_id"] == f"{PERSON_ID}:S0041" and e["event_type"] == "UPSERT" for e in outbox_after_3))
        self.assertTrue(any(e["aggregate_id"] == f"{PERSON_ID}:S0070" and e["event_type"] == "UPSERT" for e in outbox_after_3))

        # 변경 없이 rebuild_participations 재실행 시 중복 outbox 이벤트 없음
        from app.services.publication import rebuild_participations
        with self.db.transaction() as conn:
            rebuild_participations(conn, PERSON_ID)
        with self.db.transaction(write=False) as conn:
            outbox_noop = conn.execute(
                "SELECT COUNT(*) AS cnt FROM ops.outbox WHERE aggregate = 'person_tech' AND person_id = %s",
                (PERSON_ID,),
            ).fetchone()["cnt"]
        self.assertEqual(outbox_noop, len(outbox_after_3))

        # 모든 프로젝트 행 제거 시 Java는 DELETE 이벤트와 함께 제거되고 declared Oracle은 유지됨
        body_empty_projects = dict(profile(), held_tech=[{"tech": "Oracle"}])
        self.assertEqual(self.client.put(PROFILE_PATH, json=body_empty_projects).status_code, 202)
        with self.db.transaction(write=False) as conn:
            pt_after_del = {
                r["tech_id"]: dict(r)
                for r in conn.execute(
                    "SELECT tech_id, proficiency, project_count, declared, publish_revision "
                    "FROM final.person_tech WHERE person_id = %s",
                    (PERSON_ID,),
                ).fetchall()
            }
            del_events = conn.execute(
                "SELECT aggregate_id, event_type FROM ops.outbox "
                "WHERE aggregate = 'person_tech' AND person_id = %s AND event_type = 'DELETE'",
                (PERSON_ID,),
            ).fetchall()
        self.assertEqual(set(pt_after_del.keys()), {"S0070"})
        self.assertEqual([(e["aggregate_id"], e["event_type"]) for e in del_events], [(f"{PERSON_ID}:S0041", "DELETE")])

        # held_tech만 빈 배열로 바꿔 재제출하면 declared Oracle도 즉시 삭제되고 DELETE 발행
        body_clear_held = dict(profile(), held_tech=[])
        self.assertEqual(self.client.put(PROFILE_PATH, json=body_clear_held).status_code, 202)
        with self.db.transaction(write=False) as conn:
            pt_final = conn.execute(
                "SELECT COUNT(*) AS cnt FROM final.person_tech WHERE person_id = %s", (PERSON_ID,)
            ).fetchone()["cnt"]
            oracle_del = conn.execute(
                "SELECT COUNT(*) AS cnt FROM ops.outbox "
                "WHERE aggregate = 'person_tech' AND aggregate_id = %s AND event_type = 'DELETE'",
                (f"{PERSON_ID}:S0070",),
            ).fetchone()["cnt"]
        self.assertEqual(pt_final, 0)
        self.assertEqual(oracle_del, 1)

    def test_final_approval_reused_when_snapshot_unchanged(self):
        """다른 행 승인이나 사전 버전 증가 뒤 재계산돼도 스냅샷이 같은 행은 final.approval을 재사용한다 (#57)."""
        self.submit(FIRST_ROW)
        self.process()
        with self.db.transaction(write=False) as conn:
            first_approvals = conn.execute(
                "SELECT approval_id FROM final.approval WHERE row_id = %s", (FIRST_ROW["row_id"],)
            ).fetchall()
            first_career = conn.execute(
                "SELECT revision, evaluated_catalog_revision FROM work.career WHERE row_id = %s", (FIRST_ROW["row_id"],)
            ).fetchone()
        self.assertEqual(len(first_approvals), 1)

        # 다른 작업으로 dictionary.catalog.revision이 증가한 상태에서 두 번째 행 추가로 rebuild_participations 발생
        with self.db.transaction() as conn:
            conn.execute("UPDATE dictionary.catalog SET revision = revision + 1 WHERE catalog_id = 1")
        self.submit(FIRST_ROW, SECOND_ROW)
        self.process()
        with self.db.transaction(write=False) as conn:
            after_approvals = conn.execute(
                "SELECT approval_id FROM final.approval WHERE row_id = %s", (FIRST_ROW["row_id"],)
            ).fetchall()
            after_career = conn.execute(
                "SELECT revision, evaluated_catalog_revision FROM work.career WHERE row_id = %s", (FIRST_ROW["row_id"],)
            ).fetchone()
        self.assertEqual(len(after_approvals), 1)
        self.assertEqual(after_approvals[0]["approval_id"], first_approvals[0]["approval_id"])
        self.assertEqual(after_career["revision"], first_career["revision"])
        self.assertEqual(after_career["evaluated_catalog_revision"], first_career["evaluated_catalog_revision"])

    def test_new_profile_with_held_tech_syncs_person_tech_immediately(self):
        """신규 프로필이 프로젝트 없이 held_tech만 갖고 들어와도 final.person_tech와 ops.outbox에 즉시 반영된다 (#57)."""
        resp = self.client.put(
            "/normalization/profiles/V9998",
            json={"person_id": "V9998", "ax_start_year": "20200101", "project": [], "held_tech": [{"tech": "Oracle"}]},
        )
        self.assertEqual(resp.status_code, 202, resp.text)
        self.assertEqual(resp.json()["profile_revision"], 1)

        with self.db.transaction(write=False) as conn:
            rows = conn.execute(
                "SELECT tech_id, proficiency, project_count, declared, publish_revision "
                "FROM final.person_tech WHERE person_id = 'V9998'"
            ).fetchall()
            outbox = conn.execute(
                "SELECT aggregate_id, event_type FROM ops.outbox WHERE aggregate = 'person_tech' AND person_id = 'V9998'"
            ).fetchall()
        self.assertEqual(
            [(r["tech_id"], r["proficiency"], r["project_count"], r["declared"], r["publish_revision"]) for r in rows],
            [("S0070", "하", 0, True, 1)],
        )
        self.assertEqual([(o["aggregate_id"], o["event_type"]) for o in outbox], [("V9998:S0070", "UPSERT")])


@unittest.skipUnless(TestClient, "API 의존성이 필요합니다.")
class SessionAsOfTest(unittest.TestCase):
    """JEVE_AS_OF를 DB 접속 설정값 jeve.as_of로 넘김 (#66, jeve-server#139 V9 work.as_of_date)."""

    def test_options_follow_jeve_as_of(self):
        from app.db import session_options
        with patch.dict(os.environ, {"JEVE_AS_OF": ""}):
            self.assertEqual(session_options(), {})
        with patch.dict(os.environ, {"JEVE_AS_OF": " 20261201 "}):
            self.assertEqual(session_options(), {"options": "-c jeve.as_of=20261201"})
        for bad in ("2026-12-01", "20261301", "2026120", "20261201 -c x=1", "2026121\uff19"):
            with patch.dict(os.environ, {"JEVE_AS_OF": bad}), self.assertRaises(ValueError):
                session_options()

    @unittest.skipUnless(PG_READY, "JEVE_TEST_DATABASE_URL이 필요합니다.")
    def test_connections_carry_as_of(self):
        sep = "&" if "?" in TEST_DSN else "?"
        dsn_with_timeout = f"{TEST_DSN}{sep}options=-c%20statement_timeout%3D5000"
        with patch.dict(os.environ, {"JEVE_AS_OF": "20261201"}):
            db = Database(dsn_with_timeout, min_size=1, max_size=1)
        try:
            with db.transaction(write=False) as conn:
                row = conn.execute(
                    "SELECT current_setting('jeve.as_of', true) AS v,"
                    " work.as_of_date() AS d,"
                    " current_setting('statement_timeout') AS st"
                ).fetchone()
            self.assertEqual(row["v"], "20261201")
            self.assertEqual(str(row["d"]), "2026-12-01")  # 트리거가 쓰는 기준일
            self.assertEqual(row["st"], "5s")  # 기존 DSN options 보존
        finally:
            db.close()


@unittest.skipUnless(TestClient, "API 의존성이 필요합니다.")
class MasterCheckInterval(unittest.TestCase):
    def test_bad_values_fall_back_to_ten_seconds(self):
        for text in ("", "  ", "abc", "0", "-1", "inf", "nan"):
            with self.subTest(text=text), patch.dict(os.environ, {"JEVE_MASTER_CHECK_SECONDS": text}):
                self.assertEqual(master_check_interval(), 10.0)
        with patch.dict(os.environ, {"JEVE_MASTER_CHECK_SECONDS": "2.5"}):
            self.assertEqual(master_check_interval(), 2.5)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JEVE_MASTER_CHECK_SECONDS", None)
            self.assertEqual(master_check_interval(), 10.0)

