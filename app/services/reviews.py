"""Apply User2 decisions to the current source revision and keep an audit record."""
import datetime

from app.db import AliasConflict, decode, encode, register_alias
from app.services.publication import rebuild_participations
from app.services.rds_sync import sync_work_career
from jev_loop.client_project import project_covers_period
from jev_loop.data import lookup_key


class ReviewNotFound(LookupError):
    pass


class ReviewConflict(ValueError):
    pass


class ReviewAliasConflict(ReviewConflict):
    pass


class InvalidDecision(ValueError):
    pass


REVIEW_QUERY = """
SELECT tasks.task_id, tasks.row_id, tasks.revision, tasks.branch, tasks.status,
       tasks.decision_revision, source.person_id, source.active, results.result,
       log.action AS last_action, log.actor AS last_actor, log.detail AS last_detail
FROM jev_api.review_tasks AS tasks
JOIN jev_api.source_rows AS source USING (row_id, revision)
JOIN jev_api.row_results AS results USING (row_id, revision)
LEFT JOIN jev_api.decision_log AS log ON log.decision_id = (
    SELECT MAX(entry.decision_id) FROM jev_api.decision_log AS entry WHERE entry.task_id = tasks.task_id
)
"""


def _iso(value):
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def review_response(record):
    detail = decode(record["last_detail"]) if record["last_detail"] else None
    return {
        "task_id": record["task_id"],
        "person_id": record["person_id"],
        "row_id": record["row_id"],
        "source_revision": record["revision"],
        "decision_revision": record["decision_revision"],
        "branch": record["branch"],
        "status": record["status"],
        "card": decode(record["result"])["branches"][record["branch"]],
        "last_decision": {
            "action": record["last_action"], "actor": record["last_actor"], "note": detail["note"],
            "registered": detail.get("registered", []),
        } if detail else None,
    }


class InvalidCursor(ValueError):
    pass


def parse_cursor(cursor):
    """'<스냅샷 최대 task_id>.<앞 페이지 마지막 task_id>' → (snapshot, after)."""
    try:
        snapshot, after = (int(part) for part in cursor.split("."))
    except (AttributeError, ValueError):
        raise InvalidCursor("cursor 형식이 다릅니다. 앞 응답의 X-Next-Cursor를 그대로 보내세요.") from None
    if snapshot < 0 or after < 0 or after > snapshot:
        raise InvalidCursor("cursor 값이 맞지 않습니다.")
    return snapshot, after


def list_reviews(db, person_id, status, limit, offset, cursor=None, *, branches=None, confidences=None):
    """카드 목록, 다음 커서, 조건 기준 현재 전체 건수를 반환한다 (#37, #49).

    branches(갈래)는 SQL에서, confidences(확신도 구간 high/medium/low)는 카드 결과로 나눠야 해서 받아 온 뒤 거름
    """
    if confidences:
        return _list_reviews_by_confidence(db, person_id, status, limit, offset, cursor, branches, set(confidences))
    branch_filter = list(branches) if branches else None
    with db.transaction(write=False) as connection:
        total_count = connection.execute(
            """SELECT COUNT(*) AS cnt
               FROM jev_api.review_tasks AS tasks
               JOIN jev_api.source_rows AS source USING (row_id, revision)
               JOIN jev_api.row_results AS results USING (row_id, revision)
               WHERE tasks.status = %s AND (CAST(%s AS text) IS NULL OR source.person_id = %s)
                 AND (CAST(%s AS text[]) IS NULL OR tasks.branch = ANY(%s))""",
            (status, person_id, person_id, branch_filter, branch_filter),
        ).fetchone()["cnt"]
        if offset:
            records = connection.execute(
                REVIEW_QUERY + """
                WHERE tasks.status = %s AND (CAST(%s AS text) IS NULL OR source.person_id = %s)
                 AND (CAST(%s AS text[]) IS NULL OR tasks.branch = ANY(%s))
                ORDER BY tasks.task_id LIMIT %s OFFSET %s
                """,
                (status, person_id, person_id, branch_filter, branch_filter, limit, offset),
            ).fetchall()
            return [review_response(record) for record in records], None, total_count
        if cursor is None:
            snapshot = connection.execute(
                "SELECT COALESCE(MAX(task_id), 0) AS max_id FROM jev_api.review_tasks"
            ).fetchone()["max_id"]
            after = 0
        else:
            snapshot, after = parse_cursor(cursor)
        records = connection.execute(
            REVIEW_QUERY + """
            WHERE tasks.status = %s AND (CAST(%s AS text) IS NULL OR source.person_id = %s)
                 AND (CAST(%s AS text[]) IS NULL OR tasks.branch = ANY(%s))
              AND tasks.task_id > %s AND tasks.task_id <= %s
            ORDER BY tasks.task_id LIMIT %s
            """,
            (status, person_id, person_id, branch_filter, branch_filter, after, snapshot, limit + 1),
        ).fetchall()
    page = [review_response(record) for record in records[:limit]]
    next_cursor = f"{snapshot}.{page[-1]['task_id']}" if len(records) > limit else None
    return page, next_cursor, total_count


