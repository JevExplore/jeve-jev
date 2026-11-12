"""3단계 판정: 규칙으로 못 푼 고객사·역할·기술 표기를 판정 모델에 묻는다.

표기마다 한 번만 묻는다. 같은 표기가 여러 행에 나와도 판정 하나를 모든 행에 쓴다.
확률이 재검토 구간(0.7~0.85)이면 그 표기가 나온 이력 예시를 붙여 한 번 더 묻는다.
(행 문맥이 필요한 프로젝트 판정은 stages/project.py에서 행마다 묻는다.)
"""
import json
from typing import Dict, Iterable, List, Optional, Tuple

from ..constants import AUTO_THRESHOLD, BATCH_BYTES, NONE_LABEL, RECHECK_FLOOR, UNSURE_LABEL, Field, Stage
from ..master import Master
from ..models.jev import TokenLimitError

# 칸별 (칸 이름, 질문 문장, 판정 기준, '해당 없음' 설명, '판단 불가' 설명)
_SPEC = {
    Field.CLIENT: (
        "고객사",
        "고객사 칸의 표기 「{}」가 가리키는 고객사는 어디인가? ",
        "같은 법인이면 같은 고객사다. 법인 표기((주), 주식회사)와 한글 음차·영문 표기 차이, 옛 이름은 무시한다. "
        "같은 그룹의 계열사는 서로 다른 고객사다.",
        "회사가 아니거나 위 목록에 없는 회사",
        "어느 회사인지 정할 단서가 부족함",
    ),
    Field.ROLE: (
        "수행역할",
        "역할 조각 「{}」는 어느 역할인가? ",
        "역할은 프로젝트에서 맡은 자리(직책)다. 분야 접두어는 역할을 바꾸지 않는다. "
        "분야만 적은 개발 표기는 개발자, 인프라 실무 표기는 엔지니어로 본다. "
        "자리 이름 없이 업무만 적었으면 그 업무를 맡는 자리로 본다. 조직 직위(팀장)는 역할이 아니다.",
        "프로젝트에서 맡은 자리가 아닌 값(조직 직위, 업무나 시스템 이름 등)",
        "여러 역할 중 어느 것인지 표기만으로 정할 수 없음",
    ),
    Field.TECH: (
        "보유기술",
        "기술 조각 「{}」는 어느 항목인가? ",
        "목록에는 제품(언어, 프레임워크, DB, 미들웨어, 클라우드, 장비)과 업무 역량(프로젝트 관리, 품질, 아키텍처, 인프라 설계·관리)이 함께 있다. "
        "버전, 제품군 접미어, 한글 표기, 약어 차이는 무시한다. 하위 모듈이나 이전 제품은 그 제품군의 대표 항목으로 본다. "
        "업무를 서술한 말은 그 업무에 해당하는 역량 항목으로 본다.",
        "위 목록의 어느 항목에도 해당하지 않음",
        "어느 항목인지 정할 단서가 부족함",
    ),
}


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


def _examples(entries: List[dict], rows: Dict[str, object], limit: int = 3) -> List[dict]:
    """표기가 나온 이력 중 서로 다른 프로젝트명 몇 개를 문맥 예시로 뽑는다."""
    examples, seen = [], set()
    for entry in entries:
        row = rows.get(entry["row_id"])
        if row is None or row.project_name in seen:
            continue
        seen.add(row.project_name)
        examples.append({"프로젝트명": row.project_name, "고객사 칸": row.client,
                         "역할 조각": row.role_pieces, "기술 조각": row.tech_pieces})
        if len(examples) == limit:
            break
    return examples


