"""판정 단계 테스트. 실제 API 대신 정해진 답을 돌려주는 가짜 판정 모델을 쓴다."""
import json
import unittest
from types import SimpleNamespace

from normalizer.constants import NONE_LABEL, Field
from normalizer.master import Master
from normalizer.paths import DATA_DIR, MASTER_DIR, RAW_DIR
from normalizer.pipeline import normalize_all
from normalizer.review import build_review
from normalizer.models.jev import TokenLimitError
from normalizer.stages.judge import QuestionBuilder, _batches, judge_surfaces

# 가짜 모델의 답: 기술 표기는 모두 S0002, 역할 표기는 모두 '해당 없음', 고객사 표기는 보기의 첫 고객사.
TECH_PICK = "S0002"


class FakeJudge:
    """표기 질문은 칸별로 정해진 답을, 프로젝트 질문은 첫 후보를 고른다."""
    name = "fake"

    def __init__(self, prob=0.95):
        self.prob = prob
        self.requests = 0
        self.questions = 0

    def ask(self, state, questions):
        self.requests += 1
        answers = {}
        for qid, q in questions.items():
            self.questions += 1
            labels = list(q["criteria"])
            if "「" in q["instructions"]:
                kind = labels[0][0]                     # 보기 ID 첫 글자: S 기술, R 역할, C 고객사
                if kind == "S":
                    label = next(k for k in labels if k.startswith(TECH_PICK + " "))
                elif kind == "R":
                    label = NONE_LABEL
                else:
                    label = labels[0]
            else:
                label = labels[0]
            answers[qid] = {"type": "choice", "choice": label, "confidence": self.prob,
                            "probabilities": {label: self.prob}}
        return answers


def _fixtures(master, raws):
    """규칙 단계 결과에서 시험할 줄을 고른다. 데이터가 바뀌어도 테스트가 따라가게 한다."""
    outputs, traces, _ = normalize_all(raws, master)
    rows = [r for p in outputs for r in p["project"]]
    tech_row = next(r for r in rows if r["tech_pending"])
    combo_row = next(r for r in rows if len(r["role_candidates"]) >= 2)
    unknown_row = next(r for r in rows if r["role_status"] == "pending" and r["role_candidates"] == [])
    return tech_row["row_id"], tech_row["tech_pending"][0], combo_row, unknown_row["row_id"]


def _load_raws(ids):
    raws = []
    for pid in ids:
        with (RAW_DIR / "{}.json".format(pid)).open(encoding="utf-8") as f:
            raws.append(json.load(f))
    return raws


