"""프로젝트 이력 한 건을 세 갈래로 나누는 진입점 테스트. 실제 Jev는 부르지 않는다."""
import threading
import unittest

from jev_loop.__main__ import format_project_row
from jev_loop.evaluate import summarize
from jev_loop.project_row import normalize_project_row, parse_common
from jev_loop.prompts import NO_MORE
from jev_loop.data import subdir
from tests.test_jev_loop_client_project import MASTERS

TECH_CATALOG = {"S0041 Java": ("S0041", "언어", "Java"), "S0070 Oracle": ("S0070", "DB", "Oracle")}
ROLE_CATALOG = {"R0001 PM": ("R0001", "Project Manager", "PM"), "R0003 개발자": ("R0003", "Developer", "개발자")}
RESOURCES = {
    "client_project": {"masters": MASTERS, "dictionary": {"skt": "C1"}},
    "tech": {"catalog": TECH_CATALOG, "dictionary": {"java": "S0041"}},
    "role": {"catalog": ROLE_CATALOG, "dictionary": {"pm": "R0001"}},
}
ROW = {"row_id": "V9999-001", "project_name": "24년 상담AI", "client": "SKT", "domain": "통신", "role": "PM, 개발",
       "tech": "Java, 오라클", "achievement": "SKT 상담 AI 도입", "period": "20240401 - 20240630"}
PROFILE = {"ax_start_year": "20200101", "job_profile": []}


class BranchAwareJev:
    """질문 종류와 원문을 보고 답한다. 갈래가 병렬로 돌아 순서를 정할 수 없어서 내용으로 답을 고른다."""

    def __init__(self):
        self.lock = threading.Lock()
        self.questions = []
        self.served_model = "jev-test"

    def __call__(self, state, questions):
        with self.lock:
            self.questions.append((tuple(questions), state.get("조각")))
        if "project" in questions:
            return {"project": {"choice": "P1 SKT 상담 AI 도입", "probabilities": {"P1 SKT 상담 AI 도입": 0.9}}}
        answer_by_piece = {"오라클": "S0070 Oracle", "개발": "R0003 개발자"}
        choice = answer_by_piece.get(state.get("조각"), NO_MORE)
        return {"pick": {"choice": choice, "probabilities": {choice: 0.9}},
                "count": {"choice": "하나", "probabilities": {"하나": 0.9}}}


class Common(unittest.TestCase):
    def test_before_joining(self):
        self.assertFalse(parse_common(ROW, PROFILE)["is_before_joining"])
        self.assertTrue(parse_common(ROW, {"ax_start_year": "20250101"})["is_before_joining"])
        self.assertEqual(parse_common({"period": "-"}, PROFILE),
                         {"period_start": None, "period_end": None, "is_before_joining": None,
                          "duration_months": None, "period_end_type": None})

    def test_three_period_forms(self):
        planned = parse_common({"period": "20260701 - 20270226"}, PROFILE, as_of="20261201")
        self.assertEqual((planned["period_end_type"], planned["is_before_joining"]), ("planned", False))
        months = parse_common({"period": "1년 2개월"}, PROFILE, as_of="20261201")
        self.assertEqual((months["duration_months"], months["period_start"], months["is_before_joining"]),
                         (14, None, None))
        self.assertEqual(parse_common(ROW, PROFILE, as_of="20261201")["period_end_type"], "recorded")


class ProjectRow(unittest.TestCase):
    def test_three_branches_run_and_do_not_share_results(self):
        jev = BranchAwareJev()
        result = normalize_project_row(ROW, PROFILE, RESOURCES, jev)
        branches = result["branches"]
        self.assertEqual(set(branches), {"client_project", "tech", "role"})
        self.assertEqual((branches["client_project"]["client_id"], branches["client_project"]["project_id"],
                          branches["client_project"]["program_id"]), ("C1", "P1", "B1"))
        self.assertFalse(branches["client_project"]["is_review_needed"])
        self.assertEqual([item["id"] for item in branches["tech"]["confirmed"]], ["S0041", "S0070"])
        self.assertEqual([item["id"] for item in branches["role"]["confirmed"]], ["R0001", "R0003"])
        self.assertNotIn("tech", branches["tech"]["context"]["row"])
        self.assertEqual(sorted(piece for _, piece in jev.questions if piece), ["개발", "오라클"])
        self.assertEqual(len(jev.questions), 3)   # 사전에 맞은 SKT, Java, PM은 묻지 않음

    def test_single_branch(self):
        result = normalize_project_row(ROW, PROFILE, RESOURCES, BranchAwareJev(), branches=("tech",))
        self.assertEqual(set(result["branches"]), {"tech"})

    def test_text_report_shows_every_branch(self):
        text = format_project_row(normalize_project_row(ROW, PROFILE, RESOURCES, BranchAwareJev()))
        for expected in ("V9999-001", "[client_project]", "프로젝트 P1", "[tech]", "[role]", "사전   Java"):
            self.assertIn(expected, text)


class Summary(unittest.TestCase):
    def test_counts_confirmed_card_candidates_and_lost(self):
        card = {"row_id": "V1-001", "raw": "x", "is_review_needed": True, "trace": {"calls": 2},
                "confirmed": [{"id": "S1", "name": "A"}, {"id": "S9", "name": "Z", "via": "jev"}],
                "issues": [{"reason": "LOW_PROB", "candidates": [{"id": "S2"}], "picked": {"id": "S2"}}]}
        text = summarize([card], {"V1-001": {"S1", "S2", "S3"}})
        self.assertIn("정답 3: 확정 1", text)
        self.assertIn("틀린 확정 1", text)
        self.assertIn("카드 후보 안 1", text)
        self.assertIn("카드에도 없음 1", text)


class LocalData(unittest.TestCase):
    """로컬 데이터가 있을 때만 돈다."""

    def test_find_row_catalog_and_client_project_masters(self):
        from jev_loop.client_project import load_client_project_masters
        from jev_loop.data import find_row, load_catalog
        if not (subdir("raw") / "V0001.json").exists():
            self.skipTest("로컬 raw 없음 (JEVE_DATA_DIR 확인)")
        row, profile = find_row("V0001-002")
        self.assertEqual((row["row_id"], profile["person_id"]), ("V0001-002", "V0001"))
        self.assertEqual(len(load_catalog("tech")), 150)
        self.assertEqual(len(load_catalog("role")), 20)
        masters = load_client_project_masters()
        self.assertEqual(len(masters["client_catalog"]), 60)
        with self.assertRaises(KeyError):
            find_row("V0001-999")


if __name__ == "__main__":
    unittest.main()