def _list_reviews_by_confidence(db, person_id, status, limit, offset, cursor, branches, confidences):
    branch_filter = list(branches) if branches else None
    with db.transaction(write=False) as connection:
        if cursor is None:
            snapshot = connection.execute(
                "SELECT COALESCE(MAX(task_id), 0) AS max_id FROM jev_api.review_tasks"
            ).fetchone()["max_id"]
            after = 0
        else:
            snapshot, after = parse_cursor(cursor)
        records = connection.execute(
            REVIEW_QUERY + """
            WHERE tasks.status = %s AND (CAST(%s AS text) IS NULL OR source.person_id = %s)
              AND (CAST(%s AS text[]) IS NULL OR tasks.branch = ANY(%s))
            ORDER BY tasks.task_id
            """,
            (status, person_id, person_id, branch_filter, branch_filter),
        ).fetchall()
    matched = [record for record in records
               if confidence_band(decode(record["result"])["branches"][record["branch"]]) in confidences]
    total_count = len(matched)
    if offset:
        return [review_response(record) for record in matched[offset:offset + limit]], None, total_count
    window = [record for record in matched if after < record["task_id"] <= snapshot][:limit + 1]
    page = [review_response(record) for record in window[:limit]]
    next_cursor = f"{snapshot}.{page[-1]['task_id']}" if len(window) > limit else None
    return page, next_cursor, total_count


def open_review(db, row_id, source_revision, branch):
    """Open a card for an existing result without changing its published values."""
    with db.transaction() as connection:
        # FOR SHARE: 원천 교체(_replace_row)가 active를 끄는 UPDATE와 순서가 갈리게 한다. 확인 직후 교체가 끝나면
        # 옛 버전에 열린 카드가 새로 생겨 목록에는 남고 요약(active만 셈)에서는 빠진다
        source = connection.execute(
            "SELECT revision, active FROM jev_api.source_rows WHERE row_id = %s ORDER BY revision DESC LIMIT 1 FOR SHARE",
            (row_id,),
        ).fetchone()
        if source is None:
            raise ReviewNotFound("원천 이력을 찾을 수 없습니다.")
        if not source["active"] or source["revision"] != source_revision:
            raise ReviewConflict("원천 이력이 수정됐습니다. 최신 버전을 열어주세요.")
        result = connection.execute(
            "SELECT result FROM jev_api.row_results WHERE row_id = %s AND revision = %s",
            (row_id, source_revision),
        ).fetchone()
        if result is None or branch not in decode(result["result"])["branches"]:
            raise ReviewConflict("해당 갈래의 정규화가 완료된 뒤 검토할 수 있습니다.")

        connection.execute(
            """INSERT INTO jev_api.review_tasks (row_id, revision, branch, status, created_at)
               VALUES (%s, %s, %s, 'open', now())
               ON CONFLICT (row_id, revision, branch) DO NOTHING""",
            (row_id, source_revision, branch),
        )
        record = connection.execute(
            REVIEW_QUERY + "WHERE tasks.row_id = %s AND tasks.revision = %s AND tasks.branch = %s",
            (row_id, source_revision, branch),
        ).fetchone()
    return review_response(record)