@unittest.skipUnless(RAW_DIR.exists(), "공용 폴더 데이터가 없음 (skeleton 꼴 raw/)")
class JudgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.master = Master(MASTER_DIR)
        cls.raws = _load_raws(["V{:04d}".format(i) for i in range(1, 11)])
        cls.tech_row, cls.tech_piece, cls.combo_row, cls.unknown_row = _fixtures(cls.master, cls.raws)

    def rows(self, judge):
        outputs, traces, summary = normalize_all(self.raws, self.master, judge)
        return {r["row_id"]: r for p in outputs for r in p["project"]}, traces, summary

    def test_criteria_fit_choice_limit(self):
        for criteria in QuestionBuilder(self.master).criteria.values():
            self.assertLessEqual(len(criteria), 255)
            self.assertIn(NONE_LABEL, criteria)

    def test_each_surface_is_asked_once(self):
        _, traces, summary = self.rows(FakeJudge())
        # 판정 모델이 답한 항목에는 choice가 남는다 (고객사는 뒤에서 마스터 값으로 바뀔 수 있다)
        surfaces = {(t["field"], t["raw"]) for trace in traces for t in trace
                    if t["field"] in ("client", "role", "tech") and "choice" in t}
        self.assertEqual(summary["판정한 고유 표기"], len(surfaces))

    def test_confident_answers_fill_output(self):
        rows, _, _ = self.rows(FakeJudge())
        self.assertIn(TECH_PICK, rows[self.tech_row]["tech_ids"])
        self.assertEqual(rows[self.tech_row]["tech_pending"], [])

    def test_combined_or_unknown_role_goes_to_review_with_candidates(self):
        rows, _, _ = self.rows(FakeJudge())
        combo = rows[self.combo_row["row_id"]]                  # 예: 원문 "PM, PL"
        self.assertIsNone(combo["role_id"])
        self.assertEqual(combo["role_status"], "pending")
        self.assertEqual(combo["role_candidates"], self.combo_row["role_candidates"])
        unknown = rows[self.unknown_row]                        # 모델이 '해당 없음'이라 답한 역할
        self.assertEqual((unknown["role_id"], unknown["role_candidates"]), (None, []))

    def test_same_project_twice_goes_to_review(self):
        """판정 모델이 고른 프로젝트를 같은 사람의 다른 줄이 이미 가리키면 사람 확인으로 간다."""
        outputs, traces, _ = normalize_all(self.raws, self.master, FakeJudge())
        for person, trace in zip(outputs, traces):
            ids = [r["project_id"] for r in person["project"] if r["project_status"] == "auto" and r["project_id"]]
            model = [t["id"] for t in trace if t["field"] == "project" and t["stage"] == "model"]
            self.assertEqual(len(model), len(set(model)), person["person_id"])
            for t in trace:
                if t.get("conflict"):
                    self.assertEqual(t["stage"], "review")
                    self.assertIn(t["id"], ids)

    def test_review_list_groups_surfaces_by_count(self):
        """사람 확인 목록: 표기마다 하나, 나온 횟수 순, 조각 수 합은 미확정 조각 수와 같다."""
        outputs, traces, _ = normalize_all(self.raws, self.master, FakeJudge(prob=0.5))
        surfaces, rows = build_review(outputs, traces, self.master)
        keys = [(s["field"], s["raw"]) for s in surfaces]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual([s["count"] for s in surfaces], sorted((s["count"] for s in surfaces), reverse=True))
        open_pieces = sum(1 for trace in traces for t in trace
                          if t["field"] in ("client", "tech", "role") and t["stage"] in ("review", "pending"))
        self.assertEqual(sum(s["count"] for s in surfaces), open_pieces)
        tech = next(s for s in surfaces if s["raw"] == self.tech_piece and s["field"] == "tech")
        self.assertEqual(tech["suggested"]["id"], TECH_PICK)
        self.assertTrue(tech["examples"])
        self.assertIn(self.combo_row["row_id"], {r["row_id"] for r in rows if r["kind"] == "role_multiple"})

    def test_low_probability_stays_pending(self):
        rows, traces, _ = self.rows(FakeJudge(prob=0.5))
        self.assertIn(self.tech_piece, rows[self.tech_row]["tech_pending"])
        review = [t for trace in traces for t in trace if t["raw"] == self.tech_piece and t["field"] == "tech"]
        self.assertTrue(review and all(t["stage"] == "review" and t["id"] == TECH_PICK for t in review))


class HesitantJudge(FakeJudge):
    """처음엔 0.8로 답하고, 문맥(이력 예시, 앞뒤 이력)이 붙으면 0.95로 답한다."""

    def ask(self, state, questions):
        self.prob = 0.95 if ("이 표기가 나온 이력 예시" in state or "같은 사람의 앞뒤 이력" in state) else 0.8
        return super().ask(state, questions)


@unittest.skipUnless(RAW_DIR.exists(), "공용 폴더 데이터가 없음 (skeleton 꼴 raw/)")
class RecheckTest(unittest.TestCase):
    def test_middle_band_is_rechecked_with_context(self):
        master = Master(MASTER_DIR)
        tech_row, _, _, _ = _fixtures(master, _load_raws(["V0001", "V0002"]))
        raws = _load_raws([tech_row.split("-")[0]])
        outputs, traces, summary = normalize_all(raws, master, HesitantJudge())
        self.assertGreater(summary["재검토한 표기"], 0)
        rechecked = [t for t in traces[0] if t.get("method") == "fake_recheck"]
        self.assertTrue(rechecked)
        # 가짜 모델은 늘 첫 후보를 골라 같은 사람의 다른 줄과 겹칠 수 있다 (겹치면 사람 확인)
        self.assertTrue(all(t["first"]["prob"] == 0.8 and (t["stage"] == "model" or t.get("conflict"))
                            for t in rechecked))
        self.assertIn("project", {t["field"] for t in rechecked})
        row = next(r for r in outputs[0]["project"] if r["row_id"] == tech_row)
        self.assertIn(TECH_PICK, row["tech_ids"])               # 재검토로 확정


