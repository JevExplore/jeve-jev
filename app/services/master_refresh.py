"""고객사, 기술 마스터가 추가되면 그 갈래의 열린 카드를 다시 판정한다 (#80).

- 관리자 마스터 추가(master.change_log applied, create, client 또는 tech)마다 ops.refresh_job(MASTER_CHANGE)을 하나 만든다
- 작업 하나를 잡으면 같은 종류의 밀린 작업을 함께 잡아 열린 카드를 한 번만 돈다
- 그 갈래만 새 마스터로 다시 판정한다. 행 revision, 다른 갈래, 이미 확정된 칸은 그대로 둔다
- 확정되면 카드를 닫고(resolved) decision_log에 master_refresh로 남긴다. 여전히 애매하면 카드를 건드리지 않는다
  (User2가 보던 카드가 바뀌지 않게. 새 마스터는 '목록에 없음'에서 고를 수 있다)
- 프로젝트, 역할 마스터 추가는 대상이 아니다
"""

import logging

from jev_loop.growth import jev_entries
from jev_loop.participation import is_approved
from jev_loop.project_row import normalize_project_row

from app.db import decode, encode, register_alias, with_rules
from app.rds_resources import load_resources_from_rds
from app.services.publication import rebuild_participations
from app.services.rds_sync import sync_work_career

LOGGER = logging.getLogger(__name__)

REFRESH_BRANCH = {"client": "client_project", "tech": "tech"}
DICTIONARY_KIND = {"client_project": "client", "tech": "tech"}
ACTION = "master_refresh"
ACTOR = "jev"
MAX_ATTEMPTS = 3
DEFAULT_LEASE_SECONDS = 600
DEFAULT_RETRY_BACKOFF_SECONDS = 5

ACTIVE_JOB = """job.trigger_type = 'MASTER_CHANGE'
  AND (job.status = 'pending' OR (job.status = 'running' AND (job.lease_expires_at IS NULL OR job.lease_expires_at <= now())))"""


def enqueue_master_refresh_jobs(db):
    """작업이 없는 고객사, 기술 마스터 추가 기록마다 작업을 만든다. 만든 개수."""
    with db.transaction() as conn:
        # 워커가 여럿이어도 같은 기록에 작업이 두 번 생기지 않게
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('master_refresh:enqueue'))")
        rows = conn.execute(
            """INSERT INTO ops.refresh_job (trigger_type, change_id, status)
               SELECT 'MASTER_CHANGE', log.change_id, 'pending'
                 FROM master.change_log AS log
                WHERE log.status = 'applied' AND log.change = 'create' AND log.entity = ANY(%s)
                  AND NOT EXISTS (SELECT 1 FROM ops.refresh_job AS job WHERE job.change_id = log.change_id)
                ORDER BY log.changed_at, log.change_id
               RETURNING job_id""",
            (list(REFRESH_BRANCH),),
        ).fetchall()
    return len(rows)


def claim_master_jobs(db, *, lease_seconds=DEFAULT_LEASE_SECONDS):
    """가장 오래된 작업의 종류(client 또는 tech)로 밀린 작업을 모두 잡는다. (entity, [{job_id, change_id, attempt}]) 또는 None"""
    with db.transaction() as conn:
        while True:
            first = conn.execute(
                f"""SELECT log.entity
                      FROM ops.refresh_job AS job
                      JOIN master.change_log AS log USING (change_id)
                     WHERE {ACTIVE_JOB}
                     ORDER BY job.created_at, job.job_id
                     FOR UPDATE OF job SKIP LOCKED
                     LIMIT 1"""
            ).fetchone()
            if first is None:
                return None
            jobs = conn.execute(
                f"""SELECT job.job_id, job.change_id, job.attempt_count
                      FROM ops.refresh_job AS job
                      JOIN master.change_log AS log USING (change_id)
                     WHERE {ACTIVE_JOB} AND log.entity = %s
                     ORDER BY job.created_at, job.job_id
                     FOR UPDATE OF job SKIP LOCKED""",
                (first["entity"],),
            ).fetchall()
            exhausted = [job["job_id"] for job in jobs if int(job["attempt_count"] or 0) >= MAX_ATTEMPTS]
            if exhausted:
                conn.execute(
                    "UPDATE ops.refresh_job SET status = 'failed', lease_expires_at = NULL WHERE job_id = ANY(%s)",
                    (exhausted,),
                )
            claimed = [dict(job, attempt_count=int(job["attempt_count"] or 0) + 1)
                       for job in jobs if job["job_id"] not in exhausted]
            if not claimed:
                continue
            conn.execute(
                """UPDATE ops.refresh_job
                      SET status = 'running', attempt_count = attempt_count + 1,
                          lease_expires_at = now() + make_interval(secs => %s)
                    WHERE job_id = ANY(%s)""",
                (lease_seconds, [job["job_id"] for job in claimed]),
            )
            return first["entity"], claimed


