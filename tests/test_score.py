"""채점: 출력 없는 줄과 정답에 없는 출력 줄을 센다. 데이터 없이 돈다."""
import json
import tempfile
import unittest
from pathlib import Path

from normalizer.score import score_dirs


def _row(row_id, tech="S0001"):
    return {"row_id": row_id, "pre_hire": False, "project_id": "P0001", "program_id": None,
            "domain_id": "D0001", "client_id": "C0001", "role_id": "R0001", "tech_ids": [tech],
            "period_start": "20250101", "period_end": "20251231"}

def _person(pid, rows):
    return {"person_id": pid, "project": rows, "held_tech": []}

def _dump(directory: Path, pid: str, data: dict) -> None:
    with (directory / "{}.json".format(pid)).open("w", encoding="utf-8") as f:
        json.dump(data, f)

class ScoreDenominatorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.gold = Path(self.tmp.name) / "gold"
        self.out = Path(self.tmp.name) / "out"
        self.gold.mkdir()
        self.out.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_row_lowers_processing_rate(self):
        """정답 2줄 중 1줄만 출력되면 처리율은 50%다 (100%가 아니다)."""
        _dump(self.gold, "V0001", _person("V0001", [_row("V0001-001"), _row("V0001-002", "S0002")]))
        _dump(self.out, "V0001", _person("V0001", [_row("V0001-001")]))
        score = score_dirs(self.out, self.gold)
        self.assertEqual((score.lines, score.missing, score.clean), (2, 1, 1))
        for key in ("project", "client", "role", "domain"):
            c = score.s[key]
            self.assertEqual((c["correct"], c["total"]), (1, 2), key)
        tech = score.s["tech"]
        self.assertEqual((tech["tp"], tech["gold"], tech["decided"] + tech["pending"] + tech["missing"]), (1, 2, 2))
        self.assertEqual(score.s["period_start"]["total"], 2)
        self.assertIn("V0001-002: 출력 없음", score.errors)

    def test_surplus_rows_are_counted(self):
        """중복 줄, 정답에 없는 row_id, 정답에 없는 사람은 남는 줄로 센다."""
        _dump(self.gold, "V0001", _person("V0001", [_row("V0001-001")]))
        _dump(self.out, "V0001", _person("V0001", [_row("V0001-001"), _row("V0001-001"), _row("V0001-009")]))
        _dump(self.out, "V0999", _person("V0999", [_row("V0999-001")]))
        score = score_dirs(self.out, self.gold)
        self.assertEqual((score.lines, score.clean), (1, 1))
        self.assertEqual(score.surplus, 3)
        self.assertLess(score.clean, score.lines + score.surplus)    # 만점이 아니다

    def test_extra_person_held_tech_lowers_precision(self):
        _dump(self.gold, "V0001", _person("V0001", [_row("V0001-001")]))
        _dump(self.out, "V0001", _person("V0001", [_row("V0001-001")]))
        extra = _person("V0999", [])
        extra["held_tech"] = [{"tech_id": "S0001", "proficiency": "하", "project_count": 0, "declared": True}]
        _dump(self.out, "V0999", extra)
        c = score_dirs(self.out, self.gold).s["held_tech"]
        self.assertEqual((c["tp"], c["out"]), (0, 1))                # 정밀도 0/1

    def test_identical_dirs_have_no_surplus(self):
        _dump(self.gold, "V0001", _person("V0001", [_row("V0001-001"), _row("V0001-002")]))
        score = score_dirs(self.gold, self.gold)
        self.assertEqual((score.missing, score.surplus, score.clean, score.lines), (0, 0, 2, 2))
        self.assertEqual(score.errors, [])


if __name__ == "__main__":
    unittest.main()
