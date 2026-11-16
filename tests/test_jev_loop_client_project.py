"""고객사 → 프로젝트 갈래 테스트. 실제 Jev는 부르지 않고 정해진 답을 돌려주는 가짜를 쓴다."""
import unittest

from jev_loop.client_project import normalize_client_project
from jev_loop.data import parse_period
from jev_loop.project_row import parse_common
from jev_loop.prompts import UNSURE

MASTERS = {
    "client_catalog": {"C1 SK텔레콤": ("C1", "약칭 SKT", "SK텔레콤"), "C2 SK하이닉스": ("C2", "약칭 SKHy", "SK하이닉스")},
    "client_name": {"C1": "SK텔레콤", "C2": "SK하이닉스"},
    "projects": [
        {"id": "P1", "name": "SKT 상담 AI 도입", "client_id": "C1", "start_date": "20240101", "end_date": "20241231"},
        {"id": "P2", "name": "SKT 망 고도화", "client_id": "C1", "start_date": "20240301", "end_date": "20240930"},
        {"id": "P3", "name": "하이닉스 MES 구축", "client_id": "C2", "start_date": "20240101", "end_date": "20241231"},
    ],
    "program_of": {"P1": "B1"},
    "domain_id": {"통신": "D1"},
}
MASTERS["project_by_id"] = {project["id"]: project for project in MASTERS["projects"]}
PROFILE = {"ax_start_year": "20200101"}


class FakeJev:
    def __init__(self, *script):
        self.script = list(script)
        self.calls = []

    def __call__(self, state, questions):
        self.calls.append({"state": state, "questions": questions})
        return self.script.pop(0)


def pick(choice, probability=0.95, others=None):
    return {"choice": choice, "probabilities": dict({choice: probability}, **(others or {}))}


def client_answer(choice, probability=0.95, others=None):
    return {"client": pick(choice, probability, others)}


def project_answer(choice, probability=0.95, others=None):
    return {"project": pick(choice, probability, others)}


def make_row(**changes):
    row = {"row_id": "V1-001", "project_name": "24년 상담AI", "domain": "통신", "client": "SKT",
           "period": "20240401 - 20240630", "achievement": "SKT 상담 AI 도입에서 모델을 운영했다."}
    row.update(changes)
    return row


def run(row, jev, masters=MASTERS, client_dictionary=None):
    return normalize_client_project(row, parse_common(row, PROFILE), jev, masters, client_dictionary or {})


def reasons(result):
    return [issue["reason"] for issue in result["issues"]]


