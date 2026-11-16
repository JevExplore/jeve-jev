"""프로젝트 이력 한 건을 세 갈래로 나누는 진입점 테스트. 실제 Jev는 부르지 않는다."""
import threading
import unittest

from jev_loop.__main__ import format_project_row
from jev_loop.evaluation.run_sample import summarize
from jev_loop.prompts import NO_MORE
from jev_loop.project_row import normalize_project_row, parse_common, parse_period
from jev_loop.settings import data_dir

TECH_CATALOG = {"S0041 Java": ("S0041", "언어", "Java"), "S0070 Oracle": ("S0070", "DB", "Oracle")}
ROLE_CATALOG = {"R0001 PM": ("R0001", "Project Manager", "PM"), "R0003 개발자": ("R0003", "Developer", "개발자")}
RESOURCES = {
    "tech": {"catalog": TECH_CATALOG, "dictionary": {"java": "S0041"}},
    "role": {"catalog": ROLE_CATALOG, "dictionary": {"pm": "R0001"}},
}
ROW = {"row_id": "V9999-001", "project_name": "2025년_구축_테스트", "client": "테스트(주)", "role": "PM, 개발",
       "tech": "Java, 오라클", "achievement": "테스트", "period": "20250901 - 20260225"}
PROFILE = {"ax_start_year": "20200101", "job_profile": []}


class FieldAwareJev:
    """조각 원문을 보고 답한다. 갈래가 병렬로 돌아 순서를 정할 수 없어서 원문으로 답을 고른다."""

    def __init__(self):
        self.lock = threading.Lock()
        self.pieces = []
        self.served_model = "jev-test"

    def __call__(self, state, questions):
        with self.lock:
            self.pieces.append(state.get("조각"))
        answer_by_piece = {"오라클": "S0070 Oracle", "개발": "R0003 개발자"}
        choice = answer_by_piece.get(state.get("조각"), NO_MORE)
        return {"pick": {"choice": choice, "probabilities": {choice: 0.9}},
                "count": {"choice": "하나", "probabilities": {"하나": 0.9}}}


class Common(unittest.TestCase):
    def test_parse_period(self):
        self.assertEqual(parse_period("20250901 - 20260225"), ("20250901", "20260225"))
        for broken in ("2025 - 2026", "", None, "20250901"):
            self.assertEqual(parse_period(broken), (None, None))

    def test_before_joining(self):
        self.assertFalse(parse_common(ROW, PROFILE)["is_before_joining"])
        self.assertTrue(parse_common(ROW, {"ax_start_year": "20260101"})["is_before_joining"])
        self.assertFalse(parse_common({"period": "-"}, PROFILE)["is_before_joining"])


class ProjectRow(unittest.TestCase):
    def test_three_branches_run_and_do_not_share_results(self):
        jev = FieldAwareJev()
        result = normalize_project_row(ROW, PROFILE, RESOURCES, jev)
        self.assertEqual(set(result["branches"]), {"client_project", "tech", "role"})
        self.assertEqual(result["branches"]["client_project"]["status"], "not_implemented")
        tech, role = result["branches"]["tech"], result["branches"]["role"]
        self.assertEqual([item["id"] for item in tech["confirmed"]], ["S0041", "S0070"])
        self.assertEqual([item["id"] for item in role["confirmed"]], ["R0001", "R0003"])
        self.assertNotIn("tech", tech["context"]["row"])
        self.assertEqual(role["context"]["row"]["tech"], "Java, 오라클")
        self.assertEqual(sorted(jev.pieces), ["개발", "오라클"])   # 사전에 맞은 Java, PM은 묻지 않음

    def test_single_field(self):
        result = normalize_project_row(ROW, PROFILE, RESOURCES, FieldAwareJev(), fields=("tech",))
        self.assertEqual(set(result["branches"]), {"client_project", "tech"})

    def test_text_report_shows_every_branch(self):
        text = format_project_row(normalize_project_row(ROW, PROFILE, RESOURCES, FieldAwareJev()))
        for expected in ("V9999-001", "[client_project]", "not_implemented", "[tech]", "[role]", "사전   Java"):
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

    def test_find_row_and_catalog(self):
        from jev_loop.data import find_row, load_catalog
        if not (data_dir() / "raw" / "V0001.json").exists():
            self.skipTest("로컬 raw 없음 (JEVE_DATA_DIR 확인)")
        row, profile = find_row("V0001-002")
        self.assertEqual(row["row_id"], "V0001-002")
        self.assertEqual(profile["person_id"], "V0001")
        self.assertEqual(len(load_catalog("tech")), 150)
        self.assertEqual(len(load_catalog("role")), 20)
        with self.assertRaises(KeyError):
            find_row("V0001-999")


if __name__ == "__main__":
    unittest.main()
