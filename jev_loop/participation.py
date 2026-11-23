"""승인된 원천 행을 사람 단위 참여로 묶는다 (코드, Jev 없음).

- 승인된 행: 세 갈래 모두 검토 항목이 없는 행. User2 대기 행은 묶지 않고 pending으로 따로 둔다
- 같은 사람, 같은 project_id, 앞 종료일과 다음 시작일 간격이 GAP_DAYS 이하(겹쳐도 됨)면 한 참여
- 입사 전 행(project_id 없음)과 개월 수만 적힌 행(날짜 없음)은 묶지 않고 각각 한 참여
- participation_id는 묶음에서 가장 이른 row_id, 원천 행은 segments로 남긴다. 역할과 기술은 구간 합집합
- 승인이나 정정이 생기면 그 사람의 승인 행 전체로 다시 계산한다. 처리 순서와 관계없이 결과가 같다
"""
import datetime

GAP_DAYS = 4


def is_approved(result):
    return not any(branch.get("issues") for branch in result["branches"].values())


def segment(result):
    """행 판정 결과 하나 → 구간. 참여에 필요한 값만."""
    project, tech, role = (result["branches"][name] for name in ("client_project", "tech", "role"))
    return {"row_id": result["row_id"], "pre_hire": project["pre_hire"], "project_id": project["project_id"],
            "program_id": project["program_id"], "domain_id": project["domain_id"], "client_id": project["client_id"],
            "period_start": project["period_start"], "period_end": project["period_end"],
            "duration_months": project.get("duration_months"), "period_end_type": project.get("period_end_type"),
            "role_ids": [item["id"] for item in role["confirmed"]], "tech_ids": [item["id"] for item in tech["confirmed"]]}


def gap_days(previous_end, next_start):
    to_date = lambda text: datetime.date(int(text[:4]), int(text[4:6]), int(text[6:]))
    return (to_date(next_start) - to_date(previous_end)).days


def union(lists):
    return list(dict.fromkeys(item for values in lists for item in values))


def build_participations(row_results):
    """한 사람의 행 판정 결과들 → (참여 목록, 대기 row_id 목록)."""
    pending = sorted(result["row_id"] for result in row_results if not is_approved(result))
    segments = sorted((segment(result) for result in row_results if is_approved(result)), key=lambda s: s["row_id"])
    groups, open_group = [], {}
    for item in sorted(segments, key=lambda s: (s["period_start"] or "", s["row_id"])):
        mergeable = item["project_id"] and item["period_start"]
        last = open_group.get(item["project_id"]) if mergeable else None
        if last and gap_days(last[-1]["period_end"], item["period_start"]) <= GAP_DAYS:
            last.append(item)
            continue
        groups.append([item])
        if mergeable:
            open_group[item["project_id"]] = groups[-1]
    participations = []
    for group in groups:
        first, dated = group[0], [s for s in group if s["period_start"]]
        participations.append({
            "participation_id": min(s["row_id"] for s in group), "source_row_ids": [s["row_id"] for s in group],
            **{key: first[key] for key in ("pre_hire", "project_id", "program_id", "domain_id", "client_id")},
            "role_ids": union(s["role_ids"] for s in group), "tech_ids": union(s["tech_ids"] for s in group),
            "period_start": min(s["period_start"] for s in dated) if dated else None,
            "period_end": max(s["period_end"] for s in dated) if dated else None,
            "period_end_type": "planned" if any(s["period_end_type"] == "planned" for s in group) else "recorded",
            **({"duration_months": first["duration_months"]} if first["duration_months"] is not None else {}),
            "segments": [{key: s[key] for key in ("row_id", "period_start", "period_end", "role_ids", "tech_ids")}
                         for s in group]})
    return sorted(participations, key=lambda p: p["participation_id"]), pending
