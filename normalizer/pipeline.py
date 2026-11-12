"""원문을 정규화 결과로 바꾼다.

전처리 -> 규칙 -> (선택) 표기 판정 -> 프로젝트 연결 -> 출력 조립 -> 보유기술 순서다.
표기 판정은 전체 사람의 표기를 모아 한 번에 하므로 사람 단위가 아니라 전체 단위로 돈다.
조각마다 판정 근거(trace) 항목을 하나 만들고, 출력은 그 항목들에서 조립한다.
"""
from typing import Dict, List, Optional, Tuple

from .constants import Field, Method, Stage, Status
from .master import Master
from .stages import rules
from .stages.held_tech import build_held_tech
from .stages.judge import QuestionBuilder, judge_surfaces
from .stages.preprocess import RowPieces, preprocess_person
from .stages.project import link_project

_DECIDED = (Stage.RULE.value, Stage.MODEL.value)
_PERSON_KEYS = ("person_id", "person_name", "start_year", "ax_start_year")


def _entry(row: RowPieces, field: Field, raw: str, resolution: rules.Resolution) -> dict:
    entity_id, method = resolution
    return {
        "row_id": row.row_id, "line": row.line, "field": field.value, "raw": raw, "id": entity_id,
        "method": method.value if method else None,
        "stage": (Stage.RULE if entity_id else Stage.PENDING).value,
    }


def _apply_rules(row: RowPieces, master: Master) -> List[dict]:
    trace = [
        _entry(row, Field.DOMAIN, row.domain, rules.resolve_domain(master, row.domain)),
        _entry(row, Field.CLIENT, row.client, rules.resolve_client(master, row.client)),
    ]
    trace += [_entry(row, Field.ROLE, p, rules.resolve_role(master, p)) for p in row.role_pieces]
    trace += [_entry(row, Field.TECH, p, rules.resolve_tech(master, p)) for p in row.tech_pieces]
    return trace


def _decided_id(entries: List[dict]) -> Optional[str]:
    return next((t["id"] for t in entries if t["stage"] in _DECIDED and t["id"]), None)


def _assemble(row: RowPieces, trace: List[dict], master: Master) -> dict:
    def entries(field: Field) -> List[dict]:
        return [t for t in trace if t["field"] == field.value]

    project_entry = entries(Field.PROJECT)[0]
    project_id = project_entry["id"] if project_entry["stage"] in _DECIDED else None
    project_done = project_entry["stage"] in _DECIDED
    project = master.project_by_id.get(project_id)

    client_id = _decided_id(entries(Field.CLIENT))
    roles = entries(Field.ROLE)
    role_ids = list(dict.fromkeys(t["id"] for t in roles if t["stage"] in _DECIDED and t["id"]))
    role_done = bool(roles) and len(role_ids) == 1 and all(t["stage"] in _DECIDED for t in roles)
    techs = entries(Field.TECH)

    out = {
        "row_id": row.row_id,
        "pre_hire": row.pre_hire,
        "project_id": project_id,
        "project_status": (Status.AUTO if project_done else Status.PENDING).value,
        "program_id": master.program_of.get(project_id),
        # 프로젝트가 정해지면 도메인은 마스터를 따른다 (병합 행은 원천 도메인 칸이 하나뿐이다)
        "domain_id": project["domain_id"] if project else _decided_id(entries(Field.DOMAIN)),
        "client_id": client_id,
        "client_status": (Status.AUTO if client_id else Status.PENDING).value,
        "role_id": role_ids[0] if role_done else None,
        "role_status": (Status.AUTO if role_done else Status.PENDING).value,
        "role_candidates": [] if role_done else role_ids,
        "tech_ids": list(dict.fromkeys(t["id"] for t in techs if t["stage"] in _DECIDED and t["id"])),
        "tech_pending": [t["raw"] for t in techs if t["stage"] not in _DECIDED],
        "period_start": row.period_start,
        "period_end": row.period_end,
    }
    if row.merged:
        out["merged_row"] = True
    return out


def _link_person(lines, master: Master, judge=None) -> List[dict]:
    """한 사람의 줄들을 프로젝트에 잇는다.

    판정 모델이 고른 프로젝트를 같은 사람의 다른 줄이 이미 가리키면 사람 확인으로 돌린다.
    지금 데이터는 한 사람이 한 프로젝트를 한 행에만 적지만, 실제로는 나눠 적을 수 있어
    후보에서 빼서 확정하지는 않고 의심만 한다.
    """
    rows = [row for row, _ in lines]
    results = []
    for i, (row, trace) in enumerate(lines):
        client = next(t for t in trace if t["field"] == Field.CLIENT.value)
        neighbors = [r for r in rows[max(0, i - 2):i + 3] if r is not row]
        results.append(link_project(row, _decided_id([client]), master, judge, neighbors))

    owner = {e["id"]: e for e in results if e["stage"] == Stage.RULE.value and e["id"]}
    for entry in sorted((e for e in results if e["stage"] == Stage.MODEL.value and e["id"]), key=lambda e: -e["prob"]):
        if entry["id"] in owner:
            entry.update(stage=Stage.REVIEW.value, conflict=owner[entry["id"]]["row_id"])
        else:
            owner[entry["id"]] = entry
    return results


def normalize_all(raws: List[dict], master: Master, judge=None) -> Tuple[List[dict], List[List[dict]], Dict]:
    """사람들의 원문을 받아 (사람별 출력, 사람별 판정 근거, 요약)을 돌려준다."""
    people = []
    for raw in raws:
        lines = preprocess_person(raw, master)
        people.append((raw, [(row, _apply_rules(row, master)) for row in lines]))

    summary: Dict[str, int] = {}
    if judge is not None:
        all_entries = [t for _, lines in people for _, trace in lines for t in trace]
        rows = {(row.row_id, row.line): row for _, lines in people for row, _ in lines}
        summary.update(judge_surfaces(all_entries, QuestionBuilder(master), judge, rows))

    outputs, traces = [], []
    for raw, lines in people:
        rows_out, person_trace = [], []
        for (row, trace), project in zip(lines, _link_person(lines, master, judge)):
            client = next(t for t in trace if t["field"] == Field.CLIENT.value)
            trace.append(project)
            # 고객사를 못 정했는데 프로젝트가 정해졌으면 마스터의 고객사를 쓴다
            if client["stage"] not in _DECIDED and project["stage"] in _DECIDED and project["id"]:
                client.update(id=master.project_by_id[project["id"]]["client_id"],
                              method=Method.MASTER.value, stage=Stage.RULE.value)
            rows_out.append(_assemble(row, trace, master))
            person_trace.extend(trace)
        person = {key: raw.get(key) for key in _PERSON_KEYS}
        person["project"] = rows_out
        person["held_tech"] = build_held_tech(raw, rows_out, master)
        outputs.append(person)
        traces.append(person_trace)
    return outputs, traces, summary
