"""고객사 → 프로젝트 갈래 테스트. 실제 Jev는 부르지 않고 정해진 답을 돌려주는 가짜를 쓴다."""
import unittest

from jev_loop.client_project import build_client_project_masters, normalize_client_project
from jev_loop.data import parse_period
from jev_loop.project_row import normalize_project_row, parse_common
from jev_loop.prompts import NOT_LISTED, UNSURE
from tests.test_jev_loop_field import FakeJev, pick

CLIENTS = [
    {"id": "C1", "name": "SK텔레콤", "display_name": "SK텔레콤", "abbr": "SKT", "domain_id": "D1"},
    {"id": "C2", "name": "SK하이닉스", "display_name": "SK하이닉스", "domain_id": "D2"},
    {"id": "C9", "name": "SK", "display_name": "SK(주)", "domain_id": "D9"},
]
PROJECTS = [
    {"id": "P1", "name": "SKT 상담 AI 도입", "client_id": "C1", "domain_id": "D1",
     "start_date": "20240101", "end_date": "20241231"},
    {"id": "P2", "name": "SKT 망 고도화", "client_id": "C1", "domain_id": "D1",
     "start_date": "20240301", "end_date": "20240930"},
    {"id": "P3", "name": "하이닉스 MES 구축", "client_id": "C2", "domain_id": "D2",
     "start_date": "20240101", "end_date": "20241231"},
    {"id": "P9", "name": "SK(주) 통신 플랫폼 운영", "client_id": "C9", "domain_id": "D1",
     "start_date": "20240101", "end_date": "20241231"},
]
MASTERS = build_client_project_masters(CLIENTS, PROJECTS, [{"id": "B1", "project_ids": ["P1"]}])
PROFILE = {"ax_start_year": "20200101"}
DICTIONARY = {"skt": "C1", "skhy": "C2"}


def client_answer(choice, probability=0.95, others=None):
    return {"client": pick(choice, probability, others)}


def project_answer(choice, probability=0.95, others=None):
    return {"project": pick(choice, probability, others)}


def make_row(**changes):
    row = {"row_id": "V1-001", "project_name": "24년 상담AI", "domain": "통신", "client": "SKT",
           "period": "20240401 - 20240630", "achievement": "SKT 상담 AI 도입에서 모델을 운영했다."}
    row.update(changes)
    return row


def run(row, jev, profile=PROFILE, dictionary=DICTIONARY, *, masters=MASTERS, strict_project_period=False):
    return normalize_client_project(row, parse_common(row, profile), jev, masters, dictionary,
                                    strict_project_period=strict_project_period)


def reasons(result):
    return [(issue["field"], issue["reason"]) for issue in result["issues"]]


class Client(unittest.TestCase):
    def test_dictionary_client_then_project_of_that_client_in_period(self):
        jev = FakeJev(project_answer("P1 SKT 상담 AI 도입"))
        result = run(make_row(), jev)
        self.assertEqual((result["client_id"], result["project_id"], result["program_id"], result["domain_id"]),
                         ("C1", "P1", "B1", "D1"))
        self.assertEqual((result["period_start"], result["pre_hire"], result["calls"]), ("20240401", False, 1))
        options = jev.calls[0]["questions"]["project"]["criteria"]
        self.assertEqual({label for label in options if label.startswith("P")},
                         {"P1 SKT 상담 AI 도입", "P2 SKT 망 고도화"})
        self.assertIn("주요성과", jev.calls[0]["state"])
        self.assertEqual(result["issues"], [])

    def test_client_by_jev_when_not_in_dictionary(self):
        jev = FakeJev(client_answer("C1 SK텔레콤"), project_answer("P2 SKT 망 고도화"))
        result = run(make_row(client="에스케이텔레콤(주)"), jev)
        self.assertEqual((result["client_id"], result["project_id"], result["calls"]), ("C1", "P2", 2))
        self.assertEqual(jev.calls[0]["state"]["고객사"], "에스케이텔레콤(주)")

    def test_unsure_client_goes_to_user2_without_project_search(self):
        jev = FakeJev(client_answer(UNSURE, 0.7))
        result = run(make_row(client="SK"), jev)
        self.assertEqual(reasons(result), [("client", "UNSURE")])
        self.assertEqual((result["client_id"], result["project_id"], result["calls"]), (None, None, 1))

    def test_new_client_before_joining_is_registered_without_project(self):
        jev = FakeJev(client_answer(NOT_LISTED, 0.9))
        result = run(make_row(client="한국전력공사", period="20150101 - 20151231"), jev)
        self.assertEqual((result["new_client"], result["client_id"], result["project_id"]),
                         ("한국전력공사", None, None))
        self.assertEqual(reasons(result), [("client", "NEW_CLIENT")])

    def test_new_client_after_joining_goes_to_user2(self):
        jev = FakeJev(client_answer(NOT_LISTED, 0.9))
        result = run(make_row(client="한국전력공사"), jev)
        self.assertIsNone(result["new_client"])
        self.assertEqual(reasons(result), [("client", "NOT_LISTED")])

    def test_before_joining_keeps_client_only_with_client_domain(self):
        result = run(make_row(period="20150101 - 20151231"), FakeJev())
        self.assertEqual((result["pre_hire"], result["client_id"], result["domain_id"], result["project_id"],
                          result["calls"]), (True, "C1", "D1", None, 0))


