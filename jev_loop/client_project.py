"""고객사 → 프로젝트 갈래. 고객사는 이력 한 건에 하나(1:1)이고, 프로젝트는 master 프로젝트와 맞춘다.

1. 고객사: 사전 완전일치면 확정, 아니면 Jev Choice (master 고객사 + 목록에 없음, 판단 불가)
   - 확신이 낮으면 User2. 고객사가 확정되기 전에는 프로젝트를 찾지 않는다
   - 목록에 없는 고객사 + 입사 전 이력 → 새 고객사로 등록 대기 (프로젝트 없이 그래프에 연결)
   - 고객사 칸이 비면 고객사를 건너뛰고 모든 고객사의 프로젝트에서 찾는다. 고객사는 프로젝트의 것 (CLIENT_BLANK)
2. 프로젝트 (입사 후): Jev Choice
   - 날짜가 있으면 참여 기간을 품는 프로젝트, 개월 수뿐이면 계약 길이가 그 이상인 프로젝트가 보기다.
     기간을 강제하는 모드에서는 해당 보기가 없으면 이 고객사 판정을 건너뛴다. 기존 모드는 그 고객사의 전체 계약을 본다
   - 목록에 없음이면 SK(주) 프로젝트로 한 번 더. 나오면 고객사를 SK(주)로 바꾸고 프로젝트 확정
   - 그래도 없거나 확신이 낮으면 User2. 개월 수 행은 이때 입사 전 여부도 모른다 (DURATION_ONLY)
3. 도메인과 프로그램은 정규화 대상이 아니다. 프로젝트가 정해지면 프로젝트의 것, 없으면 고객사의 도메인

결과 키는 정답(normalized)과 같은 이름(pre_hire, project_id, program_id, domain_id, client_id,
period_start, period_end, duration_months, period_end_type)에 new_client, issues, steps, calls, via를 더한 것이다.
"""
from difflib import SequenceMatcher

from .data import is_blank, lookup_key, master_path, months_between, read_json, to_date
from .field_pipeline import DEFAULT_THRESHOLD, make_issue, master_criteria, read_choice
from .prompts import (CLIENT_INSTRUCTIONS, CLIENT_NOT_LISTED, CLIENT_UNSURE, NOT_LISTED, PROJECT_INSTRUCTIONS,
                      PROJECT_INSTRUCTIONS_ALL_CLIENTS, PROJECT_INSTRUCTIONS_BY_LENGTH, PROJECT_NOT_LISTED,
                      PROJECT_UNSURE, UNSURE)

ALL_CLIENTS = "all"   # 고객사 칸이 빈 행은 모든 고객사의 프로젝트에서 찾는다

HOLDING_CLIENT_NAME = "SK(주)"   # 계열사 표기로 적혀도 계약이 SK(주)인 프로젝트가 있다
MAXIMUM_PROJECT_OPTIONS = 250    # Choice 보기 한도 255에서 끝내는 보기 자리를 뺀 값


def build_client_project_masters(clients, projects, programs):
    """master 목록 → 갈래에서 쓰는 조회표."""
    client_catalog, client_name = {}, {}
    for client in clients:
        display_name = client.get("display_name") or client["name"]
        description = ["법인명 " + client["name"]] if client["name"] != display_name else []
        if client.get("abbr"):
            description.append("약칭 " + client["abbr"])
        client_catalog["{} {}".format(client["id"], display_name)] = (client["id"], ", ".join(description) or None,
                                                                       display_name)
        client_name[client["id"]] = display_name
    projects_by_client = {ALL_CLIENTS: list(projects)}
    for project in projects:
        projects_by_client.setdefault(project["client_id"], []).append(project)
    holding = [client_id for client_id, name in client_name.items() if name == HOLDING_CLIENT_NAME]
    return {
        "client_catalog": client_catalog,
        "client_name": client_name,
        "client_domain": {client["id"]: client.get("domain_id") for client in clients},
        "projects_by_client": projects_by_client,
        "project_by_id": {project["id"]: project for project in projects},
        "program_of": {project_id: program["id"] for program in programs
                       for project_id in program.get("project_ids", [])},
        "holding_client_id": holding[0] if holding else None,
    }


def load_client_project_masters(master_dir=None):
    return build_client_project_masters(read_json(master_path("client.json", master_dir)),
                                        read_json(master_path("project_master.json", master_dir)),
                                        read_json(master_path("program.json", master_dir)))


def field_issue(field, reason, target, answer=None, catalog=None, picked=None):
    return dict(make_issue(reason, target, answer, catalog or {}, picked), field=field)