def _extend_lease(db, job_ids, lease_seconds):
    with db.transaction() as conn:
        conn.execute(
            """UPDATE ops.refresh_job SET lease_expires_at = now() + make_interval(secs => %s)
                WHERE job_id = ANY(%s) AND status = 'running'""",
            (lease_seconds, job_ids),
        )


def _open_cards(db, branch):
    with db.transaction(write=False) as conn:
        return conn.execute(
            """SELECT tasks.task_id, tasks.row_id, tasks.revision, tasks.decision_revision,
                      source.person_id, source.raw, source.context
                 FROM jev_api.review_tasks AS tasks
                 JOIN jev_api.source_rows AS source USING (row_id, revision)
                WHERE tasks.branch = %s AND tasks.status = 'open' AND source.active = TRUE
                  AND NOT EXISTS (SELECT 1 FROM jev_api.review_tasks AS held
                                   WHERE held.row_id = tasks.row_id AND held.revision = tasks.revision
                                     AND held.status = 'changes_requested')
                ORDER BY tasks.task_id""",
            (branch,),
        ).fetchall()


def _close_card(db, card, branch, new_card, resources, change_ids):
    """다시 판정해 확정된 갈래를 결과에 넣고 카드를 닫는다. 그 사이 카드가 바뀌었으면 아무것도 하지 않고 False"""
    with db.transaction() as conn:
        current = conn.execute(
            """SELECT tasks.status, tasks.decision_revision, source.active, results.result
                 FROM jev_api.review_tasks AS tasks
                 JOIN jev_api.source_rows AS source USING (row_id, revision)
                 JOIN jev_api.row_results AS results USING (row_id, revision)
                WHERE tasks.task_id = %s
                FOR UPDATE OF tasks""",
            (card["task_id"],),
        ).fetchone()
        if (current is None or current["status"] != "open" or not current["active"]
                or current["decision_revision"] != card["decision_revision"]):
            return False
        result = decode(current["result"])
        previous_card = result["branches"][branch]
        result["branches"][branch] = new_card
        conn.execute(
            "UPDATE jev_api.row_results SET result = %s WHERE row_id = %s AND revision = %s",
            (encode(result), card["row_id"], card["revision"]),
        )
        conn.execute(
            "UPDATE jev_api.review_tasks SET status = 'resolved', decision_revision = decision_revision + 1 WHERE task_id = %s",
            (card["task_id"],),
        )
        if branch == "client_project":
            codes = {key: new_card.get(key) for key in ("project_id", "client_id", "pre_hire")}
        else:
            codes = {"item_ids": [item["id"] for item in new_card["confirmed"]]}
        detail = {**codes, "note": "마스터 추가로 다시 판정해 확정", "change_ids": change_ids,
                  "source_revision": card["revision"], "previous_card": previous_card}
        conn.execute(
            "INSERT INTO jev_api.decision_log (task_id, action, actor, detail) VALUES (%s, %s, %s, %s)",
            (card["task_id"], ACTION, ACTOR, encode(detail)),
        )
        # 새 작업과 같은 기준: Jev가 0.95 이상으로 고른 표기는 사전에 넣는다 (이 갈래 것만)
        kind = DICTIONARY_KIND[branch]
        for entry_kind, text, item_id in sorted(jev_entries(result)):
            if entry_kind == kind:
                register_alias(conn, resources, entry_kind, text, item_id, "jev", row_id=card["row_id"])
        still_pending = any(value.get("issues") for value in result["branches"].values())
        sync_work_career(
            conn, row_id=card["row_id"], revision=card["revision"],
            result=result, review_status="pending" if still_pending else "approved",
        )
        if is_approved(result):
            rebuild_participations(conn, card["person_id"])
    return True


