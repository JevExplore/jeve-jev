"""API와 기존 정규화 엔진의 경계에서 상태 변경을 검사한다."""
import io
import json
import os
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import Mock, patch

from jev_loop.run import quiet_dry_run
from tests.test_jev_loop_project_row import RESOURCES, ROW

if find_spec("fastapi") and find_spec("botocore") and (find_spec("httpx") or find_spec("httpx2")):
    from fastapi.testclient import TestClient

    from botocore.exceptions import ClientError

    from app.db import Database
    from app.main import create_app
    from app.s3_source import poll_sqs
    from app.services.normalization import ingest_profile
    from app.workers import api_mode, claim_job, database_from_env, finish_job, process_next
else:
    TestClient = None


PERSON_ID = "V9999"
FIRST_ROW = dict(ROW, role="PM", tech="Java")
SECOND_ROW = dict(FIRST_ROW, row_id="V9999-002", period="20240701 - 20240831")
PROFILE_PATH = "/normalization/profiles/" + PERSON_ID
PARTICIPATIONS_PATH = f"/normalization/people/{PERSON_ID}/participations"


def profile(*rows):
    return {"person_id": PERSON_ID, "ax_start_year": "20200101", "project": list(rows)}


def ask_jev(state, questions):
    if "project" in questions:
        option = "P1 SKT 상담 AI 도입"
        return {"project": {"choice": option, "probabilities": {option: 0.9}}}
    return quiet_dry_run(state, questions)


@unittest.skipUnless(TestClient, "API 의존성과 httpx를 설치하면 실행합니다.")
class FastApiFlow(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(Path(directory.name) / "api.sqlite3")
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
        return self.client.get("/normalization/outbox", params={"after": after}).json()["events"]

    def participations(self):
        return self.client.get(PARTICIPATIONS_PATH).json()["participations"]

    def decide(self, card, **values):
        return self.client.post(f"/reviews/{card['task_id']}/decision", json={
            "decision_revision": card["decision_revision"], "actor": "reviewer", **values,
        })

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

    def test_demo_database_is_separate_even_for_an_explicit_dry_run(self):
        demo_file = self.db.path.with_name("demo.sqlite3")
        with patch.dict(os.environ, {
            "JEVE_API_MODE": "live", "JEVE_API_DB": str(self.db.path), "JEVE_API_DEMO_DB": str(demo_file),
        }):
            self.assertEqual(database_from_env().path, self.db.path)
            self.assertEqual(database_from_env(api_mode(dry_run=True)).path, demo_file)
            with patch.dict(os.environ, {"JEVE_API_DEMO_DB": str(self.db.path)}):
                with self.assertRaises(ValueError):
                    database_from_env(api_mode(dry_run=True))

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

    def test_graph_batch_contains_both_events_when_participation_id_changes(self):
        self.submit(SECOND_ROW)
        self.process()
        endpoint = "/normalization/outbox/batches"
        first = self.client.get(endpoint, params={"limit": 1}).json()
        self.assertEqual(first["batches"][0]["events"][0]["participation_id"], "V9999-002")

        self.submit(FIRST_ROW, SECOND_ROW)
        self.process()
        merged = self.client.get(endpoint, params={"after": first["next_after"], "limit": 1}).json()
        batch, = merged["batches"]
        removed, inserted = batch["events"]
        self.assertEqual((removed["event_type"], removed["participation_id"]), ("DELETE", "V9999-002"))
        self.assertEqual((inserted["event_type"], inserted["participation_id"]), ("UPSERT", "V9999-001"))
        self.assertEqual(inserted["payload"]["source_row_ids"], ["V9999-001", "V9999-002"])
        replay = self.client.get(endpoint, params={"after": removed["event_id"], "limit": 1}).json()
        self.assertEqual(replay, merged)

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
            connection.execute("""INSERT INTO dictionary_rules (kind, alias_key, item_id, origin, status, reason)
                                  VALUES ('role', '영문 약칭 확인', NULL, 'jev', 'blocked', '코드가 갈림')""")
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

    # ------------------------------------------------------------ #38 관리자 홈 요약, 처리 내역, 사전
    def test_dashboard_summary_and_changes(self):
        self.submit(FIRST_ROW, dict(SECOND_ROW, role="영문 약칭 확인"))
        self.process()
        self.process()
        summary = self.client.get("/dashboard/summary").json()
        self.assertEqual(summary["rows"], {"total": 2, "in_progress": 0, "auto": 1, "reviewed": 0, "pending": 1})
        self.assertEqual(summary["pending_by_branch"], {"client_project": 0, "tech": 0, "role": 1})
        self.assertEqual(summary["repeated_notations"], [{"branch": "role", "text": "영문 약칭 확인", "count": 1}])
        self.assertEqual(len(summary["daily_approvals"]), 7)
        self.assertEqual(summary["oldest_waiting_days"], 0)

        card, = self.client.get("/reviews").json()
        self.assertEqual(self.decide(card, action="approve", item_ids=["R0003"], register_alias=True).status_code, 200)
        summary = self.client.get("/dashboard/summary").json()
        self.assertEqual((summary["rows"]["reviewed"], summary["rows"]["pending"]), (1, 0))
        self.assertEqual(summary["daily_approvals"][-1]["approved"], 1)

        changes = self.client.get("/changes", params={"limit": 50}).json()["changes"]
        sources = {(c["source"], c["action"]) for c in changes}
        self.assertTrue({("review", "approve"), ("dictionary", "alias_add"), ("auto", "auto_confirm")} <= sources)
        review = next(c for c in changes if c["source"] == "review")
        self.assertEqual((review["actor"], review["results"]), ("reviewer", [{"id": "R0003", "name": "개발자"}]))
        first = self.client.get("/changes", params={"limit": 1}).json()
        rest = self.client.get("/changes", params={"limit": 50, "before": first["next_before"]}).json()["changes"]
        self.assertEqual(len(first["changes"]) + len(rest), len(changes))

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
        cursor = first.headers["X-Next-Cursor"]
        card, = first.json()
        self.assertEqual(self.decide(card, action="approve", item_ids=["R0003"]).status_code, 200)   # 앞 카드가 처리됨
        second = self.client.get("/reviews", params={"limit": 1, "cursor": cursor})
        third = self.client.get("/reviews", params={"limit": 1, "cursor": second.headers["X-Next-Cursor"]})
        self.assertEqual([c["row_id"] for c in second.json() + third.json()], ["V9999-002", "V9999-003"])
        self.assertNotIn("X-Next-Cursor", third.headers)
        self.assertEqual(self.client.get("/reviews", params={"cursor": "bad"}).status_code, 422)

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
