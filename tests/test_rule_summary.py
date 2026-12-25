"""OpenAI 키가 없을 때 만드는 규칙 요약."""

import unittest
from datetime import date

from app.services.rule_summary import rule_summary


def work(domain="통신", roles=("PM",), recent=False, pre_hire=False, ongoing=False):
    return {"domain": domain, "roles": list(roles), "duration_months": 6, "ongoing": ongoing, "pre_hire": pre_hire, "recent": recent}


def skill(name, proficiency="상", project_count=3, declared=False):
    return {"name": name, "proficiency": proficiency, "project_count": project_count, "declared": declared}


def summarized(works=(), skills=(), certifications=(), awards=(), projects=None):
    in_house = sum(not w["pre_hire"] for w in works)
    text = rule_summary({"project_count": in_house if projects is None else projects, "participations": list(works), "skills": list(skills),
                         "certifications": list(certifications), "awards": list(awards)}, date(2026, 12, 1))
    return text and text.split("\n")


CERT, AWARD = {"name": "정보처리기사", "year": 2018}, {"title": "올해의 PL", "year": 2023}


class RuleSummaryTest(unittest.TestCase):
    def test_who_skilled_lately(self):
        works = [work("제조", ["PL"], recent=True, ongoing=True), work("제조", ["PL"], recent=True), work("통신"), work("통신"), work("통신")]
        self.assertEqual(summarized(works, [skill("Java"), skill("Spring", "중"), skill("Oracle", None), skill("Kafka")], [CERT], [AWARD]), [
            "사내 프로젝트 5개에 참여했고, 주 분야는 통신·제조, 주 역할은 PM·PL입니다.",
            "많이 쓴 기술은 Java(숙련도 상), Spring(숙련도 중), Oracle입니다.",
            "최근 3년(2026-12 기준)에는 2건에 참여했고 1건은 진행 중이며, 주 분야는 제조, 주 역할은 PL입니다.",
        ])

    def test_second_value_is_named_only_when_close(self):
        works = [work("통신", ["PM"]), work("통신", ["PM"]), work("통신", ["PM"]), work("통신", ["PM"]), work("제조", ["PL"]), work("제조", ["PL"])]
        self.assertEqual(summarized(works)[0], "사내 프로젝트 6개에 참여했고, 주 분야는 통신, 주 역할은 PM입니다.")
        # 건수가 같으면 최근 것이 먼저다. 입력은 최근 순서로 온다
        self.assertIn("주 분야는 제조·통신,", summarized([work("제조"), work("통신")])[0])

    def test_domain_and_role_are_counted_separately(self):
        """통신에서 PM을 한 적이 없으면 "통신 분야에서 PM"으로 읽히게 쓰지 않는다. 건수는 최근 참여 전체다."""
        works = [work("통신", [role], recent=True) for role in ("개발자", "QA", "DBA", "설계자")] + [work("제조", ["PM"], recent=True)] * 2
        self.assertEqual(summarized(works)[1], "최근 3년(2026-12 기준)에는 6건에 참여했고, 주 분야는 통신, 주 역할은 PM입니다.")

    def test_used_skills_come_before_declared_ones(self):
        self.assertEqual(summarized(skills=[skill("Java", project_count=0, declared=True), skill("Kafka", project_count=1)]), ["많이 쓴 기술은 Kafka(숙련도 상)입니다."])

    def test_certificate_and_award_fill_missing_lines(self):
        self.assertEqual(summarized([work()], [skill("Java")], [CERT], [AWARD])[2], "대표 자격증은 정보처리기사(2018년), 대표 포상은 올해의 PL(2023년)입니다.")
        self.assertEqual(summarized([work(recent=True)], [], [{"name": "AWS SAA", "year": None}])[1:], [
            "최근 3년(2026-12 기준)에는 1건에 참여했고, 주 분야는 통신, 주 역할은 PM입니다.", "대표 자격증은 AWS SAA입니다."])

    def test_says_only_what_is_known(self):
        self.assertIsNone(summarized())
        self.assertIsNone(summarized([work(None, [])]))
        self.assertEqual(summarized([work(None, ["PM"])]), ["사내 프로젝트 1개에 참여했고, 주 역할은 PM입니다."])
        self.assertEqual(summarized([work("통신", [])]), ["사내 프로젝트 1개에 참여했고, 주 분야는 통신입니다."])
        self.assertEqual(summarized(skills=[skill("Java", "하", 0, True)]), ["보유 기술은 Java(숙련도 하)입니다."])

    def test_pre_hire_work_is_not_counted_as_in_house(self):
        self.assertEqual(summarized([work(pre_hire=True)]), ["입사 전 이력을 보면 주 분야는 통신, 주 역할은 PM입니다."])
        works = [work("제조", ["PL"]), work(pre_hire=True), work(pre_hire=True)]
        self.assertEqual(summarized(works), ["사내 프로젝트 1개에 참여했고, 주 분야는 제조, 주 역할은 PL입니다."])


if __name__ == "__main__":
    unittest.main()
