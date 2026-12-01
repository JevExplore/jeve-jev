"""RDS master.* 및 dictionary.* 테이블에서 정규화 리소스(마스터·사전)를 로드한다."""
from jev_loop.client_project import build_client_project_masters
from jev_loop.project_row import CLIENT_PROJECT

from app.db import DICTIONARY_BRANCH, LATEST_RULES_SQL


def _fmt_date(value):
    return value.strftime("%Y%m%d") if value is not None else None


def load_resources_from_rds(db):
    """RDS master.*·dictionary.rule_version을 읽어 jev_loop.project_row.load_resources()와 같은 모양으로 반환."""
    with db.transaction(write=False) as conn:
        clients = [
            {
                "id": row["client_id"],
                "name": row["name"],
                "display_name": row["display_name"],
                "abbr": row["abbr"],
                "domain_id": row["domain_id"],
            }
            for row in conn.execute(
                "SELECT client_id, name, display_name, abbr, domain_id FROM master.client ORDER BY client_id"
            ).fetchall()
        ]
        project_rows = conn.execute(
            """SELECT project_id, name, client_id, domain_id, program_id, contract_start, contract_end
               FROM master.project ORDER BY project_id"""
        ).fetchall()
        projects = []
        program_projects = {}
        for row in project_rows:
            projects.append({
                "id": row["project_id"],
                "name": row["name"],
                "client_id": row["client_id"],
                "domain_id": row["domain_id"],
                "program_id": row["program_id"],
                "start_date": _fmt_date(row["contract_start"]),
                "end_date": _fmt_date(row["contract_end"]),
            })
            if row["program_id"]:
                program_projects.setdefault(row["program_id"], []).append(row["project_id"])
        programs = [
            {"id": pid, "project_ids": pids}
            for pid, pids in program_projects.items()
        ]
        tech_catalog = {}
        for row in conn.execute(
            "SELECT tech_id, name, category FROM master.tech ORDER BY tech_id"
        ).fetchall():
            tech_catalog[f"{row['tech_id']} {row['name']}"] = (row["tech_id"], row["category"], row["name"])

        role_catalog = {}
        for row in conn.execute(
            "SELECT role_id, name, full_name, ko_name FROM master.role ORDER BY role_id"
        ).fetchall():
            desc = ", ".join(v for v in (row["full_name"], row["ko_name"]) if v) or None
            role_catalog[f"{row['role_id']} {row['name']}"] = (row["role_id"], desc, row["name"])

        rules = conn.execute(LATEST_RULES_SQL).fetchall()

    dictionaries = {kind: {} for kind in DICTIONARY_BRANCH}
    excluded = {kind: set() for kind in DICTIONARY_BRANCH}
    for rule in rules:
        kind = rule["kind"]
        if rule["status"] == "active" and rule["item_id"]:
            dictionaries[kind][rule["alias_key"]] = rule["item_id"]
        elif rule["status"] == "blocked" and rule["block_reason"] == "AMBIGUOUS":
            excluded[kind].add(rule["alias_key"])

    return {
        CLIENT_PROJECT: {
            "masters": build_client_project_masters(clients, projects, programs),
            "dictionary": dictionaries["client"],
            "excluded": excluded["client"],
        },
        "tech": {
            "catalog": tech_catalog,
            "dictionary": dictionaries["tech"],
            "excluded": excluded["tech"],
        },
        "role": {
            "catalog": role_catalog,
            "dictionary": dictionaries["role"],
            "excluded": excluded["role"],
        },
    }