def refresh_branch(db, branch, ask_jev, as_of, *, change_ids, job_ids=(), strict_period=False,
                   lease_seconds=DEFAULT_LEASE_SECONDS):
    """갈래의 열린 카드를 새 마스터로 다시 판정한다. {checked, resolved, kept, skipped}"""
    resources = load_resources_from_rds(db)   # 막 추가된 마스터가 들어가도록 여기서 새로 읽는다
    with db.transaction(write=False) as conn:
        effective = with_rules(conn, resources)
    summary = {"checked": 0, "resolved": 0, "kept": 0, "skipped": 0}
    for card in _open_cards(db, branch):
        summary["checked"] += 1
        result = normalize_project_row(
            decode(card["raw"]), decode(card["context"]), effective, ask_jev,
            branches=(branch,), as_of=as_of, strict_project_period=strict_period,
        )
        new_card = result["branches"][branch]
        if new_card["issues"]:
            summary["kept"] += 1
        elif _close_card(db, card, branch, new_card, resources, change_ids):
            summary["resolved"] += 1
        else:
            summary["skipped"] += 1   # 그 사이 User2가 답했거나 원천이 바뀜
        if job_ids:
            _extend_lease(db, list(job_ids), lease_seconds)
    return summary


def process_next_master_refresh(db, ask_jev, as_of, *, strict_period=False, lease_seconds=DEFAULT_LEASE_SECONDS,
                                retry_backoff_seconds=DEFAULT_RETRY_BACKOFF_SECONDS):
    """밀린 작업이 있으면 한 종류(고객사 또는 기술)를 처리한다. 처리했으면 True. 작업은 enqueue_master_refresh_jobs가 만든다"""
    claimed = claim_master_jobs(db, lease_seconds=lease_seconds)
    if claimed is None:
        return False
    entity, jobs = claimed
    job_ids = [job["job_id"] for job in jobs]
    branch = REFRESH_BRANCH[entity]
    try:
        summary = refresh_branch(
            db, branch, ask_jev, as_of, change_ids=[str(job["change_id"]) for job in jobs], job_ids=job_ids,
            strict_period=strict_period, lease_seconds=lease_seconds,
        )
        with db.transaction() as conn:
            conn.execute(
                "UPDATE ops.refresh_job SET status = 'done', lease_expires_at = NULL WHERE job_id = ANY(%s) AND status = 'running'",
                (job_ids,),
            )
        LOGGER.info("마스터 추가 %d건으로 %s 카드 다시 판정: %s", len(jobs), branch, summary)
    except Exception:
        LOGGER.exception("마스터 추가 재판정 실패 (%s, 작업 %d건)", branch, len(jobs))
        with db.transaction() as conn:
            conn.execute(
                """UPDATE ops.refresh_job
                      SET status = CASE WHEN attempt_count >= %s THEN 'failed' ELSE 'running' END,
                          lease_expires_at = CASE WHEN attempt_count >= %s THEN NULL
                                                  ELSE now() + make_interval(secs => %s) END
                    WHERE job_id = ANY(%s) AND status = 'running'""",
                (MAX_ATTEMPTS, MAX_ATTEMPTS, retry_backoff_seconds, job_ids),
            )
    return True
