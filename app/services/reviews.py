"""Apply User2 decisions to the current source revision and keep an audit record."""

from app.db import AliasConflict, decode, encode, register_alias
from app.services.publication import rebuild_participations
from jev_loop.client_project import project_covers_period


class ReviewNotFound(LookupError):
    pass


class ReviewConflict(ValueError):
    pass


class InvalidDecision(ValueError):
    pass


REVIEW_QUERY = """
SELECT tasks.task_id, tasks.row_id, tasks.revision, tasks.branch, tasks.status,
       tasks.decision_revision, source.person_id, source.active, results.result,
       log.action AS last_action, log.actor AS last_actor, log.detail AS last_detail
FROM review_tasks AS tasks
JOIN source_rows AS source USING (row_id, revision)
JOIN row_results AS results USING (row_id, revision)
LEFT JOIN decision_log AS log ON log.decision_id = (
    SELECT MAX(entry.decision_id) FROM decision_log AS entry WHERE entry.task_id = tasks.task_id
)
"""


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


def list_reviews(db, person_id, status, limit, offset, cursor=None):
    """카드 목록과 다음 커서. 커서를 쓰면 task_id 순으로 이어 읽는다 (#37).

    첫 요청(offset 0, cursor 없음) 때의 최대 task_id를 스냅샷으로 커서에 넣는다. 그 뒤 페이지는 스냅샷 안에서
    앞 페이지 마지막 task_id 다음부터 읽어서, 페이지 사이에 카드가 처리되거나 새로 생겨도 빠지거나 겹치지 않는다.
    offset을 주면 예전처럼 offset으로 읽고 커서는 주지 않는다.
    """
    with db.transaction(write=False) as connection:
        if offset:
            records = connection.execute(
                REVIEW_QUERY + """
                WHERE tasks.status = ? AND (? IS NULL OR source.person_id = ?)
                ORDER BY tasks.task_id LIMIT ? OFFSET ?
                """,
                (status, person_id, person_id, limit, offset),
            ).fetchall()
            return [review_response(record) for record in records], None
        if cursor is None:
            snapshot = connection.execute("SELECT COALESCE(MAX(task_id), 0) FROM review_tasks").fetchone()[0]
            after = 0
        else:
            snapshot, after = parse_cursor(cursor)
        records = connection.execute(
            REVIEW_QUERY + """
            WHERE tasks.status = ? AND (? IS NULL OR source.person_id = ?)
              AND tasks.task_id > ? AND tasks.task_id <= ?
            ORDER BY tasks.task_id LIMIT ?
            """,
            (status, person_id, person_id, after, snapshot, limit + 1),
        ).fetchall()
    page = [review_response(record) for record in records[:limit]]
    next_cursor = f"{snapshot}.{page[-1]['task_id']}" if len(records) > limit else None
    return page, next_cursor


def open_review(db, row_id, source_revision, branch):
    """Open a card for an existing result without changing its published values."""
    with db.transaction() as connection:
        source = connection.execute(
            "SELECT revision, active FROM source_rows WHERE row_id = ? ORDER BY revision DESC LIMIT 1", (row_id,)
        ).fetchone()
        if source is None:
            raise ReviewNotFound("원천 이력을 찾을 수 없습니다.")
        if not source["active"] or source["revision"] != source_revision:
            raise ReviewConflict("원천 이력이 수정됐습니다. 최신 버전을 열어주세요.")
        result = connection.execute(
            "SELECT result FROM row_results WHERE row_id = ? AND revision = ?", (row_id, source_revision)
        ).fetchone()
        if result is None or branch not in decode(result["result"])["branches"]:
            raise ReviewConflict("해당 갈래의 정규화가 완료된 뒤 검토할 수 있습니다.")

        connection.execute(
            """INSERT INTO review_tasks (row_id, revision, branch, status) VALUES (?, ?, ?, 'open')
               ON CONFLICT (row_id, revision, branch) DO NOTHING""",
            (row_id, source_revision, branch),
        )
        record = connection.execute(
            REVIEW_QUERY + "WHERE tasks.row_id = ? AND tasks.revision = ? AND tasks.branch = ?",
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
    with db.transaction() as connection:
        record = connection.execute(REVIEW_QUERY + "WHERE tasks.task_id = ?", (task_id,)).fetchone()
        if record is None:
            raise ReviewNotFound("검토 카드를 찾을 수 없습니다.")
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
                """SELECT 1 FROM review_tasks WHERE row_id = ? AND revision = ?
                   AND status = 'changes_requested' LIMIT 1""",
                (record["row_id"], record["revision"]),
            ).fetchone()
            if correction_pending:
                raise ReviewConflict("이 이력에 원천 수정 요청이 있습니다. 작성자의 저장 이후 검토하세요.")
            resources = get_resources()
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
                        raise ReviewConflict(str(error)) from error
                    registered.append({"kind": kind, "text": text, "item_id": item_id, "outcome": outcome})
            decision = dict(decision, registered=registered)
            result["branches"][branch] = card
            connection.execute(
                "UPDATE row_results SET result = ? WHERE row_id = ? AND revision = ?",
                (encode(result), record["row_id"], record["revision"]),
            )
            new_status = "resolved"

        connection.execute(
            "UPDATE review_tasks SET status = ?, decision_revision = decision_revision + 1 WHERE task_id = ?",
            (new_status, task_id),
        )
        detail = {**decision, "source_revision": record["revision"], "previous_card": previous_card}
        connection.execute(
            "INSERT INTO decision_log (task_id, action, actor, detail) VALUES (?, ?, ?, ?)",
            (task_id, action, decision["actor"], encode(detail)),
        )
        if new_status == "resolved":
            rebuild_participations(connection, record["person_id"])
        updated = connection.execute(REVIEW_QUERY + "WHERE tasks.task_id = ?", (task_id,)).fetchone()
    return review_response(updated)
