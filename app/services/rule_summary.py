"""LLM 없이 만드는 인물 3줄 요약. OpenAI 키가 없을 때 쓴다 (app/services/profile_summary.py).

요약 입력(build_summary_input)에 있는 것만 센다. AI 요약과 같은 틀이다.
1. 어떤 사람인지: 주 도메인, 주 역할, 사내 프로젝트 수
2. 무엇을 많이 썼는지: 많이 쓴 기술과 숙련도
3. 요즘 무엇을 했는지: 최근 3년 참여. 없으면 자격증이나 포상
앞 줄에 쓸 근거가 없으면 뒤 줄로 채우고, 그래도 모자라면 줄 수를 줄인다. 없는 내용을 지어내지 않는다.
"""
from collections import Counter

RULE_MODEL = "rule"  # summary_model에 남기는 값. AI 요약과 구분한다
RULE_VERSION = "rule-v1"
SKILLS = 3  # 보여 줄 기술 수


def rule_summary(summary_input, as_of):
    """세 줄까지. 쓸 근거가 하나도 없으면 None. as_of는 최근 3년과 진행 중을 가른 기준일."""
    works = summary_input["participations"]
    lines = [who(works, summary_input["project_count"]), skilled(summary_input["skills"]),
             lately([w for w in works if w["recent"]], as_of), listed(summary_input)]
    return "\n".join([line for line in lines if line][:3]) or None


def who(works, projects):
    in_house = [w for w in works if not w["pre_hire"]]
    if not (mostly := main(in_house or works)):
        return None
    if not in_house:
        return f"입사 전 이력을 보면 {mostly}입니다."
    return f"사내 프로젝트 {projects}개에 참여했고, {mostly}입니다." if projects else f"{mostly}입니다."


def lately(works, as_of):
    """요약은 이력이 바뀔 때만 다시 만들어서, 언제 기준인지 적어 둔다."""
    if not (mostly := main(works)):
        return None
    ongoing = sum(w["ongoing"] for w in works)
    return f"최근 3년({as_of:%Y-%m} 기준)에는 {len(works)}건에 참여했고{f' {ongoing}건은 진행 중이며' if ongoing else ''}, {mostly}입니다."


def skilled(skills):
    """많이 쓴 기술부터 (입력이 이미 쓴 프로젝트 수 순서다). 쓴 기록이 없으면 보유로 등록한 기술."""
    used = [s for s in skills if s["project_count"]]
    shown = [f"{s['name']}(숙련도 {s['proficiency']})" if s["proficiency"] else s["name"] for s in (used or skills)[:SKILLS]]
    return f"{'많이 쓴' if used else '보유'} 기술은 {', '.join(shown)}입니다." if shown else None


def listed(summary_input):
    named = [f"{label} {item[key]}" + (f"({item['year']}년)" if item["year"] else "")
             for label, field, key in (("대표 자격증은", "certifications", "name"), ("대표 포상은", "awards", "title")) for item in summary_input[field]]
    return f"{', '.join(named)}입니다." if named else None


def main(works):
    """"주 분야는 통신, 주 역할은 PM·PL". 참여 건수가 가장 많은 것이고, 비슷하게(절반 넘게) 많은 것이 있으면 하나 더 적는다.
    분야와 역할은 따로 센 것이라 "통신 분야에서 PM"처럼 붙여 쓰지 않는다. 그 분야에서 그 역할을 안 했을 수 있다."""
    place, role = most(w["domain"] for w in works), most(role for w in works for role in w["roles"])
    return ", ".join(filter(None, [place and f"주 분야는 {place}", role and f"주 역할은 {role}"]))


def most(values):
    counts = Counter(v for v in values if v)  # 건수가 같으면 최근 것이 먼저 (입력이 최근 순서다)
    top = counts.most_common(2)
    return "·".join(value for value, n in top if n * 2 > top[0][1]) if top else None