def resolve_client(raw_client, row, ask_jev, masters, client_dictionary, threshold=DEFAULT_THRESHOLD):
    """고객사 하나 → {value, is_new_client, issues, calls, step}."""
    catalog = masters["client_catalog"]
    output = {"value": None, "is_new_client": False, "issues": [], "calls": 0,
              "step": {"field": "client", "text": raw_client}}
    if is_blank(raw_client):
        output["step"]["path"] = "blank"
        return output
    dictionary_id = (client_dictionary or {}).get(lookup_key(raw_client))
    if dictionary_id and dictionary_id in masters["client_name"]:
        output["value"] = {"id": dictionary_id, "name": masters["client_name"][dictionary_id], "prob": None,
                           "via": "dict"}
        output["step"]["path"] = "dict"
        return output
    criteria = master_criteria(catalog)
    criteria[NOT_LISTED] = CLIENT_NOT_LISTED
    criteria[UNSURE] = CLIENT_UNSURE
    state = {"고객사": raw_client, "프로젝트명": row.get("project_name"), "도메인": row.get("domain")}
    question = {"type": "choice", "instructions": CLIENT_INSTRUCTIONS, "criteria": criteria}
    answer = ask_jev(state, {"client": question})["client"]
    output["calls"] = 1
    choice, probability = read_choice(answer, criteria)
    output["step"].update(path="jev", choice=choice, prob=probability)
    if choice is None:
        output["issues"].append(field_issue("client", "LIMIT", raw_client, answer, catalog))
    elif choice == NOT_LISTED:
        output["is_new_client"] = probability >= threshold
        output["issues"].append(field_issue("client", "NOT_LISTED", raw_client, answer, catalog))
    elif choice == UNSURE:
        output["issues"].append(field_issue("client", "UNSURE", raw_client, answer, catalog))
    else:
        item_id, _, name = catalog[choice]
        entry = {"id": item_id, "name": name, "prob": round(probability, 3), "via": "jev"}
        if probability >= threshold:
            output["value"] = entry
        else:
            output["issues"].append(field_issue("client", "LOW_PROB", raw_client, answer, catalog, entry))
    return output


def project_covers_period(project, window, duration):
    """마스터 계약이 참여 날짜 전체를 품거나 참여 개월 수 이상인지 판단한다."""
    start, end = project.get("start_date"), project.get("end_date")
    if not to_date(start) or not to_date(end) or start > end:
        return False
    if window:
        return start <= window[0] <= window[1] <= end
    return duration is not None and months_between(start, end) >= duration


def project_options(projects, window, months, text, strict_project_period=False):
    """참여 기간과 맞는 보기를 고르고, 보기 한도를 넘으면 이름이 비슷한 순으로 자른다."""
    scope = "period" if window else "length"
    options = [project for project in projects if project_covers_period(project, window, months)]
    if not options and not strict_project_period:
        options, scope = list(projects), "client"
    if len(options) > MAXIMUM_PROJECT_OPTIONS:
        options = sorted(options, key=lambda project: -SequenceMatcher(None, project["name"], text).ratio())
        options = options[:MAXIMUM_PROJECT_OPTIONS]
        scope += "+trimmed"
    return options, scope


def ask_project(row, options, ask_jev, use_achievement, masters, tier_client, by_length):
    every_client = tier_client == ALL_CLIENTS
    describe = lambda p: ("고객사 {}, ".format(masters["client_name"].get(p["client_id"], p["client_id"]))
                          if every_client else "") + "기간 {}~{}".format(p["start_date"], p["end_date"])
    catalog = {"{} {}".format(p["id"], p["name"]): (p["id"], describe(p), p["name"]) for p in options}
    criteria = master_criteria(catalog)
    criteria[NOT_LISTED] = PROJECT_NOT_LISTED
    criteria[UNSURE] = PROJECT_UNSURE
    state = {"프로젝트명": row.get("project_name"), "고객사": row.get("client"),
             "도메인": row.get("domain"), "기간": row.get("period")}
    if use_achievement:
        state["주요성과"] = row.get("achievement")
    instructions = (PROJECT_INSTRUCTIONS_ALL_CLIENTS if every_client
                    else PROJECT_INSTRUCTIONS_BY_LENGTH if by_length else PROJECT_INSTRUCTIONS)
    question = {"type": "choice", "instructions": instructions, "criteria": criteria}
    answer = ask_jev(state, {"project": question})["project"]
    return catalog, answer, read_choice(answer, criteria)


