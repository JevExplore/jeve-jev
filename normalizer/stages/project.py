"""4단계 프로젝트 연결: 이력 줄을 프로젝트 마스터의 프로젝트 하나에 잇는다.

1) 입사 전 줄은 사내 프로젝트가 없다 (project_id null로 확정)
2) 고객사와 참여 기간에 맞는 프로젝트가 하나뿐이면 확정
3) 여럿이면 판정 모델이 후보 중에서 고른다 (행마다 묻는다. 프로젝트명만으로는 연도·단계를 못 가린다)
4) 확률이 재검토 구간이면 같은 사람의 앞뒤 이력을 붙여 한 번 더 묻는다
"""
from typing import List, Optional

from ..constants import AUTO_THRESHOLD, NONE_LABEL, UNSURE_LABEL, Field, Method, Stage
from ..master import Master
from .judge import apply_answer, needs_recheck
from .preprocess import RowPieces

_RULE = (
    "이 이력이 가리키는 사내 프로젝트는 후보 중 무엇인가? "
    "프로젝트명의 연도 접두, 고객사 약칭, 팀·단계 접미어, 계약 코드, 코드명의 한글 독음 차이는 무시한다. "
    "같은 사업이라도 단계(1차, 2차)나 연도가 다르면 다른 프로젝트이고, 참여 기간은 프로젝트 기간 안에 있다. "
    "주요성과에 적힌 사업 내용도 단서로 쓴다."
)


def _month(date: str) -> str:
    return "{}.{}".format(date[:4], date[4:6])


def _entry(row: RowPieces, **values) -> dict:
    entry = {"row_id": row.row_id, "line": row.line, "field": Field.PROJECT.value, "raw": row.project_name,
             "id": None, "method": None, "stage": Stage.PENDING.value}
    entry.update(values)
    return entry


def link_project(row: RowPieces, client_id: Optional[str], master: Master, judge=None,
                 neighbors: Optional[List[RowPieces]] = None, threshold: float = AUTO_THRESHOLD) -> dict:
    if row.pre_hire:
        return _entry(row, method=Method.PRE_HIRE.value, stage=Stage.RULE.value)
    if not row.period_start:
        return _entry(row)

    candidates: List[dict] = master.projects_in(row.period_start, row.period_end, client_id)
    ids = [p["id"] for p in candidates]
    if len(candidates) == 1 and client_id:
        return _entry(row, id=ids[0], method=Method.PERIOD.value, stage=Stage.RULE.value)
    if not candidates or judge is None:
        return _entry(row, candidates=ids)

    criteria = {
        "{} {}".format(p["id"], p["name"]): "기간 {}~{}".format(_month(p["start_date"]), _month(p["end_date"]))
        for p in candidates
    }
    criteria[NONE_LABEL] = "후보 중에 맞는 프로젝트가 없음"
    criteria[UNSURE_LABEL] = "후보 중 어느 것인지 정할 단서가 부족함"
    state = {
        "프로젝트명": row.project_name,
        "고객사 칸": row.client,
        "참여 기간": "{}~{}".format(_month(row.period_start), _month(row.period_end)),
        "역할": row.role_pieces,
        "기술": row.tech_pieces,
        "주요성과": row.achievement,
    }
    question = {"project": {"type": "choice", "instructions": _RULE, "criteria": criteria}}
    entry = _entry(row, candidates=ids)
    apply_answer(entry, judge.ask(state, question)["project"], judge.name, threshold)
    if needs_recheck(entry) and neighbors:
        state["같은 사람의 앞뒤 이력"] = [
            {"프로젝트명": n.project_name, "참여 기간": "{}~{}".format(_month(n.period_start), _month(n.period_end))}
            for n in neighbors if n.period_start]
        apply_answer(entry, judge.ask(state, question)["project"], judge.name + "_recheck", threshold)
    return entry
