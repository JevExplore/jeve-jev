"""5단계 보유기술: 사람 단위 held_tech를 만든다.

원천의 정형 보유기술(본인이 목록에서 고른 값)에 프로젝트 줄에서 쓴 기술을 합치고,
숙련도는 그 기술을 쓴 서로 다른 프로젝트 수로 다시 매긴다.
프로젝트가 없는 줄(입사 전, 미확정)은 줄 하나를 프로젝트 하나로 센다.
"""
from typing import Dict, List, Set

from ..constants import PROFICIENCY_LEVELS
from ..master import Master
from . import rules


def proficiency(count: int) -> str:
    return next(level for floor, level in PROFICIENCY_LEVELS if count >= floor)


def build_held_tech(raw: dict, rows_out: List[dict], master: Master) -> List[dict]:
    used: Dict[str, Set] = {}
    for i, row in enumerate(rows_out):
        project = row["project_id"] or (row["row_id"], i)
        for tech_id in row["tech_ids"]:
            used.setdefault(tech_id, set()).add(project)

    declared = {rules.resolve_tech(master, item.get("tech"))[0] for item in raw.get("held_tech") or []}
    declared.discard(None)

    items = [{"tech_id": tech_id, "proficiency": proficiency(len(used.get(tech_id, ()))),
              "project_count": len(used.get(tech_id, ())), "declared": tech_id in declared}
             for tech_id in declared | set(used)]
    return sorted(items, key=lambda x: (-x["project_count"], not x["declared"], x["tech_id"]))
