"""승인된 행을 사람 단위 참여로 묶는 단계와 데이터 헬퍼 테스트."""
import unittest

from jev_loop.data import clean_text, months_between, parse_duration, parse_period
from jev_loop.participation import build_participations
from jev_loop.project_row import as_of_date


def result(row_id, project_id, start, end, tech=(), role=("R1",), issues=False, months=None):
    project = {"pre_hire": project_id is None, "project_id": project_id, "program_id": None, "domain_id": "D1",
               "client_id": "C1", "period_start": start, "period_end": end, "duration_months": months,
               "period_end_type": "recorded", "issues": [{"reason": "LOW_PROB"}] if issues else []}
    card = lambda ids: {"confirmed": [{"id": item} for item in ids], "issues": []}
    return {"row_id": row_id, "branches": {"client_project": project, "tech": card(tech), "role": card(role)}}


class Merge(unittest.TestCase):
    def test_same_project_within_four_days_is_one_participation(self):
        groups, pending = build_participations([
            result("V1-001", "P1", "20250101", "20250404", tech=("S1",)),                 # 금요일 끝
            result("V1-002", "P1", "20250407", "20250630", tech=("S2",), role=("R2",)),   # 월요일 시작
            result("V1-003", "P1", "20270101", "20270131")])                                # 반년 쉬고 다시
        self.assertEqual([g["source_row_ids"] for g in groups], [["V1-001", "V1-002"], ["V1-003"]])
        self.assertEqual((groups[0]["participation_id"], groups[0]["tech_ids"], groups[0]["role_ids"]),
                         ("V1-001", ["S1", "S2"], ["R1", "R2"]))
        self.assertEqual((groups[0]["period_start"], groups[0]["period_end"], pending), ("20250101", "20250630", []))

    def test_pending_row_is_left_out_and_others_stay_apart(self):
        groups, pending = build_participations([
            result("V1-001", "P1", "20250101", "20250630"), result("V1-002", "P1", "20250701", "20251231", issues=True),
            result("V1-003", None, "19990101", "19991231"), result("V1-004", "P2", None, None, months=6)])
        self.assertEqual(pending, ["V1-002"])
        self.assertEqual([g["source_row_ids"] for g in groups], [["V1-001"], ["V1-003"], ["V1-004"]])
        self.assertEqual(groups[2]["duration_months"], 6)

    def test_row_inside_earlier_row_does_not_cut_the_gap(self):
        groups, _ = build_participations([
            result("V1-001", "P1", "20240101", "20240131"), result("V1-002", "P1", "20240105", "20240110"),
            result("V1-003", "P1", "20240204", "20240210")])      # 1월 31일에서 4일 뒤
        self.assertEqual([g["source_row_ids"] for g in groups], [["V1-001", "V1-002", "V1-003"]])


class Helpers(unittest.TestCase):
    def test_duration_months_and_text(self):
        self.assertEqual((parse_duration("1년 2개월"), parse_duration("0년 3개월"), parse_duration("2025")), (14, 3, None))
        self.assertEqual((months_between("20050401", "20050630"), months_between("20240101", "20241231")), (3, 12))
        self.assertEqual(clean_text("IIS, C&#35, MS-SQL"), "IIS, C#, MS-SQL")

    def test_impossible_dates_and_zero_months_are_not_read(self):
        self.assertEqual((parse_period("20260231 - 20260301"), parse_period("20260201 - 20260301")),
                         (None, ("20260201", "20260301")))
        self.assertIsNone(parse_duration("0년 0개월"))

    def test_as_of_must_be_a_date(self):
        self.assertEqual(as_of_date("20261201"), "20261201")
        for bad in ("2026-12-01", "20261301", "2026121"):
            with self.assertRaises(ValueError):
                as_of_date(bad)


if __name__ == "__main__":
    unittest.main()