class Project(unittest.TestCase):
    def test_not_listed_in_client_then_found_in_holding_changes_client(self):
        jev = FakeJev(project_answer(NOT_LISTED, 0.8), project_answer("P9 SK(주) 통신 플랫폼 운영"))
        result = run(make_row(), jev)
        self.assertEqual((result["client_id"], result["via"]["client"], result["project_id"], result["domain_id"]),
                         ("C9", "project", "P9", "D1"))
        self.assertEqual([step.get("client_id") for step in result["steps"][1:]], ["C1", "C9"])
        self.assertEqual(result["issues"], [])

    def test_not_listed_in_client_and_holding_goes_to_user2(self):
        jev = FakeJev(project_answer(NOT_LISTED, 0.8), project_answer(NOT_LISTED, 0.7))
        result = run(make_row(), jev)
        self.assertEqual(reasons(result), [("project", "NOT_LISTED")])
        self.assertEqual((result["client_id"], result["project_id"]), ("C1", None))

    def test_low_prob_project_is_issue_with_candidates_and_client_domain(self):
        jev = FakeJev(project_answer("P1 SKT 상담 AI 도입", 0.6, {"P2 SKT 망 고도화": 0.3}))
        result = run(make_row(), jev)
        issue = result["issues"][0]
        self.assertEqual((issue["reason"], issue["picked"]["id"]), ("LOW_PROB", "P1"))
        self.assertEqual([item["id"] for item in issue["candidates"]], ["P1", "P2"])
        self.assertEqual((result["project_id"], result["domain_id"]), (None, "D1"))
        self.assertEqual(len(jev.calls), 1)   # 확신이 낮으면 SK(주)로 넘어가지 않는다

    def test_no_project_in_period_uses_all_projects_of_the_client(self):
        jev = FakeJev(project_answer("P3 하이닉스 MES 구축"))
        result = run(make_row(client="SKhy", period="20250101 - 20250301"), jev)
        self.assertEqual(result["steps"][1]["scope"], "client")
        self.assertEqual(result["project_id"], "P3")

    def test_strict_row_rejects_contracts_that_only_overlap_part_of_the_period(self):
        row = make_row(period="20241230 - 20250102")
        resources = {"client_project": {"masters": MASTERS, "dictionary": DICTIONARY}}
        jev = FakeJev()
        result = normalize_project_row(row, PROFILE, resources, jev, branches=("client_project",),
                                       strict_project_period=True)["branches"]["client_project"]
        self.assertEqual(reasons(result), [("project", "PROJECT_PERIOD_CONFLICT")])
        self.assertTrue(result["is_review_needed"])
        self.assertIsNone(result["project_id"])
        self.assertEqual(jev.calls, [])

    def test_strict_period_still_checks_eligible_holding_contracts(self):
        projects = [dict(project, end_date="20250131") if project["id"] == "P9" else project
                    for project in PROJECTS]
        masters = build_client_project_masters(CLIENTS, projects, [])
        jev = FakeJev(project_answer("P9 SK(주) 통신 플랫폼 운영"))
        result = run(make_row(period="20241230 - 20250102"), jev, masters=masters, strict_project_period=True)
        self.assertEqual((result["project_id"], result["client_id"], result["calls"]), ("P9", "C9", 1))
        self.assertEqual([step["candidates"] for step in result["steps"][1:]], [0, 1])

    def test_answer_outside_options_is_limit(self):
        jev = FakeJev(project_answer("P3 하이닉스 MES 구축"))   # P3는 SK텔레콤 보기에 없다
        self.assertEqual(reasons(run(make_row(), jev)), [("project", "LIMIT")])

    def test_unreadable_period_and_missing_hire_date(self):
        result = run(make_row(period="2024.04~06"), FakeJev())
        self.assertEqual(reasons(result), [("period", "PERIOD_FORMAT")])
        self.assertIsNone(result["pre_hire"])
        result = run(make_row(), FakeJev(), profile={})
        self.assertEqual(reasons(result), [("period", "HIRE_DATE_UNKNOWN")])
        self.assertEqual(result["client_id"], "C1")

    def test_blank_client_searches_every_client_and_takes_client_from_project(self):
        jev = FakeJev(project_answer("P3 하이닉스 MES 구축"))
        result = run(make_row(client="", project_name="SKHy MES 구축"), jev)
        self.assertEqual((result["client_id"], result["project_id"], result["via"]["client"]), ("C2", "P3", "project"))
        self.assertEqual(result["steps"][1]["client_id"], "all")
        self.assertIn("고객사 SK하이닉스", jev.calls[0]["questions"]["project"]["criteria"]["P3 하이닉스 MES 구축"])

    def test_blank_client_without_project_is_client_blank_card(self):
        result = run(make_row(client=""), FakeJev(project_answer(NOT_LISTED)))
        self.assertEqual(reasons(result), [("project", "CLIENT_BLANK")])
        self.assertEqual(result["issues"][0]["detail"], "NOT_LISTED")
        self.assertIsNone(result["client_id"])

    def test_duration_only_uses_contract_length_and_finds_after_joining(self):
        jev = FakeJev(project_answer("P2 SKT 망 고도화"))
        result = run(make_row(period="0년 6개월"), jev)
        self.assertEqual((result["project_id"], result["pre_hire"], result["duration_months"]), ("P2", False, 6))
        self.assertEqual(result["steps"][1]["scope"], "length")
        self.assertEqual(sorted(jev.calls[0]["questions"]["project"]["criteria"])[:2],
                         ["P1 SKT 상담 AI 도입", "P2 SKT 망 고도화"])   # 12개월, 7개월 계약 모두 6개월 이상

    def test_duration_only_without_project_is_duration_card(self):
        result = run(make_row(period="1년 0개월"), FakeJev(project_answer(UNSURE), project_answer(NOT_LISTED)))
        self.assertEqual(reasons(result), [("project", "DURATION_ONLY")])
        self.assertIsNone(result["pre_hire"])

    def test_strict_duration_cannot_confirm_any_shorter_contract(self):
        for client, reason in (("SKT", "DURATION_ONLY"), ("", "CLIENT_BLANK")):
            with self.subTest(client=client):
                jev = FakeJev()
                result = run(make_row(client=client, period="1년 1개월"), jev, strict_project_period=True)
                self.assertEqual(reasons(result), [("project", reason)])
                self.assertEqual(result["issues"][0]["detail"], "PROJECT_PERIOD_CONFLICT")
                self.assertIsNone(result["project_id"])
                self.assertEqual(jev.calls, [])

    def test_parse_period(self):
        self.assertEqual(parse_period("20250901 - 20260225"), ("20250901", "20260225"))
        for broken in ("20260225 - 20250901", "2025 - 2026", "", None, "20250901"):
            self.assertIsNone(parse_period(broken), broken)


if __name__ == "__main__":
    unittest.main()
