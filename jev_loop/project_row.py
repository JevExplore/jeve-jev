"""프로젝트 이력 한 건의 정규화.

0. 공통 파싱 (코드): 기간 파싱, 입사 전 여부
1. 세 갈래를 병렬로 돌린다. 갈래끼리는 서로의 결과를 보지 않는다
   - 고객사 → 프로젝트 (아직 구현하지 않음)
   - 기술
   - 역할
2. 마무리: 같은 사람의 프로젝트 중복 확인 (고객사 → 프로젝트 갈래가 생기면 추가)
"""
from concurrent.futures import ThreadPoolExecutor

from .data import FIELDS, dictionary_path, load_catalog, load_dictionary
from .field_pipeline import DEFAULT_MAXIMUM_ROUNDS, DEFAULT_THRESHOLD, normalize_field
from .review_card import build_review_card

BRANCHES = ("client_project", "tech", "role")


def parse_period(period):
    """'20250901 - 20260225' → ('20250901', '20260225'). 형식이 다르면 (None, None)."""
    if not isinstance(period, str):
        return None, None
    parts = [part.strip() for part in period.split("-")]
    if len(parts) != 2 or not all(len(part) == 8 and part.isdigit() for part in parts):
        return None, None
    return parts[0], parts[1]


def parse_common(row, profile):
    """세 갈래가 함께 쓰는 구조 칸. 날짜는 YYYYMMDD 문자열이라 문자열로 비교한다."""
    start, end = parse_period(row.get("period"))
    joined = (profile or {}).get("ax_start_year")
    is_before_joining = bool(start and joined and start < joined)
    return {"period_start": start, "period_end": end, "is_before_joining": is_before_joining}


def load_field_resources(fields=("tech", "role"), use_dictionary=True):
    """칸마다 master 보기와 사전. 사전 파일이 없으면 사전 없이 돈다."""
    resources = {}
    for field in fields:
        path = dictionary_path(field)
        dictionary = load_dictionary(path) if use_dictionary and path.exists() else None
        resources[field] = {"catalog": load_catalog(field), "dictionary": dictionary}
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


def normalize_client_project(row, common):
    """고객사 → 프로젝트 갈래. 아직 구현하지 않아 원문만 넘긴다."""
    return {"status": "not_implemented", "client": row.get("client"), "project_name": row.get("project_name"),
            "is_before_joining": common["is_before_joining"]}


def normalize_project_row(row, profile, resources, ask_jev, fields=("tech", "role"),
                          threshold=DEFAULT_THRESHOLD, maximum_rounds=DEFAULT_MAXIMUM_ROUNDS):
    """이력 한 건 → {row_id, common, branches: {client_project, tech, role}}."""
    common = parse_common(row, profile)
    with ThreadPoolExecutor(max_workers=len(fields) + 1) as pool:
        futures = {"client_project": pool.submit(normalize_client_project, row, common)}
        for field in fields:
            futures[field] = pool.submit(normalize_field_card, field, row, profile, resources, ask_jev,
                                         threshold, maximum_rounds)
        branches = {name: future.result() for name, future in futures.items()}
    return {"row_id": row["row_id"], "common": common, "branches": branches}