class LimitedJudge(FakeJudge):
    """질문이 3개를 넘으면 한도 초과를 내는 가짜 모델."""

    def ask(self, state, questions):
        if len(questions) > 3:
            raise TokenLimitError("too many")
        return super().ask(state, questions)


class BatchSizeTest(unittest.TestCase):
    """묶음 크기는 실제로 보낼 요청 전체(state, 모델 이름, 질문 ID, 래퍼)로 잰다. 데이터 없이 돈다."""

    def test_whole_request_fits_limit(self):
        state = {"작업": "가" * 3000, "칸": "기술"}
        questions = {"q{}".format(i): {"type": "choice", "instructions": "나" * 500, "criteria": {"x": None}}
                     for i in range(40)}
        limit = 20_000
        batches = _batches(questions, state, limit=limit)
        self.assertEqual(sum(len(b) for b in batches), 40)
        for batch in batches:
            body = {"model": "jev-latest", "state": state, "questions": batch}
            self.assertLessEqual(len(json.dumps(body, ensure_ascii=False).encode("utf-8")), limit)

    def test_oversized_question_goes_alone(self):
        big = {"type": "choice", "instructions": "다" * 10_000, "criteria": {}}
        batches = _batches({"q0": big, "q1": {"type": "choice", "criteria": {}}}, limit=1_000)
        self.assertEqual([list(b) for b in batches], [["q0"], ["q1"]])


@unittest.skipUnless(RAW_DIR.exists(), "공용 폴더 데이터가 없음 (skeleton 꼴 raw/)")
class BatchTest(unittest.TestCase):
    def test_batches_respect_size_limit(self):
        builder = QuestionBuilder(Master(MASTER_DIR))
        questions = {"q{}".format(i): builder.question(Field.TECH, "x{}".format(i)) for i in range(30)}
        batches = _batches(questions, limit=20_000)
        self.assertEqual(sum(len(b) for b in batches), 30)
        self.assertTrue(all(len(b) <= 3 for b in batches))

    def test_token_limit_splits_and_retries(self):
        with (RAW_DIR / "V0001.json").open(encoding="utf-8") as f:
            raw = json.load(f)
        _, traces, summary = normalize_all([raw], Master(MASTER_DIR), LimitedJudge())
        self.assertGreater(summary["판정한 고유 표기"], 3)
        self.assertFalse([t for t in traces[0] if t["field"] != "project" and t["stage"] == "pending"])


class _StubBuilder:
    def state(self, field):
        return {"칸": field.value}

    def question(self, field, raw):
        return {"type": "choice", "instructions": raw, "criteria": {"S0001 Java": None}}

class _RecheckTooLong:
    """1차 판정은 재검토 구간(0.8)으로 답하고, 재검토 질문에는 입력 한도 초과를 낸다."""
    name = "fake"

    def ask(self, state, questions):
        if "표기" in state:
            raise TokenLimitError("입력 한도 초과")
        return {qid: {"choice": "S0001 Java", "probabilities": {"S0001 Java": 0.8}} for qid in questions}

class RecheckTokenLimitTest(unittest.TestCase):
    """재검토 질문이 입력 한도를 넘어도 전체 실행을 멈추지 않는다. 데이터 없이 돈다."""
    def test_token_limit_on_recheck_keeps_review_and_continues(self):
        entry = {"row_id": "V0001-001", "field": Field.TECH.value, "raw": "자바", "id": None, "stage": "pending"}
        row = SimpleNamespace(project_name="A", client="B", role_pieces=[], tech_pieces=["자바"])
        summary = judge_surfaces([entry], _StubBuilder(), _RecheckTooLong(), rows={"V0001-001": row})
        self.assertEqual(entry["stage"], "review")                  # 확정하지 않고 사람 확인
        self.assertEqual(summary["재검토한 표기"], 0)
        self.assertEqual(summary["재검토 입력 한도 초과 (사람 확인으로 둠)"], 1)


if __name__ == "__main__":
    unittest.main()