class ClientProject(unittest.TestCase):
    def test_dictionary_client_then_project_among_client_and_period(self):
        jev = FakeJev(project_answer("P1 SKT 상담 AI 도입"))
        result = run(make_row(), jev, client_dictionary={"skt": "C1"})
        self.assertEqual((result["client_id"], result["project_id"], result["program_id"], result["domain_id"]),
                         ("C1", "P1", "B1", "D1"))
        self.assertEqual((result["period_start"], result["period_end"], result["pre_hire"]),
                         ("20240401", "20240630", False))
        self.assertEqual(result["calls"], 1)
        options = jev.calls[0]["questions"]["project"]["criteria"]
        self.assertEqual({label for label in options if label.startswith("P")},
                         {"P1 SKT 상담 AI 도입", "P2 SKT 망 고도화"})
        self.assertIn("주요성과", jev.calls[0]["state"])
        self.assertEqual(result["issues"], [])

    def test_client_by_jev_when_not_in_dictionary(self):
        jev = FakeJev(client_answer("C1 SK텔레콤"), project_answer("P2 SKT 망 고도화"))
        result = run(make_row(client="에스케이텔레콤(주)"), jev)
        self.assertEqual((result["client_id"], result["project_id"]), ("C1", "P2"))
        self.assertEqual(jev.calls[0]["state"]["고객사"], "에스케이텔레콤(주)")
        self.assertEqual(result["calls"], 2)

    def test_unsure_client_widens_project_search_and_fills_client(self):
        jev = FakeJev(client_answer(UNSURE, 0.7), project_answer("P3 하이닉스 MES 구축"))
        result = run(make_row(client="SK"), jev)
        self.assertIn("P3 하이닉스 MES 구축", jev.calls[1]["questions"]["project"]["criteria"])
        self.assertEqual((result["client_id"], result["via"]["client"]), ("C2", "project"))
        self.assertEqual(result["issues"], [])

    def test_unsure_client_and_unsure_project_both_go_to_user2(self):
        jev = FakeJev(client_answer(UNSURE, 0.7), project_answer(UNSURE, 0.6))
        result = run(make_row(client="SK"), jev)
        self.assertEqual([(issue["field"], issue["reason"]) for issue in result["issues"]],
                         [("client", "UNSURE"), ("project", "UNSURE")])
        self.assertIsNone(result["client_id"])

    def test_low_prob_project_is_issue_with_candidates(self):
        jev = FakeJev(project_answer("P1 SKT 상담 AI 도입", 0.6, {"P2 SKT 망 고도화": 0.3}))
        result = run(make_row(), jev, client_dictionary={"skt": "C1"})
        self.assertIsNone(result["project_id"])
        issue = result["issues"][0]
        self.assertEqual((issue["field"], issue["reason"], issue["picked"]["id"]), ("project", "LOW_PROB", "P1"))
        self.assertEqual([item["id"] for item in issue["candidates"]], ["P1", "P2"])

    def test_single_candidate_is_still_asked(self):
        jev = FakeJev(project_answer("P3 하이닉스 MES 구축"))
        result = run(make_row(client="SKHy"), jev, client_dictionary={"skhy": "C2"})
        self.assertEqual((result["project_id"], result["calls"]), ("P3", 1))

    def test_answer_outside_options_is_limit(self):
        jev = FakeJev(project_answer("P3 하이닉스 MES 구축"))   # P3는 SKT 후보에 없다
        result = run(make_row(), jev, client_dictionary={"skt": "C1"})
        self.assertEqual(reasons(result), ["LIMIT"])

    def test_mismatch_when_period_fallback_picks_other_client(self):
        masters = dict(MASTERS, projects=[project for project in MASTERS["projects"] if project["id"] == "P3"])
        jev = FakeJev(project_answer("P3 하이닉스 MES 구축"))
        result = run(make_row(), jev, masters, {"skt": "C1"})
        self.assertEqual(result["steps"][1]["scope"], "period")
        self.assertEqual(reasons(result), ["CLIENT_MISMATCH"])
        self.assertIsNone(result["project_id"])

    def test_pre_hire_skips_project(self):
        jev = FakeJev()
        result = run(make_row(period="20150101 - 20151231"), jev, client_dictionary={"skt": "C1"})
        self.assertEqual((result["pre_hire"], result["project_id"], result["client_id"], result["calls"]),
                         (True, None, "C1", 0))

    def test_no_candidate_and_bad_period_and_unknown_domain(self):
        result = run(make_row(period="20300101 - 20300201"), FakeJev(), client_dictionary={"skt": "C1"})
        self.assertEqual(reasons(result), ["NO_CANDIDATE"])
        result = run(make_row(period="2024.04~06", domain="없는 도메인"), FakeJev(), client_dictionary={"skt": "C1"})
        self.assertEqual(reasons(result), ["PERIOD_FORMAT", "DOMAIN_UNKNOWN"])
        self.assertIsNone(result["pre_hire"])

    def test_parse_period(self):
        self.assertEqual(parse_period("20250901 - 20260225"), ("20250901", "20260225"))
        for broken in ("20260225 - 20250901", "2025 - 2026", "", None, "20250901"):
            self.assertIsNone(parse_period(broken), broken)


if __name__ == "__main__":
    unittest.main()