def confirm_field(card, decision, catalog):
    if decision["item_ids"] is None or any(
        decision[key] is not None for key in ("project_id", "client_id", "pre_hire")
    ):
        raise InvalidDecision("기술과 역할 검토에는 확정할 item_ids 목록을 입력하세요. 해당 없음은 []입니다.")
    names = {item_id: name for item_id, _, name in catalog.values()}
    item_ids = list(dict.fromkeys(decision["item_ids"]))
    unknown = [item_id for item_id in item_ids if item_id not in names]
    if unknown:
        raise InvalidDecision("마스터에 없는 코드입니다. " + ", ".join(unknown))
    previous = {entry["id"]: entry for entry in card["confirmed"]}
    return dict(card, confirmed=[
        previous.get(item_id, {"id": item_id, "name": names[item_id], "prob": None, "via": "user2"})
        for item_id in item_ids
    ])


def confirm_project(card, common, decision, masters):
    if decision["item_ids"] is not None:
        raise InvalidDecision("고객사와 프로젝트 검토에는 project_id 또는 client_id를 입력하세요.")
    start, end = common["period_start"], common["period_end"]
    duration = common.get("duration_months")
    if not start and not duration:
        raise InvalidDecision("확정할 수 있는 기간이 없습니다. 작성자에게 기간 수정을 요청하세요.")

    pre_hire = common["is_before_joining"]
    chosen_pre_hire = decision["pre_hire"]
    if pre_hire is not None and chosen_pre_hire is not None and chosen_pre_hire != pre_hire:
        raise InvalidDecision("입사 전후 판단이 원천 기간과 입사일에 맞지 않습니다.")
    if pre_hire is None:
        pre_hire = chosen_pre_hire

    project_id, client_id = decision["project_id"], decision["client_id"]
    if project_id:
        if pre_hire is True:
            raise InvalidDecision("입사 전 이력에는 회사 프로젝트를 연결할 수 없습니다.")
        project = masters["project_by_id"].get(project_id)
        if project is None:
            raise InvalidDecision("마스터에 없는 프로젝트입니다.")
        if client_id is not None and client_id != project["client_id"]:
            raise InvalidDecision("프로젝트에 등록된 마스터 고객사와 일치해야 합니다.")
        window = (start, end) if start else None
        if not project_covers_period(project, window, duration):
            raise InvalidDecision("참여 기간이 마스터 계약 기간에 맞지 않습니다. 작성자에게 기간 수정을 요청하세요.")
        client_id = project["client_id"]
        return dict(card, project_id=project_id, pre_hire=False, client_id=client_id, new_client=None,
                    domain_id=project.get("domain_id") or masters["client_domain"].get(client_id),
                    program_id=masters["program_of"].get(project_id),
                    via={"project": "user2", "client": "project"})

    if pre_hire is not True:
        raise InvalidDecision("입사 후 이력은 마스터 project_id를 확정해야 합니다.")
    if client_id not in masters["client_name"]:
        raise InvalidDecision("입사 전 이력은 마스터 고객사 client_id를 확정해야 합니다.")
    return dict(card, project_id=None, pre_hire=True, client_id=client_id, new_client=None, program_id=None,
                domain_id=masters["client_domain"].get(client_id), via={"client": "user2"})


def alias_pairs(branch, previous_card, card, decision):
    """"승인 + 사전 추가"로 넣을 (사전 종류, 표기, 코드) 목록. 프로젝트명은 넣지 않는다."""
    targets = [issue["target"] for issue in previous_card["issues"]
               if issue.get("target") and issue["reason"] != "END_LOW"]
    if branch == "client_project":
        clients = [issue["target"] for issue in previous_card["issues"]
                   if issue.get("field") == "client" and issue.get("target")]
        if not clients:
            raise InvalidDecision("프로젝트명은 사전에 넣지 않습니다. 고객사 표기가 걸린 카드에서만 사전 추가를 할 수 있습니다.")
        return [("client", clients[0], card["client_id"])]
    chosen = decision["item_ids"] or []
    if decision["aliases"]:
        pairs = [(item["text"], item["item_id"]) for item in decision["aliases"]]
    else:
        before = {entry["id"] for entry in previous_card["confirmed"]}
        new_ids = [item_id for item_id in chosen if item_id not in before]
        if len(targets) != 1 or len(new_ids) != 1:
            raise InvalidDecision("어느 표기를 어느 코드로 사전에 넣을지 aliases로 알려 주세요.")
        pairs = [(targets[0], new_ids[0])]
    allowed = set(targets) | {previous_card.get("raw")}
    for text, item_id in pairs:
        if text not in allowed:
            raise InvalidDecision(f"'{text}'는 이 카드에서 걸린 표기가 아닙니다.")
        if item_id not in chosen:
            raise InvalidDecision(f"{item_id}는 이번에 확정한 코드가 아닙니다.")
    return [(branch, text, item_id) for text, item_id in pairs]


