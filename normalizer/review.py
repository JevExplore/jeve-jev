"""사람 확인(User2) 목록.

표기 목록: 고객사·기술·역할에서 확정 못 한 표기를 표기마다 하나로 묶는다. 하나를 고르면 그 표기가 나온
           모든 줄이 풀리므로, 나온 횟수가 많은 것부터 보여준다.
줄 목록:   표기로 풀 수 없는 것. 프로젝트(줄마다 판정)와 한 줄에 역할이 여럿인 경우.
"""
from typing import Dict, List, Tuple

from .constants import Field, Stage
from .master import Master

_OPEN = (Stage.REVIEW.value, Stage.PENDING.value)
_SURFACE_FIELDS = (Field.CLIENT.value, Field.TECH.value, Field.ROLE.value)
_EXAMPLES = 3


def _names(master: Master) -> Dict[str, str]:
    names = {c["id"]: c.get("display_name") or c["name"] for c in master.clients}
    names.update((t["id"], t["name"]) for t in master.techs)
    names.update((r["id"], "{} ({})".format(r["name"], r["ko_name"]) if r.get("ko_name") else r["name"])
                 for r in master.roles)
    names.update((p["id"], p["name"]) for p in master.projects)
    return names


def _model_answer(entry: dict, names: Dict[str, str]) -> dict:
    """판정 모델이 답했으면 그 답(확정 기준 미달)을 제안으로 붙인다."""
    if "choice" not in entry:
        return {}
    answer = {"choice": entry["choice"], "prob": entry["prob"]}
    if entry.get("id"):
        answer["suggested"] = {"id": entry["id"], "name": names.get(entry["id"])}
    if "first" in entry:
        answer["first"] = entry["first"]
    return answer


def build_review(outputs: List[dict], traces: List[List[dict]], master: Master) -> Tuple[List[dict], List[dict]]:
    """(표기 목록, 줄 목록)을 돌려준다."""
    names = _names(master)
    context = {}                                   # row_id -> 줄 요약 (예시와 줄 목록에 씀)
    for person, trace in zip(outputs, traces):
        raw_project = {t["row_id"]: t["raw"] for t in trace if t["field"] == Field.PROJECT.value}
        raw_client = {t["row_id"]: t["raw"] for t in trace if t["field"] == Field.CLIENT.value}
        for row in person["project"]:
            context[row["row_id"]] = {"row_id": row["row_id"], "project_name": raw_project.get(row["row_id"]),
                                      "client": raw_client.get(row["row_id"]),
                                      "period": "{} - {}".format(row["period_start"], row["period_end"])}

    surfaces: Dict[Tuple[str, str], dict] = {}
    for trace in traces:
        for t in trace:
            if t["field"] not in _SURFACE_FIELDS or t["stage"] not in _OPEN:
                continue
            item = surfaces.get((t["field"], t["raw"]))
            if item is None:
                item = {"field": t["field"], "raw": t["raw"], "count": 0, "row_ids": []}
                item.update(_model_answer(t, names))
                surfaces[(t["field"], t["raw"])] = item
            item["count"] += 1
            if t["row_id"] not in item["row_ids"]:
                item["row_ids"].append(t["row_id"])
    surface_list = sorted(surfaces.values(), key=lambda s: (-s["count"], s["field"], s["raw"]))
    for item in surface_list:
        item["examples"] = [context[r] for r in item["row_ids"][:_EXAMPLES]]

    rows: List[dict] = []
    for person, trace in zip(outputs, traces):
        open_roles = {t["row_id"] for t in trace if t["field"] == Field.ROLE.value and t["stage"] in _OPEN}
        role_raw: Dict[str, List[str]] = {}
        for t in trace:
            if t["field"] == Field.ROLE.value:
                role_raw.setdefault(t["row_id"], []).append(t["raw"])
            if t["field"] == Field.PROJECT.value and t["stage"] in _OPEN:
                item = dict(context[t["row_id"]], kind="project",
                            candidates=[{"id": c, "name": names.get(c),
                                         "period": "{} - {}".format(master.project_by_id[c]["start_date"],
                                                                    master.project_by_id[c]["end_date"])}
                                        for c in t.get("candidates") or []])
                item.update(_model_answer(t, names))
                if t.get("conflict"):
                    item["conflict_with"] = t["conflict"]
                rows.append(item)
        for row in person["project"]:
            # 역할 조각은 모두 풀렸는데 서로 달라 하나로 못 정한 줄 (표기 목록으로는 풀리지 않음)
            if row["role_status"] == "pending" and len(row["role_candidates"]) > 1 \
                    and row["row_id"] not in open_roles:
                rows.append(dict(context[row["row_id"]], kind="role_multiple", raw=role_raw.get(row["row_id"], []),
                                 candidates=[{"id": r, "name": names.get(r)} for r in row["role_candidates"]]))
    return surface_list, rows
