"""User2 검토 카드. 칸 하나에 한 장이고, 검토할 것이 없으면 is_review_needed가 False다."""
import time

from . import PROMPT_VERSION, prompts
from .prompts import CLIENT_PROJECT_PROMPT_VERSION
from .data import FIELDS

# User2로 보내는 이유. 자동 확정 조건(사전 완전일치, 또는 보기 확률이 기준 이상)을 못 채우면 모두 여기로 간다.
REASONS = {
    "LOW_PROB": "보기를 골랐지만 확률이 기준보다 낮음",
    "UNSURE": "판단 불가",
    "NOT_LISTED": "master 목록에 없음 (추가 후보)",
    "END_LOW": "끝내는 확률이 낮음 (빠진 표현이 있을 수 있음)",
    "LIMIT": "최대 회차 도달 또는 응답 형식 오류",
    "NO_CANDIDATE": "고객사와 기간에 맞는 프로젝트 후보가 없음",
    "CLIENT_MISMATCH": "고른 프로젝트의 고객사가 확정한 고객사와 다름",
    "PERIOD_FORMAT": "기간을 읽을 수 없음",
    "DOMAIN_UNKNOWN": "도메인이 master 이름과 맞지 않음",
}

# User2가 판단할 때 함께 보는 같은 이력의 다른 칸. Jev에는 보내지 않는다.
CONTEXT_KEYS = ("project_name", "client", "domain", "period", "role", "tech", "achievement", "customer_coverage")


def card_context(field, row=None, profile=None):
    """같은 이력의 다른 칸 원문과 그 사람의 직무. 검토 중인 칸 자체는 raw에 있으니 뺀다."""
    context = {}
    if row:
        own_key = FIELDS[field]["raw_key"]
        context["row"] = {key: row.get(key) for key in CONTEXT_KEYS if key != own_key and key in row}
    if profile:
        context["person"] = {"job_profile": [{"job": job.get("job"), "skillset": job.get("skillset")}
                                             for job in profile.get("job_profile", [])]}
    return context


def build_review_card(row_id, field, raw, result, model=None, row=None, profile=None):
    """원문 전체, 같은 이력의 맥락, 확정된 것, 검토 항목과 후보별 확률을 담는다."""
    return {
        "row_id": row_id,
        "field": field,
        "raw": raw,
        "context": card_context(field, row, profile),
        "confirmed": result["confirmed"],
        "issues": [dict(issue, reason_text=REASONS[issue["reason"]]) for issue in result["issues"]],
        "dropped": result["dropped"],
        "is_review_needed": bool(result["issues"]),
        "trace": {"model": model, "prompt_version": PROMPT_VERSION + "-" + prompts.language,
                  "calls": result["calls"], "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                  "steps": result["steps"]},
    }


def finish_client_project(result, model=None):
    """고객사 → 프로젝트 결과에 검토 이유 설명, 검토 필요 여부, 추적 정보를 붙인다."""
    issues = [dict(issue, reason_text=REASONS[issue["reason"]]) for issue in result["issues"]]
    return dict(result, issues=issues, is_review_needed=bool(issues),
                trace={"model": model, "prompt_version": CLIENT_PROJECT_PROMPT_VERSION,
                       "time": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
