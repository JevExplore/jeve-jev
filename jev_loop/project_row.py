"""프로젝트 이력 한 건의 정규화와 User2 검토 정보.

0. 공통 파싱 (코드): 기간 세 꼴(날짜 범위, 기준일 뒤 예정 종료, N년 M개월), 입사 전 여부
1. 세 갈래를 병렬로 돌린다. 갈래끼리는 서로의 결과를 보지 않는다
   - 고객사 → 프로젝트 (client_project.py). 고객사 빈칸, 개월 수 기간 경로 포함
   - 기술, 역할 (field_pipeline.py, 같은 흐름에 master와 사전만 다름)
2. 마무리: 승인된 행을 사람 단위 참여로 묶는다 (participation.py)
"""
import datetime
import os
import time
from concurrent.futures import ThreadPoolExecutor

from . import prompts
from .client_project import load_client_project_masters, normalize_client_project
from .data import (
    FIELDS,
    clean_text,
    dictionary_path,
    load_catalog,
    load_dictionary,
    load_dictionary_excluded,
    parse_duration,
    parse_period,
    to_date,
)
from .field_pipeline import DEFAULT_MAXIMUM_ROUNDS, DEFAULT_THRESHOLD, normalize_field

CLIENT_PROJECT = "client_project"
BRANCHES = (CLIENT_PROJECT, "tech", "role")

# User2로 보내는 이유. 자동 확정 조건(사전 완전일치, 또는 보기 확률이 기준 이상)을 못 채우면 모두 여기로 간다.
REASONS = {
    "LOW_PROB": "보기를 골랐지만 확률이 기준보다 낮음",
    "UNSURE": "판단 불가",
    "NOT_LISTED": "master 목록에 없음 (추가 후보)",
    "END_LOW": "끝내는 확률이 낮음 (빠진 표현이 있을 수 있음)",
    "LIMIT": "최대 회차 도달 또는 응답 형식 오류",
    "NEW_CLIENT": "처음 보는 고객사 (입사 전 이력), 새 고객사로 등록 대기",
    "NO_CANDIDATE": "고객사와 SK(주)에 프로젝트 후보가 없음",
    "PROJECT_PERIOD_CONFLICT": "참여 기간을 포함하는 마스터 계약이 없음",
    "PERIOD_FORMAT": "기간을 읽을 수 없음",
    "HIRE_DATE_UNKNOWN": "입사일이 없어 입사 전인지 알 수 없음",
    "CLIENT_BLANK": "고객사 칸이 비어 있고 프로젝트도 확정하지 못함 (고객사는 프로젝트로 채움)",
    "DURATION_ONLY": "기간이 개월 수뿐이고 프로젝트도 확정하지 못함 (입사 전 여부도 모름)",
}

# User2가 판단할 때 함께 보는 같은 이력의 다른 칸. Jev에는 보내지 않는다.
CONTEXT_KEYS = ("project_name", "client", "domain", "period", "role", "tech", "achievement", "customer_coverage")


def as_of_date(value=None):
    """예정 종료를 가르는 기준일 YYYYMMDD (value, JEVE_AS_OF, 없으면 오늘). 날짜가 아니면 ValueError.

    날짜를 문자열로 비교하므로 2026-12-01처럼 적으면 조용히 틀린다. 그래서 여기서 막는다."""
    text = (value or os.getenv("JEVE_AS_OF", "")).strip() or datetime.date.today().strftime("%Y%m%d")
    if to_date(text) is None:
        raise ValueError("기준일은 YYYYMMDD 날짜여야 합니다: {!r}".format(text))
    return text


def parse_common(row, profile, as_of=None):
    """세 갈래가 함께 쓰는 구조 칸. 날짜는 YYYYMMDD 문자열이라 문자열로 비교한다.

    기간이나 입사일을 못 읽으면 입사 전 여부는 정하지 않는다(None). 개월 수만 적힌 기간은 날짜가 없어
    입사 전 여부를 프로젝트를 찾은 뒤에 정한다.
    """
    period = parse_period(row.get("period"))
    joined = (profile or {}).get("ax_start_year")
    common = {"period_start": None, "period_end": None, "is_before_joining": None,
              "duration_months": None, "period_end_type": None}
    if period is None:
        common["duration_months"] = parse_duration(row.get("period"))
        if common["duration_months"] is not None:
            common["period_end_type"] = "recorded"
        return common
    common.update(period_start=period[0], period_end=period[1],
                  is_before_joining=period[0] < joined if joined else None,
                  period_end_type="planned" if period[1] > (as_of or as_of_date()) else "recorded")
    return common