def decide(db, task_id, decision, get_resources):
    # 마스터는 잠금을 잡기 전에 읽는다. 잠금을 쥔 채 커넥션을 하나 더 빌리면, 같은 사람 답변이 겹칠 때 풀이 바닥나 서로 기다린다
    resources = get_resources() if decision["action"] != "changes_requested" else None
    with db.transaction() as connection:
        record = connection.execute(REVIEW_QUERY + "WHERE tasks.task_id = %s", (task_id,)).fetchone()
        if record is None:
            raise ReviewNotFound("검토 카드를 찾을 수 없습니다.")
        # 같은 행의 다른 카드 답변, 마스터 추가 재판정(#80)과 결과를 덮어쓰지 않게 사람 단위로 잠그고 다시 읽는다
        connection.execute("SELECT 1 FROM jev_api.profiles WHERE person_id = %s FOR UPDATE", (record["person_id"],))
        record = connection.execute(REVIEW_QUERY + "WHERE tasks.task_id = %s", (task_id,)).fetchone()
        if not record["active"] or record["status"] == "superseded":
            raise ReviewConflict("원천 이력이 수정됐습니다. 최신 검토 카드를 열어주세요.")
        if record["decision_revision"] != decision["decision_revision"]:
            raise ReviewConflict("이미 결정이 변경됐습니다. 최신 검토 카드를 열어주세요.")
        if record["status"] == "changes_requested":
            raise ReviewConflict("작성자가 원천을 수정하고 저장하기를 기다리는 중입니다.")

        result = decode(record["result"])
        branch = record["branch"]
        previous_card = result["branches"][branch]
        action = decision["action"]
        if action == "changes_requested":
            if record["status"] != "open":
                raise ReviewConflict("수정 요청은 열린 검토 카드에서 할 수 있습니다.")
            if not decision["note"] or decision.get("register_alias") or any(
                decision[key] is not None for key in ("item_ids", "project_id", "client_id", "pre_hire")
            ):
                raise InvalidDecision("수정 요청에는 작성자에게 전달할 note를 입력하세요.")
            new_status = "changes_requested"
        else:
            correction_pending = connection.execute(
                """SELECT 1 FROM jev_api.review_tasks WHERE row_id = %s AND revision = %s
                   AND status = 'changes_requested' LIMIT 1""",
                (record["row_id"], record["revision"]),
            ).fetchone()
            if correction_pending:
                raise ReviewConflict("이 이력에 원천 수정 요청이 있습니다. 작성자의 저장 이후 검토하세요.")
            if branch == "client_project":
                card = confirm_project(previous_card, result["common"], decision, resources[branch]["masters"])
            else:
                card = confirm_field(previous_card, decision, resources[branch]["catalog"])
            card.update(issues=[], is_review_needed=False)
            registered = []
            if decision.get("register_alias"):
                for kind, text, item_id in alias_pairs(branch, previous_card, card, decision):
                    try:
                        outcome = register_alias(connection, resources, kind, text, item_id, "user2",
                                                 row_id=record["row_id"], task_id=task_id, actor=decision["actor"])
                    except AliasConflict as error:
                        raise ReviewAliasConflict(str(error)) from error
                    if outcome == "added":
                        rule_row = connection.execute(
                            """SELECT rule_id FROM dictionary.rule_version
                                WHERE entity_type = %s AND alias_key = %s AND status = 'active'
                                ORDER BY created_at DESC, revision DESC
                                LIMIT 1""",
                            (kind, lookup_key(text)),
                        ).fetchone()
                        if rule_row is not None:
                            connection.execute(
                                """INSERT INTO ops.refresh_job (trigger_type, rule_id, status)
                                   VALUES ('RULE_CHANGE', %s, 'pending')""",
                                (rule_row["rule_id"],),
                            )
                    registered.append({"kind": kind, "text": text, "item_id": item_id, "outcome": outcome})
            decision = dict(decision, registered=registered)
            result["branches"][branch] = card
            connection.execute(
                "UPDATE jev_api.row_results SET result = %s WHERE row_id = %s AND revision = %s",
                (encode(result), record["row_id"], record["revision"]),
            )
            new_status = "resolved"

        connection.execute(
            "UPDATE jev_api.review_tasks SET status = %s, decision_revision = decision_revision + 1 WHERE task_id = %s",
            (new_status, task_id),
        )
        detail = {**decision, "source_revision": record["revision"], "previous_card": previous_card}
        connection.execute(
            "INSERT INTO jev_api.decision_log (task_id, action, actor, detail) VALUES (%s, %s, %s, %s)",
            (task_id, action, decision["actor"], encode(detail)),
        )
        if new_status == "changes_requested":
            sync_work_career(
                connection, row_id=record["row_id"], revision=record["revision"],
                result=result, review_status="held",
            )
        else:
            still_pending = any(value.get("issues") for value in result["branches"].values())
            sync_work_career(
                connection, row_id=record["row_id"], revision=record["revision"],
                result=result, review_status="pending" if still_pending else "approved",
            )
            rebuild_participations(connection, record["person_id"])
        updated = connection.execute(REVIEW_QUERY + "WHERE tasks.task_id = %s", (task_id,)).fetchone()
    return review_response(updated)


