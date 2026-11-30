"""기술, 역할 칸 정규화 테스트. 실제 Jev는 부르지 않고 정해진 답을 돌려주는 가짜를 쓴다."""
import json
import os
import tempfile
import unittest

from jev_loop import prompts
from jev_loop.data import load_dictionary
from jev_loop.field_pipeline import candidates, normalize_field, signals, split_clean_pieces
from jev_loop.jev_client import endpoint
from jev_loop.prompts import NO_MORE, NOT_APPLICABLE, NOT_LISTED, UNSURE, prompt_text
from jev_loop.project_row import REASONS, build_review_card, card_context

CATALOG = {
    "S0041 Java": ("S0041", "언어", "Java"),
    "S0045 Spring": ("S0045", "프레임워크", "Spring"),
    "S0070 Oracle": ("S0070", "DB", "Oracle"),
    "S0099 인프라 모니터링": ("S0099", "운영", "인프라 모니터링"),
    "S0100 시스템 모니터링": ("S0100", "운영", "시스템 모니터링"),
}
DICTIONARY = {"java": "S0041", "spring": "S0045"}


class FakeJev:
    """요청마다 {question_id: answer}를 차례로 돌려주고 받은 state와 질문을 기록한다."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []
        self.served_model = "jev-test"

    def __call__(self, state, questions):
        self.calls.append({"state": state, "questions": questions})
        return self.script.pop(0)


def pick(choice, probability=0.95, others=None):
    return {"choice": choice, "probabilities": dict({choice: probability}, **(others or {}))}


def piece_answer(choice, probability=0.95, count="하나", others=None):
    return {"pick": pick(choice, probability, others), "count": pick(count, 0.9)}


def loop_answer(choice, probability=0.95, others=None):
    return {"next": pick(choice, probability, others)}


def ids(items):
    return [item["id"] for item in items]


def reasons(output):
    return [issue["reason"] for issue in output["issues"]]


class SplitCleanPieces(unittest.TestCase):
    def test_only_comma_space_slash_space_and_semicolon_count_as_clean(self):
        self.assertEqual(split_clean_pieces("Java, Spring/ Oracle"), ["Java", "Spring", "Oracle"])
        self.assertEqual(split_clean_pieces("Vue.js / Python"), ["Vue.js", "Python"])
        self.assertEqual(split_clean_pieces("TypeScript"), ["TypeScript"])
        self.assertEqual(split_clean_pieces("LINUX; git"), ["LINUX", "git"])
        self.assertEqual(split_clean_pieces("WebLogic;HP-UX; 장애 분석"), ["WebLogic", "HP-UX", "장애 분석"])
        self.assertEqual(split_clean_pieces("PL; 단위업무 개발 및 일정 관리"), ["PL", "단위업무 개발 및 일정 관리"])
        for messy in ("CI/CD 운영", "Git/제안서 작성", "vue,js", "a\nb", "Java; CI/CD"):
            self.assertIsNone(split_clean_pieces(messy), messy)


class Pieces(unittest.TestCase):
    def test_all_pieces_in_dictionary_need_no_call(self):
        output = normalize_field("Java, spring", CATALOG, FakeJev(), DICTIONARY)
        self.assertEqual(ids(output["confirmed"]), ["S0041", "S0045"])
        self.assertEqual((output["calls"], output["issues"]), (0, []))

    def test_whole_cell_in_dictionary_is_confirmed_before_splitting(self):
        output = normalize_field("Java/Spring 개발", CATALOG, FakeJev(), {"java/spring 개발": "S0045"})
        self.assertEqual((ids(output["confirmed"]), output["calls"]), (["S0045"], 0))

    def test_leftover_piece_goes_alone_with_count_question(self):
        jev = FakeJev(piece_answer("S0070 Oracle"))
        output = normalize_field("Java, 오라클", CATALOG, jev, DICTIONARY)
        self.assertEqual(ids(output["confirmed"]), ["S0041", "S0070"])
        self.assertEqual(jev.calls[0]["state"], {"조각": "오라클"})
        self.assertEqual(set(jev.calls[0]["questions"]), {"pick", "count"})
        options = jev.calls[0]["questions"]["pick"]["criteria"]
        self.assertIn("S0041 Java", options)
        for terminal in (NOT_APPLICABLE, NOT_LISTED, UNSURE):
            self.assertIn(terminal, options)

    def test_piece_outcomes_become_issues_with_candidates(self):
        jev = FakeJev(piece_answer(NOT_APPLICABLE, 0.9), piece_answer(NOT_APPLICABLE, 0.5),
                      piece_answer(NOT_LISTED), piece_answer(UNSURE, 0.6, others={"S0045 Spring": 0.3}),
                      piece_answer("S0070 Oracle", 0.5, others={"S0067 X": 0.1}))
        output = normalize_field("홍길동, 업무 지원, Express, 스프링부투, 오라클", CATALOG, jev, {})
        self.assertEqual(output["dropped"], ["홍길동"])
        self.assertEqual(reasons(output), ["UNSURE", "NOT_LISTED", "UNSURE", "LOW_PROB"])
        self.assertEqual([issue["target"] for issue in output["issues"]],
                         ["업무 지원", "Express", "스프링부투", "오라클"])
        self.assertEqual(output["issues"][2]["candidates"], [{"id": "S0045", "name": "Spring", "prob": 0.3}])
        self.assertEqual(output["issues"][2]["signals"], {UNSURE: 0.6})
        self.assertEqual(output["issues"][3]["picked"]["id"], "S0070")
        self.assertEqual(output["confirmed"], [])

    def test_piece_with_several_items_goes_to_loop(self):
        jev = FakeJev(piece_answer("S0041 Java", count="여러 개"),
                      loop_answer("S0041 Java"), loop_answer("S0045 Spring"), loop_answer(NO_MORE))
        output = normalize_field("Java Spring", CATALOG, jev, {})
        self.assertEqual(ids(output["confirmed"]), ["S0041", "S0045"])
        self.assertEqual(output["calls"], 4)
        self.assertEqual(jev.calls[1]["state"], {"자유기술": "Java Spring", "이미_고른_기술": []})

    def test_confirmed_elsewhere_removes_low_prob_issue(self):
        jev = FakeJev(piece_answer("S0041 Java", 0.5), piece_answer("S0041 Java", 0.95))
        output = normalize_field("자바, 쟈바", CATALOG, jev, {})
        self.assertEqual(ids(output["confirmed"]), ["S0041"])
        self.assertEqual(output["issues"], [])

    def test_blank_does_not_call_jev(self):
        for raw in ("", "  ", "-", "없음", None):
            jev = FakeJev()
            output = normalize_field(raw, CATALOG, jev, DICTIONARY)
            self.assertEqual((output["confirmed"], output["calls"], jev.calls), ([], 0, []))


class Loop(unittest.TestCase):
    def test_messy_field_uses_first_mode_loop(self):
        jev = FakeJev(loop_answer("S0041 Java"), loop_answer("S0070 Oracle"), loop_answer(NO_MORE))
        output = normalize_field("java/오라클", CATALOG, jev, DICTIONARY)
        self.assertEqual(ids(output["confirmed"]), ["S0041", "S0070"])
        self.assertEqual(set(jev.calls[0]["questions"]), {"next"})
        self.assertIn("find the first", jev.calls[0]["questions"]["next"]["instructions"])
        self.assertEqual(jev.calls[1]["state"]["이미_고른_기술"], ["Java"])
        self.assertEqual(output["issues"], [])

    def test_unsure_switches_to_skip_mode_and_keeps_going(self):
        jev = FakeJev(loop_answer("S0041 Java"), loop_answer(UNSURE, 0.7, {"S0045 Spring": 0.2}),
                      loop_answer("S0070 Oracle"), loop_answer(NO_MORE))
        output = normalize_field("java/스프링부투/오라클", CATALOG, jev, {})
        self.assertEqual(ids(output["confirmed"]), ["S0041", "S0070"])
        self.assertEqual(reasons(output), ["UNSURE"])
        self.assertIn("clearly match one option", jev.calls[2]["questions"]["next"]["instructions"])
        self.assertNotIn(UNSURE, jev.calls[2]["questions"]["next"]["criteria"])
        self.assertNotIn(NOT_LISTED, jev.calls[2]["questions"]["next"]["criteria"])

    def test_not_listed_also_switches(self):
        jev = FakeJev(loop_answer(NOT_LISTED), loop_answer("S0041 Java"), loop_answer(NO_MORE))
        output = normalize_field("Express/java", CATALOG, jev, {})
        self.assertEqual(ids(output["confirmed"]), ["S0041"])
        self.assertEqual(reasons(output), ["NOT_LISTED"])

    def test_low_prob_pick_is_issue_but_stays_in_state_and_first_mode(self):
        jev = FakeJev(loop_answer("S0099 인프라 모니터링", 0.45), loop_answer(NO_MORE))
        output = normalize_field("모니터링/", CATALOG, jev, {})
        self.assertEqual(output["confirmed"], [])
        self.assertEqual(reasons(output), ["LOW_PROB"])
        self.assertEqual(jev.calls[1]["state"]["이미_고른_기술"], ["인프라 모니터링"])
        self.assertIn(UNSURE, jev.calls[1]["questions"]["next"]["criteria"])   # J2 그대로

    def test_loop_pick_just_below_threshold_is_not_confirmed_after_rounding(self):
        jev = FakeJev(loop_answer("S0099 인프라 모니터링", 0.8499), loop_answer(NO_MORE))
        output = normalize_field("모니터링/", CATALOG, jev, {})
        self.assertEqual(output["confirmed"], [])            # 표시용 prob는 0.85로 반올림되지만 확정은 원래 값으로
        self.assertEqual(reasons(output), ["LOW_PROB"])

    def test_low_no_more_is_end_low(self):
        jev = FakeJev(loop_answer("S0041 Java"), loop_answer(NO_MORE, 0.4, {"S0080 X": 0.2}))
        output = normalize_field("java/WAS 튜닝", CATALOG, jev, {})
        self.assertEqual(reasons(output), ["END_LOW"])

    def test_round_limit_counts_both_modes(self):
        jev = FakeJev(loop_answer(UNSURE, 0.6), loop_answer("S0041 Java"))
        output = normalize_field("a/b/c", CATALOG, jev, {}, maximum_rounds=2)
        self.assertEqual(reasons(output), ["UNSURE", "LIMIT"])
        self.assertEqual(output["calls"], 2)

    def test_invalid_choice_is_limit(self):
        jev = FakeJev(loop_answer("S0041 Java"), loop_answer("S0041 Java"))   # 이미 뺀 보기를 다시 고름
        output = normalize_field("java/x", CATALOG, jev, {})
        self.assertEqual(reasons(output), ["LIMIT"])


class CandidatesAndSignals(unittest.TestCase):
    def test_terminals_never_take_candidate_slots(self):
        answer = {"probabilities": {NO_MORE: 0.4, NOT_LISTED: 0.2, UNSURE: 0.1, "S0041 Java": 0.05,
                                    "S0045 Spring": 0.04, "S0070 Oracle": 0.03, "S0099 인프라 모니터링": 0.02,
                                    "S0100 시스템 모니터링": 0.01}}
        self.assertEqual(ids(candidates(answer, CATALOG)), ["S0041", "S0045", "S0070", "S0099", "S0100"])
        self.assertEqual(signals(answer), {NO_MORE: 0.4, NOT_LISTED: 0.2, UNSURE: 0.1})


class Prompts(unittest.TestCase):
    def tearDown(self):
        prompts.set_language("ko")

    def test_role_not_applicable_means_task_description(self):
        self.assertIn("업무", prompt_text("piece_not_applicable", "수행역할"))
        self.assertIn("관련 없는", prompt_text("piece_not_applicable", "기술"))

    def test_english_keeps_korean_state_keys(self):
        prompts.set_language("en")
        text = prompt_text("first", "수행역할")
        self.assertIn("roles", text)
        self.assertIn("state.이미_고른_수행역할", text)
        with self.assertRaises(ValueError):
            prompts.set_language("jp")


class ReviewCard(unittest.TestCase):
    def test_card_has_raw_confirmed_issues_and_candidates(self):
        jev = FakeJev(piece_answer(UNSURE, 0.6, others={"S0045 Spring": 0.3}))
        output = normalize_field("Java, 스프링부투", CATALOG, jev, DICTIONARY)
        card = build_review_card("V0001-001", "tech", "Java, 스프링부투", output, "jev-1.14.0")
        self.assertEqual(card["raw"], "Java, 스프링부투")
        self.assertEqual(ids(card["confirmed"]), ["S0041"])
        self.assertTrue(card["is_review_needed"])
        self.assertEqual(card["issues"][0]["reason_text"], REASONS["UNSURE"])
        self.assertEqual(card["trace"]["model"], "jev-1.14.0")
        self.assertEqual(card["trace"]["prompt_version"], prompts.field_version())

    def test_context_has_other_columns_and_job_profile_but_not_the_field_itself(self):
        row = {"row_id": "V1-001", "project_name": "네트워크 운용", "client": "SKT", "domain": "통신",
               "period": "20130101 - 20130624", "role": "OSS 운영", "tech": "모니터링", "achievement": "로그 정리"}
        profile = {"job_profile": [{"job": "IT Service Operation", "skillset": "Application Maintenance", "x": 1}]}
        context = card_context(("tech",), row, profile)
        self.assertNotIn("tech", context["row"])
        self.assertEqual(context["row"]["role"], "OSS 운영")
        self.assertEqual(context["row"]["achievement"], "로그 정리")
        self.assertEqual(context["person"]["job_profile"],
                         [{"job": "IT Service Operation", "skillset": "Application Maintenance"}])
        self.assertNotIn("role", card_context(("role",), row)["row"])
        self.assertEqual(card_context(("tech",)), {})


class DictionaryLoader(unittest.TestCase):
    def test_keeps_only_certain_aliases(self):
        data = {"entries": [
            {"id": "S1", "aliases": ["Java", "JDK"], "context_required": ["JDK"]},
            {"id": "S2", "aliases": ["Spring", "Boot"]},
            {"id": "S3", "aliases": ["Spring Boot", "Boot"]}]}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as file:
            json.dump(data, file)
        try:
            dictionary = load_dictionary(file.name)
        finally:
            os.unlink(file.name)
        self.assertEqual(dictionary, {"java": "S1", "spring": "S2", "spring boot": "S3"})


class Endpoint(unittest.TestCase):
    def test_accepts_base_with_or_without_v1(self):
        self.assertEqual(endpoint("https://api.typesafe.ai/v1"), "https://api.typesafe.ai/v1/systemone")
        self.assertEqual(endpoint("https://api.typesafe.ai/"), "https://api.typesafe.ai/v1/systemone")
        with self.assertRaises(ValueError):
            endpoint("http://api.typesafe.ai/v1")


if __name__ == "__main__":
    unittest.main()
