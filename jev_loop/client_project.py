"""고객사 → 프로젝트 갈래. 이력 한 건의 도메인, 고객사, 프로젝트, 프로그램을 정한다.

1. 도메인: master 이름과 완전일치
2. 고객사: 사전 완전일치면 확정, 아니면 Jev Choice (고객사 60개 + 목록에 없음, 판단 불가)
3. 프로젝트 (입사 전 이력이거나 기간을 못 읽으면 건너뜀)
   - 후보: 확정 고객사 + 참여 기간을 품는 프로젝트. 고객사가 없거나 후보가 없으면 기간만으로 넓힌다
   - 후보가 하나여도 Jev에 묻는다. state에는 프로젝트명, 고객사, 도메인, 기간, 주요성과를 넣는다
4. 맞추기
   - 고객사를 못 정했는데 넓혀 찾은 프로젝트가 확정되면 그 프로젝트의 고객사로 채운다 (via project)
   - 넓혀 찾은 프로젝트의 고객사가 확정 고객사와 다르면 CLIENT_MISMATCH 검토
5. 프로그램: 확정 프로젝트가 속한 사업 묶음

결과 키는 정답(normalized)과 같은 이름(pre_hire, project_id, program_id, domain_id, client_id,
period_start, period_end)에 issues, steps, calls, via를 더한 것이다.
"""
from difflib import SequenceMatcher
from pathlib import Path

from .data import is_blank, lookup_key, read_json
from .field_pipeline import DEFAULT_THRESHOLD, make_issue, master_criteria, read_choice
from .prompts import (CLIENT_INSTRUCTIONS, CLIENT_NOT_LISTED, CLIENT_UNSURE, NOT_LISTED, PROJECT_INSTRUCTIONS,
                      PROJECT_NOT_LISTED, PROJECT_UNSURE, UNSURE)
from .settings import data_dir

MAXIMUM_PROJECT_OPTIONS = 250   # Choice 보기 한도 255에서 끝내는 보기 자리를 뺀 값


def load_client_project_masters(master_dir=None):
    master_dir = Path(master_dir or data_dir() / "master")
    clients = read_json(master_dir / "client.json")
    projects = read_json(master_dir / "project_master.json")
    programs = read_json(master_dir / "program.json")
    domains = read_json(master_dir / "domain.json")
    domain_name = {domain["id"]: domain["name"] for domain in domains}
    client_catalog = {}
    for client in clients:
        display_name = client.get("display_name") or client["name"]
        description = []
        if client.get("name") and client["name"] != client.get("display_name"):
            description.append("법인명 " + client["name"])
        if client.get("abbr"):
            description.append("약칭 " + client["abbr"])
        description.append("도메인 " + domain_name.get(client.get("domain_id"), "-"))
        client_catalog["{} {}".format(client["id"], display_name)] = (client["id"], ", ".join(description), display_name)
    return {
        "client_catalog": client_catalog,
        "client_name": {client["id"]: client.get("display_name") or client["name"] for client in clients},
        "projects": projects,
        "project_by_id": {project["id"]: project for project in projects},
        "program_of": {project_id: program["id"] for program in programs
                       for project_id in program.get("project_ids", [])},
        "domain_id": {domain["name"]: domain["id"] for domain in domains},
    }


def project_candidates(projects, start, end, client_id=None):
    """참여 기간을 품는 프로젝트. 고객사를 알면 그 고객사로 좁힌다."""
    return [project for project in projects
            if project["start_date"] <= start and project["end_date"] >= end
            and (client_id is None or project["client_id"] == client_id)]


def trim_project_candidates(projects, text, limit=MAXIMUM_PROJECT_OPTIONS):
    """보기 한도를 넘으면 프로젝트명과 성과 글자 겹침이 큰 순으로 자른다. 정답이 빠질 수 있어 단계에 기록한다."""
    if len(projects) <= limit:
        return projects, False
    ranked = sorted(projects, key=lambda project: -SequenceMatcher(None, project["name"], text).ratio())
    return ranked[:limit], True


def field_issue(field, reason, target, answer=None, catalog=None, picked=None):
    return dict(make_issue(reason, target, answer, catalog or {}, picked), field=field)


def resolve_client(raw_client, row, ask_jev, masters, client_dictionary, threshold=DEFAULT_THRESHOLD):
    """고객사 하나 → {value, issues, calls, step}. value는 확정값이거나 None."""
    catalog = masters["client_catalog"]
    output = {"value": None, "issues": [], "calls": 0, "step": {"field": "client", "text": raw_client}}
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
    elif choice in (NOT_LISTED, UNSURE):
        reason = "NOT_LISTED" if choice == NOT_LISTED else "UNSURE"
        output["issues"].append(field_issue("client", reason, raw_client, answer, catalog))
    else:
        item_id, _, name = catalog[choice]
        entry = {"id": item_id, "name": name, "prob": round(probability, 3), "via": "jev"}
        if probability >= threshold:
            output["value"] = entry
        else:
            output["issues"].append(field_issue("client", "LOW_PROB", raw_client, answer, catalog, entry))
    return output