class QuestionBuilder:
    """마스터 전체를 보기로 한 Choice 질문을 만든다. 보기 이름은 'ID 표시명'."""

    def __init__(self, master: Master):
        domains = {d["id"]: d["name"] for d in master.domains}
        options = {
            Field.CLIENT: {
                "{} {}".format(c["id"], c.get("display_name") or c["name"]): ", ".join(
                    ["공시명 {}".format(c["name"])]
                    + (["약어 {}".format(c["abbr"])] if c.get("abbr") else [])
                    + ["도메인 {}".format(domains.get(c.get("domain_id"), "-"))]
                )
                for c in master.clients
            },
            Field.ROLE: {
                "{} {}".format(r["id"], r["name"]): "{}, {}".format(r.get("full_name"), r.get("ko_name"))
                for r in master.roles
            },
            Field.TECH: {"{} {}".format(t["id"], t["name"]): t.get("category") for t in master.techs},
        }
        self.criteria: Dict[Field, dict] = {
            field: dict(entities, **{NONE_LABEL: _SPEC[field][3], UNSURE_LABEL: _SPEC[field][4]})
            for field, entities in options.items()
        }

    def question(self, field: Field, raw: str) -> dict:
        _, sentence, rule = _SPEC[field][:3]
        return {"type": "choice", "instructions": sentence.format(raw) + rule, "criteria": self.criteria[field]}

    @staticmethod
    def state(field: Field) -> dict:
        return {"작업": "구성원 프로필의 프로젝트 이력 칸에 적힌 표기를 회사 표준 목록에 연결한다",
                "칸": _SPEC[field][0]}


_MODEL_NAME_MARGIN = 64        # 요청에 들어갈 모델 이름 자리 (이름은 판정 모델마다 다르다)


def _size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _batches(questions: Dict[str, dict], state=None, limit: int = BATCH_BYTES) -> List[Dict[str, dict]]:
    """보낼 요청 전체(state, 질문 ID, JSON 래퍼 포함)의 크기가 limit을 넘지 않게 묶는다.

    질문 하나만으로 limit을 넘으면 나눌 수 없으므로 혼자 보낸다. 모델 한도까지 넘으면 _ask가 알린다.
    """
    base = _size({"model": "", "state": state, "questions": {}}) + _MODEL_NAME_MARGIN
    batches, current, size = [], {}, base
    for qid, question in questions.items():
        cost = _size(qid) + _size(question) + 4      # '"q1": {...}, ' 의 ': '와 ', '
        if current and size + cost > limit:
            batches.append(current)
            current, size = {}, base
        current[qid] = question
        size += cost
    return batches + ([current] if current else [])


def _ask(judge, state: dict, questions: Dict[str, dict]) -> Dict[str, dict]:
    """한도를 넘으면 질문을 반으로 나눠 다시 묻는다."""
    try:
        return judge.ask(state, questions)
    except TokenLimitError:
        if len(questions) == 1:
            raise
        items = list(questions.items())
        half = len(items) // 2
        return {**_ask(judge, state, dict(items[:half])), **_ask(judge, state, dict(items[half:]))}


def judge_surfaces(entries: Iterable[dict], builder: QuestionBuilder, judge,
                   rows: Optional[Dict[str, object]] = None, threshold: float = AUTO_THRESHOLD) -> Dict[str, int]:
    """미판정 항목의 표기를 칸별로 모아 표기마다 한 번 묻고, 같은 표기의 모든 항목에 적용한다.

    rows(row_id -> RowPieces)를 주면 재검토 구간의 표기를 이력 예시와 함께 다시 묻는다.
    물어본 고유 표기 수와 재검토한 표기 수를 돌려준다.
    """
    groups: Dict[Tuple[Field, str], List[dict]] = {}
    for entry in entries:
        if entry["stage"] == Stage.PENDING.value and entry["raw"]:
            field = Field(entry["field"])
            if field in _SPEC:
                groups.setdefault((field, entry["raw"]), []).append(entry)

    for field in _SPEC:
        surfaces = [raw for f, raw in groups if f is field]
        questions = {"q{}".format(i): builder.question(field, raw) for i, raw in enumerate(surfaces)}
        for batch in _batches(questions, builder.state(field)):
            answers = _ask(judge, builder.state(field), batch)
            for qid in batch:
                for entry in groups[(field, surfaces[int(qid[1:])])]:
                    apply_answer(entry, answers[qid], judge.name, threshold)

    rechecked = 0
    for (field, raw), group in groups.items():
        if rows is None or not needs_recheck(group[0]):
            continue
        state = dict(builder.state(field), **{"표기": raw, "이 표기가 나온 이력 예시": _examples(group, rows)})
        answer = judge.ask(state, {"q": builder.question(field, raw)})["q"]
        for entry in group:
            apply_answer(entry, answer, judge.name + "_recheck", threshold)
        rechecked += 1
    return {"판정한 고유 표기": len(groups), "재검토한 표기": rechecked}
