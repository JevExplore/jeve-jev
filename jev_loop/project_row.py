"""프로젝트 이력 한 건의 정규화.

0. 공통 파싱 (코드): 기간 파싱, 입사 전 여부
1. 세 갈래를 병렬로 돌린다. 갈래끼리는 서로의 결과를 보지 않는다
   - 고객사 → 프로젝트 (도메인, 프로그램 포함)
   - 기술
   - 역할
2. 마무리: 같은 사람의 프로젝트 중복 확인 (아직 하지 않음)
"""
from concurrent.futures import ThreadPoolExecutor

from .client_project import load_client_project_masters, normalize_client_project
from .data import FIELDS, dictionary_path, load_catalog, load_dictionary, parse_period
from .field_pipeline import DEFAULT_MAXIMUM_ROUNDS, DEFAULT_THRESHOLD, normalize_field
from .review_card import build_review_card, finish_client_project

CLIENT_PROJECT = "client_project"
BRANCHES = (CLIENT_PROJECT, "tech", "role")


def parse_common(row, profile):
    """세 갈래가 함께 쓰는 구조 칸. 날짜는 YYYYMMDD 문자열이라 문자열로 비교한다.

    기간을 못 읽으면 입사 전 여부도 정하지 않는다(None).
    """
    period = parse_period(row.get("period"))
    if period is None:
        return {"period_start": None, "period_end": None, "is_before_joining": None}
    joined = (profile or {}).get("ax_start_year") or ""
    return {"period_start": period[0], "period_end": period[1], "is_before_joining": period[0] < joined}


def load_resources(branches=BRANCHES, use_dictionary=True):
    """갈래마다 master와 사전. 사전 파일이 없으면 사전 없이 돈다."""
    resources = {}
    for branch in branches:
        dictionary_field = "client" if branch == CLIENT_PROJECT else branch
        path = dictionary_path(dictionary_field)
        dictionary = load_dictionary(path) if use_dictionary and path.exists() else None
        if branch == CLIENT_PROJECT:
            resources[branch] = {"masters": load_client_project_masters(), "dictionary": dictionary}
        else:
            resources[branch] = {"catalog": load_catalog(branch), "dictionary": dictionary}
    return resources


def normalize_field_card(field, row, profile, resources, ask_jev,
                         threshold=DEFAULT_THRESHOLD, maximum_rounds=DEFAULT_MAXIMUM_ROUNDS):
    """기술 또는 역할 갈래 하나 → User2 검토 카드."""
    specification = FIELDS[field]
    raw = row.get(specification["raw_key"])
    resource = resources[field]
    result = normalize_field(raw, resource["catalog"], ask_jev, resource["dictionary"], specification["noun"],
                             threshold, maximum_rounds)
    return build_review_card(row["row_id"], field, raw, result, getattr(ask_jev, "served_model", None),
                             row, profile)


def normalize_client_project_branch(row, common, resources, ask_jev, threshold=DEFAULT_THRESHOLD,
                                    use_achievement=True):
    """고객사 → 프로젝트 갈래 하나 → 정답과 같은 키의 결과 + 검토 항목."""
    resource = resources[CLIENT_PROJECT]
    result = normalize_client_project(row, common, ask_jev, resource["masters"], resource["dictionary"],
                                      threshold, use_achievement)
    return finish_client_project(result, getattr(ask_jev, "served_model", None))


def normalize_project_row(row, profile, resources, ask_jev, branches=BRANCHES, threshold=DEFAULT_THRESHOLD,
                          maximum_rounds=DEFAULT_MAXIMUM_ROUNDS, use_achievement=True):
    """이력 한 건 → {row_id, common, branches: {client_project, tech, role}}."""
    common = parse_common(row, profile)
    with ThreadPoolExecutor(max_workers=len(branches)) as pool:
        futures = {}
        for branch in branches:
            if branch == CLIENT_PROJECT:
                futures[branch] = pool.submit(normalize_client_project_branch, row, common, resources, ask_jev,
                                              threshold, use_achievement)
            else:
                futures[branch] = pool.submit(normalize_field_card, branch, row, profile, resources, ask_jev,
                                              threshold, maximum_rounds)
        results = {branch: future.result() for branch, future in futures.items()}
    return {"row_id": row["row_id"], "common": common, "branches": results}
