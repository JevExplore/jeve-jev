"""판정 모델의 답을 해석한다: 보기 이름 → ID, 그리고 확정 / 재검토 / 사람 확인을 나눈다.

확신도 기준(AUTO_THRESHOLD 0.85, RECHECK_FLOOR 0.7)이 적용되는 곳은 여기 하나다.
표기 판정(stages/judge.py), 프로젝트 판정(stages/project.py), 실험(experiments/)이 함께 쓴다.
"""
from typing import Optional

from .constants import AUTO_THRESHOLD, NONE_LABEL, RECHECK_FLOOR, UNSURE_LABEL, Stage


def entity_id(label: Optional[str]) -> Optional[str]:
    """보기 이름 'S0116 Kubernetes' -> 'S0116'. 공통 보기는 None."""
    if not label or label in (NONE_LABEL, UNSURE_LABEL):
        return None
    return label.split(" ", 1)[0]


def apply_answer(entry: dict, answer: dict, method: str, threshold: float = AUTO_THRESHOLD) -> None:
    """판정 결과를 trace 항목에 적는다. 실체를 골랐고 확률이 기준 이상일 때만 확정(model).

    재검토로 다시 적을 때는 첫 판정을 first에 남긴다.
    """
    if "choice" in entry:
        entry["first"] = {"choice": entry["choice"], "prob": entry["prob"]}
    label = answer.get("choice")
    prob = (answer.get("probabilities") or {}).get(label)
    found = entity_id(label)
    decided = found is not None and prob is not None and prob >= threshold
    entry.update({
        "id": found, "method": method,
        "stage": (Stage.MODEL if decided else Stage.REVIEW).value,
        "choice": label, "prob": prob, "confidence": answer.get("confidence"),
    })


def needs_recheck(entry: dict) -> bool:
    """실체를 골랐지만 확률이 재검토 구간인 판정 (아직 재검토하지 않은 것)."""
    prob = entry.get("prob")
    return (entry["stage"] == Stage.REVIEW.value and entry.get("id") is not None and "first" not in entry
            and prob is not None and RECHECK_FLOOR <= prob < AUTO_THRESHOLD)