# ---------------------------------------------------------------- 관리자 홈 요약, 처리 내역 (#38)
BRANCHES = ("client_project", "tech", "role")


def confidence_band(card):
    """카드의 걸린 항목 중 Jev가 고른 보기 확률이 가장 높은 값으로 나눈다. high 0.7 이상, medium 0.5~0.7, low 그 밖."""
    best = max(((issue.get("picked") or {}).get("prob") or 0 for issue in card["issues"]), default=0)
    return "high" if best >= 0.7 else "medium" if best >= 0.5 else "low"


def dashboard_summary(db, top=10):
    # 행 조회와 카드 조회 사이에 워커가 판정·카드를 저장해도 한 응답 안의 숫자(rows, cells, pending_by_branch)가 어긋나지 않게 같은 스냅샷으로 읽는다
    with db.transaction(write=False, snapshot=True) as connection:
        latest = connection.execute(
            """SELECT source.row_id, source.revision, (results.result IS NOT NULL) AS judged
               FROM jev_api.source_rows AS source
               LEFT JOIN jev_api.row_results AS results USING (row_id, revision)
               WHERE source.active = TRUE"""
        ).fetchall()
        tasks = connection.execute(
            """SELECT tasks.row_id, tasks.revision, tasks.branch, tasks.status, tasks.created_at, results.result
               FROM jev_api.review_tasks AS tasks
               JOIN jev_api.source_rows AS source USING (row_id, revision)
               JOIN jev_api.row_results AS results USING (row_id, revision)
               WHERE source.active = TRUE"""
        ).fetchall()
        oldest_rows = connection.execute(
            """SELECT tasks.branch,
                      FLOOR(EXTRACT(EPOCH FROM (now() - MIN(tasks.created_at))) / 86400)::integer AS days
               FROM jev_api.review_tasks AS tasks
               JOIN jev_api.source_rows AS source USING (row_id, revision)
               WHERE source.active = TRUE AND tasks.status IN ('open', 'changes_requested')
               GROUP BY tasks.branch"""
        ).fetchall()
        oldest_by_branch = dict.fromkeys(BRANCHES, None)
        for row in oldest_rows:
            if row["branch"] in oldest_by_branch:
                oldest_by_branch[row["branch"]] = row["days"]
        waiting_days = [days for days in oldest_by_branch.values() if days is not None]
        oldest = max(waiting_days) if waiting_days else None
        daily = connection.execute(
            """SELECT to_char(created_at AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD') AS day,
                      COUNT(*)::integer AS approved
               FROM jev_api.decision_log
               WHERE action = 'approve'
                 AND (created_at AT TIME ZONE 'Asia/Seoul')::date >= ((now() AT TIME ZONE 'Asia/Seoul')::date - 6)
               GROUP BY day"""
        ).fetchall()
    by_row = {}
    for task in tasks:
        by_row.setdefault((task["row_id"], task["revision"]), []).append(task["status"])
    rows = {"total": len(latest), "in_progress": 0, "auto": 0, "reviewed": 0, "pending": 0}
    for row in latest:
        statuses = by_row.get((row["row_id"], row["revision"]))
        if not row["judged"]:
            rows["in_progress"] += 1
        elif not statuses:
            rows["auto"] += 1
        elif any(status in ("open", "changes_requested") for status in statuses):
            rows["pending"] += 1
        else:
            rows["reviewed"] += 1
    # 칸(갈래) 단위 집계. 행 하나는 갈래 BRANCHES(3개)칸이고, 카드는 칸마다 최대 하나라서 pending은 검토 대기 목록의 카드 수와 같다.
    # rows는 한 행에 카드가 여러 갈래로 뜨면 행 수가 카드 수보다 작아서 화면의 두 숫자가 어긋났다
    task_status = {(task["row_id"], task["revision"], task["branch"]): task["status"] for task in tasks}
    cells = {"total": 0, "in_progress": 0, "auto": 0, "reviewed": 0, "pending": 0, "held": 0}
    for row in latest:
        for branch in BRANCHES:
            cells["total"] += 1
            if not row["judged"]:
                cells["in_progress"] += 1
                continue
            status = task_status.get((row["row_id"], row["revision"], branch))
            if status is None:
                cells["auto"] += 1
            elif status == "open":
                cells["pending"] += 1
            elif status == "changes_requested":
                cells["held"] += 1          # 작성자에게 수정을 요청해 둔 카드 (검토 대기 목록에는 안 보임)
            else:
                cells["reviewed"] += 1
    pending_by_branch = dict.fromkeys(BRANCHES, 0)
    bands = {"high": 0, "medium": 0, "low": 0}
    confidence_by_branch = {branch: {"high": 0, "medium": 0, "low": 0} for branch in BRANCHES}
    notations = {}
    for task in tasks:
        if task["status"] not in ("open", "changes_requested"):
            continue
        card = decode(task["result"])["branches"][task["branch"]]
        band = confidence_band(card)
        pending_by_branch[task["branch"]] += 1
        bands[band] += 1
        confidence_by_branch[task["branch"]][band] += 1
        for issue in card["issues"]:
            target = issue.get("target")
            if target:
                key = (task["branch"], target)
                notations[key] = notations.get(key, 0) + 1
    days = {row["day"]: row["approved"] for row in daily}
    today = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)).date()
    recent = [{"date": (today - datetime.timedelta(days=offset)).isoformat(),
               "approved": days.get((today - datetime.timedelta(days=offset)).isoformat(), 0)} for offset in range(6, -1, -1)]
    repeated = sorted(notations.items(), key=lambda item: (-item[1], item[0]))[:top]
    return {"timezone": "Asia/Seoul", "rows": rows, "cells": cells, "pending_by_branch": pending_by_branch,
            "confidence_bands": bands,
            "confidence_by_branch": confidence_by_branch, "oldest_waiting_days": oldest,
            "oldest_waiting_days_by_branch": oldest_by_branch, "daily_approvals": recent,
            "repeated_notations": [{"branch": branch, "text": text, "count": count} for (branch, text), count in repeated]}