def card_context(own_key, row=None, profile=None):
    """같은 이력의 다른 칸 원문과 그 사람의 직무. 검토 중인 칸은 raw에 있으니 뺀다."""
    context = {}
    if row:
        context["row"] = {key: row.get(key) for key in CONTEXT_KEYS if key not in own_key and key in row}
    if profile:
        context["person"] = {"job_profile": [{"job": job.get("job"), "skillset": job.get("skillset")}
                                             for job in profile.get("job_profile", [])]}
    return context


def with_reason_text(issues):
    return [dict(issue, reason_text=REASONS[issue["reason"]]) for issue in issues]


def build_review_card(row_id, field, raw, result, model=None, row=None, profile=None):
    """기술, 역할 카드: 원문 전체, 같은 이력의 맥락, 확정된 것, 검토 항목과 후보별 확률."""
    return {
        "row_id": row_id,
        "field": field,
        "raw": raw,
        "context": card_context((FIELDS[field]["raw_key"],), row, profile),
        "confirmed": result["confirmed"],
        "issues": with_reason_text(result["issues"]),
        "dropped": result["dropped"],
        "is_review_needed": bool(result["issues"]),
        "trace": {"model": model, "prompt_version": prompts.field_version(),
                  "calls": result["calls"], "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                  "steps": result["steps"]},
    }


def load_resources(branches=BRANCHES, use_dictionary=True):
    """갈래마다 master와 사전. 사전 파일이 없으면 사전 없이 돈다."""
    resources = {}
    for branch in branches:
        path = dictionary_path("client" if branch == CLIENT_PROJECT else branch)
        dictionary = load_dictionary(path) if use_dictionary and path.exists() else None
        excluded = load_dictionary_excluded(path) if use_dictionary and path.exists() else set()
        if branch == CLIENT_PROJECT:
            resources[branch] = {"masters": load_client_project_masters(), "dictionary": dictionary,
                                 "excluded": excluded}
        else:
            resources[branch] = {"catalog": load_catalog(branch), "dictionary": dictionary, "excluded": excluded}
    return resources


def normalize_field_card(field, row, profile, resources, ask_jev,
                         threshold=DEFAULT_THRESHOLD, maximum_rounds=DEFAULT_MAXIMUM_ROUNDS):
    """기술 또는 역할 갈래 하나 → User2 검토 카드."""
    specification = FIELDS[field]
    raw = row.get(specification["raw_key"])
    resource = resources[field]
    result = normalize_field(clean_text(raw), resource["catalog"], ask_jev, resource["dictionary"],
                             specification["noun"], threshold, maximum_rounds)
    return build_review_card(row["row_id"], field, raw, result, getattr(ask_jev, "served_model", None),
                             row, profile)


def normalize_client_project_branch(row, profile, common, resources, ask_jev, threshold=DEFAULT_THRESHOLD,
                                    use_achievement=True, strict_project_period=False):
    """고객사 → 프로젝트 갈래 하나 → 정답과 같은 키의 결과 + 검토 항목과 맥락."""
    resource = resources[CLIENT_PROJECT]
    result = normalize_client_project(row, common, ask_jev, resource["masters"], resource["dictionary"],
                                      threshold, use_achievement, strict_project_period)
    issues = with_reason_text(result["issues"])
    return dict(result, issues=issues, is_review_needed=bool(issues),
                context=card_context(("client", "project_name"), row, profile) if issues else {},
                trace={"model": getattr(ask_jev, "served_model", None),
                       "prompt_version": prompts.client_project_version(),
                       "time": time.strftime("%Y-%m-%dT%H:%M:%S%z")})


def normalize_project_row(row, profile, resources, ask_jev, branches=BRANCHES, threshold=DEFAULT_THRESHOLD,
                          maximum_rounds=DEFAULT_MAXIMUM_ROUNDS, use_achievement=True, as_of=None,
                          strict_project_period=False):
    """이력 한 건 → {row_id, common, branches: {client_project, tech, role}}."""
    common = parse_common(row, profile, as_of)
    with ThreadPoolExecutor(max_workers=len(branches)) as pool:
        futures = {}
        for branch in branches:
            if branch == CLIENT_PROJECT:
                futures[branch] = pool.submit(normalize_client_project_branch, row, profile, common, resources,
                                              ask_jev, threshold, use_achievement, strict_project_period)
            else:
                futures[branch] = pool.submit(normalize_field_card, branch, row, profile, resources, ask_jev,
                                              threshold, maximum_rounds)
        results = {branch: future.result() for branch, future in futures.items()}
    return {"row_id": row["row_id"], "common": common, "branches": results}