def resolve_project(row, window, months, client_id, ask_jev, masters, threshold=DEFAULT_THRESHOLD,
                    use_achievement=True, strict_project_period=False):
    """확정 고객사(빈칸이면 모든 고객사)의 프로젝트 → 못 찾으면 SK(주)의 프로젝트. {value, issues, calls, steps}."""
    output = {"value": None, "issues": [], "calls": 0, "steps": []}
    target = row.get("project_name")
    text = (target or "") + " " + (row.get("achievement") or "")
    holding = masters["holding_client_id"]
    tiers = [client_id] + ([holding] if holding and client_id not in (holding, ALL_CLIENTS) else [])
    last_not_listed = None
    period_conflict = False
    for tier_client in tiers:
        projects = masters["projects_by_client"].get(tier_client, [])
        options, scope = project_options(projects, window, months, text, strict_project_period)
        step = {"field": "project", "client_id": tier_client, "scope": scope, "candidates": len(options)}
        output["steps"].append(step)
        if not options:
            period_conflict = period_conflict or bool(projects)
            continue
        catalog, answer, (choice, probability) = ask_project(row, options, ask_jev, use_achievement, masters,
                                                             tier_client, window is None)
        output["calls"] += 1
        step.update(choice=choice, prob=probability)
        if choice is None:
            output["issues"].append(field_issue("project", "LIMIT", target, answer, catalog))
            return output
        if choice == NOT_LISTED:
            last_not_listed = (answer, catalog)
            continue
        if choice == UNSURE:
            output["issues"].append(field_issue("project", "UNSURE", target, answer, catalog))
            return output
        item_id, _, name = catalog[choice]
        entry = {"id": item_id, "name": name, "prob": round(probability, 3), "via": "jev", "client_id": tier_client}
        if probability >= threshold:
            output["value"] = entry
        else:
            output["issues"].append(field_issue("project", "LOW_PROB", target, answer, catalog, entry))
        return output
    if last_not_listed:
        answer, catalog = last_not_listed
        output["issues"].append(field_issue("project", "NOT_LISTED", target, answer, catalog))
    else:
        reason = "PROJECT_PERIOD_CONFLICT" if period_conflict else "NO_CANDIDATE"
        output["issues"].append(field_issue("project", reason, target))
    return output


def normalize_client_project(row, common, ask_jev, masters, client_dictionary=None,
                             threshold=DEFAULT_THRESHOLD, use_achievement=True, strict_project_period=False):
    """common은 project_row.parse_common의 결과(기간 세 꼴, 입사 전 여부)."""
    result = {"row_id": row["row_id"], "pre_hire": common["is_before_joining"], "project_id": None,
              "program_id": None, "domain_id": None, "client_id": None, "new_client": None,
              "period_start": common["period_start"], "period_end": common["period_end"],
              "duration_months": common.get("duration_months"), "period_end_type": common.get("period_end_type"),
              "issues": [], "steps": [], "calls": 0, "via": {}}
    client_blank = is_blank(row.get("client"))
    client_id = ALL_CLIENTS
    if not client_blank:
        client = resolve_client(row.get("client"), row, ask_jev, masters, client_dictionary, threshold)
        result["calls"] += client["calls"]
        result["steps"].append(client["step"])
        if not client["value"]:
            if client["is_new_client"] and common["is_before_joining"] is True:
                result["new_client"] = row.get("client").strip()
                result["issues"].append(field_issue("client", "NEW_CLIENT", row.get("client")))
            else:
                result["issues"] += client["issues"]
            return result
        client_id = client["value"]["id"]
        result["client_id"] = client_id
        result["via"]["client"] = client["value"]["via"]
        result["domain_id"] = masters["client_domain"].get(client_id)
    else:
        result["steps"].append({"field": "client", "text": row.get("client"), "path": "blank"})

    months = common.get("duration_months")
    if common["period_start"] is None and months is None:
        result["issues"].append(field_issue("period", "PERIOD_FORMAT", row.get("period")))
        return result
    if months is None and common["is_before_joining"] is None:
        result["issues"].append(field_issue("period", "HIRE_DATE_UNKNOWN", row.get("period")))
        return result
    if common["is_before_joining"]:
        if client_blank:   # 입사 전 이력은 사내 프로젝트 마스터 밖이라 고객사를 채울 길이 없다
            result["issues"].append(field_issue("client", "CLIENT_BLANK", row.get("project_name")))
        return result

    window = (common["period_start"], common["period_end"]) if months is None else None
    project = resolve_project(row, window, months, client_id, ask_jev, masters, threshold, use_achievement,
                              strict_project_period)
    result["calls"] += project["calls"]
    result["steps"] += project["steps"]
    if not project["value"]:
        # 고객사 빈칸, 개월 수 행은 이유를 바꿔 User2에게 무엇이 모자란지 알린다 (원래 이유는 detail)
        special = "CLIENT_BLANK" if client_blank else "DURATION_ONLY" if months is not None else None
        for issue in project["issues"]:
            if special:
                issue.update(detail=issue["reason"], reason=special)
        result["issues"] += project["issues"]
        return result
    project_id = project["value"]["id"]
    master_project = masters["project_by_id"][project_id]
    result.update(project_id=project_id, program_id=masters["program_of"].get(project_id),
                  domain_id=master_project.get("domain_id") or result["domain_id"])
    result["via"]["project"] = project["value"]["via"]
    if months is not None:
        result["pre_hire"] = False   # 사내 프로젝트 마스터에서 찾았으니 입사 후
    if master_project["client_id"] != result["client_id"]:
        # 고객사 칸이 비었거나, 계열사로 적었지만 SK(주) 프로젝트에서 찾은 경우: 고객사를 프로젝트에 맞춘다
        result["client_id"] = master_project["client_id"]
        result["via"]["client"] = "project"
    return result