def _names(resources, branch, codes):
    if branch == "client_project":
        masters = resources["client_project"]["masters"]
        names = {**masters["client_name"], **{pid: p["name"] for pid, p in masters["project_by_id"].items()}}
    else:
        names = {item_id: name for item_id, _, name in resources[branch]["catalog"].values()}
    return [{"id": code, "name": names.get(code)} for code in codes]


CHANGE_SOURCES = ("review", "auto", "dictionary", "master")
MASTER_BRANCH = {"client": "client_project", "project": "client_project", "program": "client_project", "tech": "tech", "role": "role"}
KST = datetime.timezone(datetime.timedelta(hours=9))


def _parse_at(value):
    if not value:
        return None
    parsed = datetime.datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=KST)


def _matches_query(event, query, query_actors):
    """검색어: 표기, 결과 코드·이름, 처리자, 사람 ID (대소문자 무시). 처리자 이름은 server가 찾은 ID(query_actors)로"""
    if event["actor"] is not None and event["actor"] in query_actors:
        return True
    texts = [event["target"], event["actor"], event["person_id"]]
    for result in event["results"]:
        texts += [result["id"], result["name"]]
    return any(query in text.casefold() for text in texts if text)


def list_changes(db, get_resources, limit=50, before=None, *, sources=None, actions=None, actors=None,
                 since=None, query=None, query_actors=None):
    """처리 내역: User2 결정(review), 자동 확정(auto), 사전 등록, 비활성화, 막음(dictionary), 관리자 마스터 추가(master).
    최신 순, before 커서로 이어 읽음.

    조건(출처, 처리 유형, 처리자, 시작 시각, 검색어)을 먼저 걸고 그 결과 기준으로 next_before를 줌.
    counts는 출처 조건만 빼고 나머지 조건을 건 출처별 건수 (화면 탭 옆 숫자)
    """
    resources = get_resources()
    events = []
    # 칸마다 첫 결정의 이전 카드. 검토 항목이 있었으면 카드로 확정된 칸이라 자동 확정으로 세지 않고,
    # 없었으면(관리자가 자동 확정된 칸을 확인하려고 연 카드) 그때의 자동 확정을 그대로 보인다
    first_previous = {}
    # 결정 이력과 판정 결과를 같은 시점으로 읽는다 (그 사이 들어온 결정이 섞이지 않게)
    with db.transaction(write=False, snapshot=True) as connection:
        for log in connection.execute(
            """SELECT log.decision_id, log.action, log.actor, log.detail, log.created_at, tasks.branch, tasks.row_id,
                      tasks.revision, source.person_id
               FROM jev_api.decision_log AS log
               JOIN jev_api.review_tasks AS tasks USING (task_id)
               JOIN jev_api.source_rows AS source ON source.row_id = tasks.row_id AND source.revision = tasks.revision
               ORDER BY log.decision_id"""
        ).fetchall():
            detail = decode(log["detail"])
            if log["action"] != "changes_requested":
                first_previous.setdefault((log["row_id"], log["revision"], log["branch"]), detail.get("previous_card") or {})
            codes = detail.get("item_ids") or [code for code in (detail.get("project_id"), detail.get("client_id")) if code]
            previous = detail.get("previous_card") or {}
            events.append({"id": f"review:{log['decision_id']}", "at": _iso(log["created_at"]), "branch": log["branch"],
                           "source": "review", "action": log["action"], "target": previous.get("raw") or ", ".join(
                               issue.get("target") for issue in previous.get("issues", []) if issue.get("target")),
                           "results": _names(resources, log["branch"], codes), "actor": log["actor"],
                           "row_id": log["row_id"], "person_id": log["person_id"], "note": detail.get("note")})
        for row in connection.execute(
            """SELECT results.row_id, results.revision, results.person_id, results.result, results.created_at
               FROM jev_api.row_results AS results
               JOIN jev_api.source_rows AS source USING (row_id, revision)
               WHERE source.active = TRUE AND results.created_at IS NOT NULL"""
        ).fetchall():
            result = decode(row["result"])
            for branch in BRANCHES:
                card = first_previous.get((row["row_id"], row["revision"], branch), result["branches"].get(branch))
                if not card or card.get("issues"):
                    continue
                if branch == "client_project":
                    codes = [code for code in (card.get("project_id"), card.get("client_id")) if code]
                    target = None
                else:
                    codes, target = [item["id"] for item in card["confirmed"]], card.get("raw")
                events.append({"id": f"auto:{row['row_id']}:{branch}", "at": _iso(row["created_at"]), "branch": branch,
                               "source": "auto", "action": "auto_confirm", "target": target,
                               "results": _names(resources, branch, codes), "actor": None,
                               "row_id": row["row_id"], "person_id": row["person_id"], "note": None})
        for rule in connection.execute(
            """SELECT v.rule_id, v.revision, v.entity_type AS kind, v.alias_key, v.alias_text,
                      CASE v.entity_type
                          WHEN 'client' THEN v.client_id
                          WHEN 'tech' THEN v.tech_id
                          WHEN 'role' THEN v.role_id
                      END AS item_id,
                      v.origin, v.status, v.block_reason, v.conditions, v.created_at
                 FROM dictionary.rule_version v
                WHERE v.entity_type IN ('client', 'tech', 'role')
                  AND v.origin <> 'baseline'"""
        ).fetchall():
            branch = {"client": "client_project"}.get(rule["kind"], rule["kind"])
            cond = rule["conditions"] if isinstance(rule["conditions"], dict) else {}
            meta = cond.get("meta") if isinstance(cond.get("meta"), dict) else {}
            if rule["status"] == "active":
                action = "alias_add"
            elif rule["status"] == "inactive":
                action = "alias_deactivate"
            else:
                action = "alias_block"
            events.append({"id": f"dictionary:{rule['rule_id']}:{rule['revision']}", "at": _iso(rule["created_at"]),
                           "branch": branch, "source": "dictionary",
                           "action": action,
                           "target": rule["alias_text"] or rule["alias_key"],
                           "results": _names(resources, branch, [rule["item_id"]] if rule["item_id"] else []),
                           "actor": meta.get("actor") or rule["origin"], "row_id": meta.get("row_id"),
                           "person_id": None, "note": rule["block_reason"]})
        for change in connection.execute(
            """SELECT change_id, entity, entity_key, after_value, changed_by, changed_at
                 FROM master.change_log
                WHERE status = 'applied' AND change = 'create'"""
        ).fetchall():
            branch = MASTER_BRANCH.get(change["entity"])
            if branch is None:
                continue
            after = change["after_value"] if isinstance(change["after_value"], dict) else {}
            # 워커 리소스에는 새 마스터가 아직 없을 수 있어서 이름은 after_value에서 (고객사는 display_name이 화면 이름)
            # jsonb라 문자열이 아닌 값도 들어올 수 있다. 문자열만 이름으로 쓴다 (검색의 casefold가 깨지지 않게)
            name, display_name = after.get("name"), after.get("display_name")
            if change["entity"] == "client" and isinstance(display_name, str) and display_name:
                name = display_name
            if not isinstance(name, str):
                name = None
            events.append({"id": f"master:{change['change_id']}", "at": _iso(change["changed_at"]), "branch": branch,
                           "source": "master", "action": "master_create", "target": name,
                           "results": [{"id": change["entity_key"], "name": name}],
                           "actor": str(change["changed_by"]) if change["changed_by"] else None,
                           "row_id": None, "person_id": None, "note": None})
    for event in events:
        event["cursor"] = f"{event['at']}|{event['id']}"
    if actions:
        events = [event for event in events if event["action"] in set(actions)]
    if actors:
        events = [event for event in events if event["actor"] in set(actors)]
    if since is not None:
        since = since if since.tzinfo else since.replace(tzinfo=KST)
        events = [event for event in events if event["at"] and _parse_at(event["at"]) >= since]
    if query and query.strip():
        needle, extra = query.strip().casefold(), set(query_actors or ())
        events = [event for event in events if _matches_query(event, needle, extra)]
    counts = dict.fromkeys(CHANGE_SOURCES, 0)
    for event in events:
        counts[event["source"]] += 1
    counts["all"] = len(events)
    if sources:
        events = [event for event in events if event["source"] in set(sources)]
    events.sort(key=lambda event: (event["at"] or "", event["id"]), reverse=True)
    if before:
        at, _, ident = before.partition("|")
        events = [event for event in events if (event["at"] or "", event["id"]) < (at, ident)]
    page = events[:limit]
    return {"changes": page, "next_before": page[-1]["cursor"] if len(events) > limit else None, "counts": counts}
