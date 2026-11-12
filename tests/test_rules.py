"""전처리, 규칙, 프로젝트 연결, 보유기술, 채점 테스트. 실행: python3 -m unittest discover -s tests"""
import json
import unittest
from types import SimpleNamespace

from normalizer import textnorm
from normalizer.master import Master
from normalizer.paths import DATA_DIR, MASTER_DIR, RAW_DIR, ROOT
from normalizer.score import GOLD_DIR, score_dirs
from normalizer.stages import rules
from normalizer.stages.held_tech import build_held_tech, proficiency
from normalizer.stages.preprocess import is_pre_hire, parse_period, preprocess_person, split_role, split_tech
from normalizer.stages.project import link_project

HAS_DATA = DATA_DIR.exists()


def load(path):
    with path.open(encoding="utf-8") as f:
        return json.load(f)


class PreprocessTest(unittest.TestCase):
    def test_split_tech(self):
        self.assertEqual(split_tech("Python, kafka, Spark; PostgreSQL / Grafana"),
                         ["Python", "kafka", "Spark", "PostgreSQL", "Grafana"])
        self.assertEqual(split_tech("Java/CI/CD 운영", ["CI/CD 운영"]), ["Java", "CI/CD 운영"])
        for placeholder in ["N/A", "해당없음", "-", "", None]:
            self.assertEqual(split_tech(placeholder), [])

    def test_split_role(self):
        self.assertEqual(split_role("PM, PL, AA"), ["PM", "PL", "AA"])
        self.assertEqual(split_role("프로젝트 PM; 사업 총괄 및 고객 보고"), ["프로젝트 PM"])

    def test_merged_row_is_rejected(self):
        """원천은 한 행 = 한 프로젝트. 병합 행이 들어오면 나누지 않고 멈춘다."""
        row = {"row_id": "X0001-001", "project_name": "가 사업\n나 사업", "client": "SKT / SK하이닉스",
               "period": "20250801 - 20251130\n20251201 - 20260331"}
        with self.assertRaises(ValueError):
            preprocess_person({"person_id": "X0001", "project": [row]}, master=None)

    def test_period_and_pre_hire(self):
        self.assertEqual(parse_period("20260105 - 20261231"), ("20260105", "20261231"))
        self.assertEqual(parse_period("1년 0개월"), (None, None))
        self.assertTrue(is_pre_hire("20180102", "20190102"))
        self.assertIsNone(is_pre_hire(None, "20190102"))


class SpacingTest(unittest.TestCase):
    """공통 규칙 '공백 무시'를 모든 비교 경로에 적용한다. 데이터 없이 돈다."""

    def test_client_key_ignores_spaces_in_legal_form(self):
        self.assertEqual(textnorm.client_key("Acme ( 주 )"), "acme")
        self.assertEqual(textnorm.client_key("Acme (주)"), "acme")
        self.assertEqual(textnorm.client_key("에스케이 주식회사"), textnorm.client_key("에스케이(주)"))

    def test_protected_tech_ignores_spaces(self):
        protect = ["CI/CD 운영"]
        self.assertEqual(split_tech("Java, CI / CD 운영", protect), ["Java", "CI / CD 운영"])
        self.assertEqual(split_tech("Java/CI/CD운영", protect), ["Java", "CI/CD운영"])
        self.assertEqual(split_tech("CI, CD", protect), ["CI", "CD"])          # 보호 표기가 아니면 그대로 나눈다

    def test_role_suffix_ignores_spaces_inside_abbr(self):
        master = SimpleNamespace(role_index={}, role_abbrs=[("PL", "R0003"), ("BA", "R0009")])
        cases = {"개발 P L": "R0003", "개발 PL": "R0003", "개발PL": "R0003",
                 "ABC BA": "R0009",                     # 약어 앞이 공백이면 경계 (기존과 같음)
                 "DBA": None, "DB A": None}             # 약어 앞이 영문이면 적용하지 않음
        for raw, want in cases.items():
            self.assertEqual(rules.resolve_role(master, raw)[0], want, raw)


@unittest.skipUnless(HAS_DATA, "공용 폴더 데이터가 없음")
class DataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.master = Master(MASTER_DIR)

    def resolves(self, resolver, cases):
        for raw, expected in cases.items():
            self.assertEqual(resolver(self.master, raw)[0], expected, raw)

    def test_rules(self):
        self.resolves(rules.resolve_client, {"주식회사 신한은행": "C0042", "㈜신한은행": "C0042", "SKT": "C0001",
                                             "에스케이텔레콤(주)": None})
        self.resolves(rules.resolve_tech, {"springboot": "S0042", "mssql": "S0069", "Oracle 11g": "S0067",
                                           "리눅스": None})
        self.resolves(rules.resolve_role, {"pm": "R0001", "개발PL": "R0003", "DBA": "R0015", "Architect": None})

    def test_project_link_by_pre_hire_and_period(self):
        """입사 전 행은 null, 고객사·기간 후보가 하나인 행은 그 프로젝트(정답과 같아야 함)."""
        raw, gold = load(RAW_DIR / "V0001.json"), load(GOLD_DIR / "V0001.json")
        answer = {r["row_id"]: r for r in gold["project"]}
        lines = preprocess_person(raw, self.master)
        pre = next(r for r in lines if r.pre_hire)
        linked = link_project(pre, answer[pre.row_id]["client_id"], self.master)
        self.assertEqual((linked["id"], linked["method"]), (None, "pre_hire"))
        single = [r for r in lines if not r.pre_hire
                  and len(self.master.projects_in(r.period_start, r.period_end, answer[r.row_id]["client_id"])) == 1]
        self.assertTrue(single)
        for row in single:
            linked = link_project(row, answer[row.row_id]["client_id"], self.master)
            self.assertEqual((linked["id"], linked["method"]), (answer[row.row_id]["project_id"], "period"))

    def test_held_tech_matches_gold_formula(self):
        """정답 줄로 계산하면 정답 held_tech와 같아야 한다."""
        self.assertEqual(proficiency(0), "하")
        self.assertEqual(proficiency(3), "중")
        self.assertEqual(proficiency(7), "상")
        for path in sorted(GOLD_DIR.glob("*.json"))[:30]:
            gold = load(path)
            mine = build_held_tech(load(RAW_DIR / path.name), gold["project"], self.master)
            self.assertEqual(sorted(mine, key=lambda x: x["tech_id"]),
                             sorted(gold["held_tech"], key=lambda x: x["tech_id"]), path.name)

    def test_gold_against_itself_is_perfect(self):
        score = score_dirs(GOLD_DIR)
        self.assertEqual(score.clean, score.lines)
        self.assertEqual(score.errors, [])


class IsolationTest(unittest.TestCase):
    def test_pipeline_never_reads_gold(self):
        """정답 폴더 이름은 채점 스크립트에만 나올 수 있다."""
        for path in (ROOT / "normalizer").rglob("*.py"):
            if path.name == "score.py":
                continue
            code = path.read_text(encoding="utf-8")
            for word in ('"normalized"', "'normalized'", '"gold"', "'gold'", '"standard"', "'standard'"):
                self.assertNotIn(word, code, path.name)


if __name__ == "__main__":
    unittest.main()