def resolve_project(row, period, client, ask_jev, masters, threshold=DEFAULT_THRESHOLD, use_achievement=True):
    """프로젝트 하나. client는 resolve_client의 확정값(없으면 None)."""
    output = {"value": None, "issues": [], "calls": 0, "step": {"field": "project"}}
    start, end = period
    client_id = client["id"] if client else None
    options = project_candidates(masters["projects"], start, end, client_id) if client_id else []
    scope = "client+period"
    if not options:
        options = project_candidates(masters["projects"], start, end)
        scope = "period"
    text = (row.get("project_name") or "") + " " + (row.get("achievement") or "")
    options, is_trimmed = trim_project_candidates(options, text)
    output["step"].update(scope=scope, candidates=len(options), trimmed=is_trimmed)
    target = row.get("project_name")
    if not options:
        output["issues"].append(field_issue("project", "NO_CANDIDATE", target))
        return output
    client_name = masters["client_name"]
    catalog = {"{} {}".format(project["id"], project["name"]): (
        project["id"],
        "고객사 {}, 기간 {}~{}".format(client_name.get(project["client_id"], project["client_id"]),
                                   project["start_date"], project["end_date"]),
        project["name"]) for project in options}
    criteria = master_criteria(catalog)
    criteria[NOT_LISTED] = PROJECT_NOT_LISTED
    criteria[UNSURE] = PROJECT_UNSURE
    state = {"프로젝트명": row.get("project_name"), "고객사": row.get("client"),
             "도메인": row.get("domain"), "기간": row.get("period")}
    if use_achievement:
        state["주요성과"] = row.get("achievement")
    question = {"type": "choice", "instructions": PROJECT_INSTRUCTIONS, "criteria": criteria}
    answer = ask_jev(state, {"project": question})["project"]
    output["calls"] = 1
    choice, probability = read_choice(answer, criteria)
    output["step"].update(choice=choice, prob=probability)
    if choice is None:
        output["issues"].append(field_issue("project", "LIMIT", target, answer, catalog))
        return output
    if choice in (NOT_LISTED, UNSURE):
        reason = "NOT_LISTED" if choice == NOT_LISTED else "UNSURE"
        output["issues"].append(field_issue("project", reason, target, answer, catalog))
        return output
    item_id, _, name = catalog[choice]
    entry = {"id": item_id, "name": name, "prob": round(probability, 3), "via": "jev", "scope": scope}
    project = masters["project_by_id"][item_id]
    if client_id and project["client_id"] != client_id:
        output["issues"].append(field_issue("project", "CLIENT_MISMATCH", target, answer, catalog, entry))
    elif probability >= threshold:
        output["value"] = entry
    else:
        output["issues"].append(field_issue("project", "LOW_PROB", target, answer, catalog, entry))
    return output


def normalize_client_project(row, common, ask_jev, masters, client_dictionary=None,
                             threshold=DEFAULT_THRESHOLD, use_achievement=True):
    """common은 project_row.parse_common의 결과(기간, 입사 전 여부)."""
    result = {"row_id": row["row_id"], "pre_hire": common["is_before_joining"], "project_id": None,
              "program_id": None, "domain_id": None, "client_id": None,
              "period_start": common["period_start"], "period_end": common["period_end"],
              "issues": [], "steps": [], "calls": 0, "via": {}}
    has_period = common["period_start"] is not None
    if not has_period:
        result["issues"].append(field_issue("period", "PERIOD_FORMAT", row.get("period")))

    domain = row.get("domain")
    if not is_blank(domain):
        result["domain_id"] = masters["domain_id"].get(domain)
        if result["domain_id"] is None:
            result["issues"].append(field_issue("domain", "DOMAIN_UNKNOWN", domain))

    client = resolve_client(row.get("client"), row, ask_jev, masters, client_dictionary, threshold)
    result["calls"] += client["calls"]
    result["steps"].append(client["step"])
    if client["value"]:
        result["client_id"] = client["value"]["id"]
        result["via"]["client"] = client["value"]["via"]

    if not has_period or result["pre_hire"]:
        result["issues"] += client["issues"]
        return result

    period = (common["period_start"], common["period_end"])
    project = resolve_project(row, period, client["value"], ask_jev, masters, threshold, use_achievement)
    result["calls"] += project["calls"]
    result["steps"].append(project["step"])
    result["issues"] += project["issues"]
    if project["value"]:
        project_id = project["value"]["id"]
        result["project_id"] = project_id
        result["program_id"] = masters["program_of"].get(project_id)
        result["via"]["project"] = project["value"]["via"]
        if result["client_id"] is None:
            # 고객사를 못 정했는데 기간으로 넓게 찾은 프로젝트가 확정되면, 그 프로젝트의 고객사를 쓴다
            result["client_id"] = masters["project_by_id"][project_id]["client_id"]
            result["via"]["client"] = "project"
            client["issues"] = []
    result["issues"] = client["issues"] + result["issues"]
    return result
