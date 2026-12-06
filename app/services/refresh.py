"""ops.refresh_job(RULE_CHANGE)을 소비해 영향 받는 활성 원천 행을 재판정 큐에 등록한다.

재판정은 행 단위(source_rows revision + 1)로 수행되며, 영향 받는 행의 모든 갈래가 최신 RDS 사전 기준으로 다시 평가된다.
"""

import logging

from app.db import LATEST_RULES_SQL, decode
from app.services.rds_sync import sync_source_row
from jev_loop.data import clean_text, is_blank, lookup_key
from jev_loop.field_pipeline import split_clean_pieces

LOGGER = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
DEFAULT_LEASE_SECONDS = 600
DEFAULT_RETRY_BACKOFF_SECONDS = 5
BRANCH_FOR_ENTITY = {"client": "client_project", "tech": "tech", "role": "role"}
RAW_FIELD_FOR_ENTITY = {"client": "client", "tech": "tech", "role": "role"}


def _raw_matches_alias(raw_obj, entity_type, alias_key):
    """정규화기가 사전을 실제로 조회하는 표기만 맞춘다.
    고객사는 원문 고객사 칸 전체, 기술·역할은 칸 전체와 split_clean_pieces 조각 (resolve_client, normalize_field와 같은 기준)."""
    field = RAW_FIELD_FOR_ENTITY.get(entity_type)
    if not field or not isinstance(raw_obj, dict):
        return False
    value = raw_obj.get(field)
    if is_blank(value):
        return False
    if entity_type == "client":
        return lookup_key(value) == alias_key
    cleaned = clean_text(value)
    if not cleaned:
        return False
    if lookup_key(cleaned) == alias_key:
        return True
    return any(lookup_key(piece) == alias_key for piece in (split_clean_pieces(cleaned) or ()))


def _issue_matches_alias(result_obj, entity_type, branch, alias_key):
    """검토 이슈의 표기가 별칭과 같은지. 고객사는 이슈 표기(CLIENT_BLANK에는 프로젝트명이 들어감)가 아니라
    원문 고객사 칸으로만 판단하므로 여기서는 보지 않는다."""
    if entity_type == "client" or not isinstance(result_obj, dict):
        return False
    card = (result_obj.get("branches") or {}).get(branch)
    if not isinstance(card, dict):
        return False
    for issue in card.get("issues") or []:
        target = issue.get("target") if isinstance(issue, dict) else None
        if isinstance(target, str) and target.strip() and lookup_key(clean_text(target)) == alias_key:
            return True
    return False


def _active_aliases(conn, kind):
    """RDS 최신 활성 별칭의 표기키 -> 코드. 정규화기가 칸 전체에 먼저 적용하는 사전."""
    return {
        r["alias_key"]: r["item_id"]
        for r in conn.execute(LATEST_RULES_SQL).fetchall()
        if r["kind"] == kind and r["status"] == "active" and r["item_id"]
    }


def claim_refresh_job(db, *, lease_seconds=DEFAULT_LEASE_SECONDS):
    """pending 또는 lease가 만료된 RULE_CHANGE 작업을 하나 선점한다."""
    with db.transaction() as conn:
        while True:
            job = conn.execute(
                """SELECT job_id, trigger_type, rule_id, change_id, status, attempt_count
                     FROM ops.refresh_job
                    WHERE trigger_type = 'RULE_CHANGE'
                      AND (
                          status = 'pending'
                          OR (status = 'running' AND (lease_expires_at IS NULL OR lease_expires_at <= now()))
                      )
                    ORDER BY created_at, job_id
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1"""
            ).fetchone()
            if job is None:
                return None
            next_attempt = int(job["attempt_count"] or 0) + 1
            if next_attempt > MAX_ATTEMPTS:
                conn.execute(
                    "UPDATE ops.refresh_job SET status = 'failed', lease_expires_at = NULL WHERE job_id = %s",
                    (job["job_id"],),
                )
                continue
            conn.execute(
                """UPDATE ops.refresh_job
                      SET status = 'running',
                          attempt_count = %s,
                          lease_expires_at = now() + make_interval(secs => %s)
                    WHERE job_id = %s""",
                (next_attempt, lease_seconds, job["job_id"]),
            )
            return dict(job, attempt_count=next_attempt)


ELIGIBLE_REVIEW_FILTER_SQL = """
EXISTS (
    SELECT 1 FROM jev_api.review_tasks rt
     WHERE rt.row_id = sr.row_id AND rt.revision = sr.revision
       AND rt.branch = %s AND rt.status = 'open'
)
AND NOT EXISTS (
    SELECT 1 FROM jev_api.review_tasks other
     WHERE other.row_id = sr.row_id AND other.revision = sr.revision
       AND (
           other.status = 'changes_requested'
           OR (
               other.status = 'resolved'
               AND EXISTS (
                   SELECT 1 FROM jev_api.decision_log d
                    WHERE d.task_id = other.task_id AND d.action = 'approve'
               )
           )
       )
)
"""


def _has_eligible_review_card(conn, row_id, revision, branch):
    """잠금 아래에서 대상 행이 여전히 열린 검토 카드(issues 존재)이고 수동 승인·수정 요청이 없는지 확인한다."""
    row = conn.execute(
        f"""SELECT rr.result
              FROM jev_api.source_rows sr
              JOIN jev_api.row_results rr
                ON rr.row_id = sr.row_id AND rr.revision = sr.revision
             WHERE sr.row_id = %s AND sr.revision = %s AND sr.active = TRUE
               AND {ELIGIBLE_REVIEW_FILTER_SQL}""",
        (row_id, revision, branch),
    ).fetchone()
    if row is None:
        return False
    result_obj = decode(row["result"]) if row["result"] else None
    card = ((result_obj or {}).get("branches") or {}).get(branch)
    return isinstance(card, dict) and bool(card.get("issues"))


def _find_affected_rows(conn, *, job_id, entity_type, alias_key, open_cards_only=False):
    branch = BRANCH_FOR_ENTITY[entity_type]
    already_handled = {
        r["row_id"]
        for r in conn.execute(
            "SELECT row_id FROM ops.refresh_target WHERE job_id = %s",
            (job_id,),
        ).fetchall()
    }
    if open_cards_only:
        rows = conn.execute(
            f"""SELECT sr.row_id, sr.revision, sr.person_id, sr.raw, sr.context,
                       sr.source_key, sr.source_version, rr.result
                  FROM jev_api.source_rows sr
                  JOIN jev_api.row_results rr
                    ON rr.row_id = sr.row_id AND rr.revision = sr.revision
                 WHERE sr.active = TRUE
                   AND {ELIGIBLE_REVIEW_FILTER_SQL}
                 ORDER BY sr.person_id, sr.row_id""",
            (branch,),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT sr.row_id, sr.revision, sr.person_id, sr.raw, sr.context,
                      sr.source_key, sr.source_version, rr.result
                 FROM jev_api.source_rows sr
                 LEFT JOIN jev_api.row_results rr
                   ON rr.row_id = sr.row_id AND rr.revision = sr.revision
                WHERE sr.active = TRUE
                ORDER BY sr.person_id, sr.row_id"""
        ).fetchall()

    whole_aliases = _active_aliases(conn, entity_type) if open_cards_only and entity_type in ("tech", "role") else {}
    matched = []
    for row in rows:
        if row["row_id"] in already_handled:
            continue
        raw_obj = decode(row["raw"])
        result_obj = decode(row["result"]) if row["result"] else None
        if open_cards_only:
            card = ((result_obj or {}).get("branches") or {}).get(branch)
            if not isinstance(card, dict) or not card.get("issues"):
                continue
            # 칸 전체가 단일 별칭이면 정규화기는 그 코드만 남긴다. 같은 승인에서 칸 전체 표기와 조각 표기를 함께
            # 등록해도 이미 확정된 다른 코드가 사라지지 않게 건너뜀 (기술·역할)
            raw_text = raw_obj.get(RAW_FIELD_FOR_ENTITY[entity_type]) if isinstance(raw_obj, dict) else None
            whole_id = whole_aliases.get(lookup_key(clean_text(raw_text))) if isinstance(raw_text, str) else None
            if whole_id and any(item.get("id") != whole_id for item in (card.get("confirmed") or [])):
                continue
        if _raw_matches_alias(raw_obj, entity_type, alias_key) or _issue_matches_alias(result_obj, entity_type, branch, alias_key):
            matched.append(row)
    return matched


def _requeue_person_rows(
    conn,
    *,
    job_id,
    attempt_count,
    person_id,
    candidate_revisions,
    open_cards_only=False,
    branch=None,
):
    """한 사람의 영향 행들을 잠금 아래 새 revision으로 승격해 재판정 큐에 넣는다."""
    # lease 만료로 다른 워커가 이 작업을 재선점했으면 아무것도 수정하지 않고 중단
    owned = conn.execute(
        """SELECT 1 FROM ops.refresh_job
            WHERE job_id = %s AND status = 'running' AND attempt_count = %s
            FOR SHARE""",
        (job_id, attempt_count),
    ).fetchone()
    if owned is None:
        return 0, False

    conn.execute("SELECT 1 FROM jev_api.profiles WHERE person_id = %s FOR UPDATE", (person_id,))
    queued_count = 0
    for row_id in sorted(candidate_revisions.keys()):
        expected_rev = int(candidate_revisions[row_id])
        if conn.execute(
            "SELECT 1 FROM ops.refresh_target WHERE job_id = %s AND row_id = %s",
            (job_id, row_id),
        ).fetchone() is not None:
            continue

        current = conn.execute(
            """SELECT row_id, revision, person_id, raw, context, source_key, source_version
                 FROM jev_api.source_rows
                WHERE row_id = %s AND active = TRUE
                ORDER BY revision DESC
                LIMIT 1""",
            (row_id,),
        ).fetchone()
        if current is None or int(current["revision"]) != expected_rev:
            continue
        if open_cards_only and branch and not _has_eligible_review_card(conn, row_id, expected_rev, branch):
            continue
        prev_rev = int(current["revision"])
        new_rev = prev_rev + 1

        career = conn.execute(
            """SELECT revision, evaluated_catalog_revision
                 FROM work.career
                WHERE row_id = %s AND source_revision = %s""",
            (row_id, prev_rev),
        ).fetchone()
        if career is not None:
            conn.execute(
                """INSERT INTO ops.refresh_target
                     (job_id, row_id, expected_source_revision, expected_career_revision,
                      expected_catalog_revision, status)
                   VALUES (%s, %s, %s, %s, %s, 'queued')
                   ON CONFLICT (job_id, row_id) DO NOTHING""",
                (job_id, row_id, prev_rev, career["revision"], career["evaluated_catalog_revision"]),
            )

        old_key = (row_id, prev_rev)
        conn.execute(
            "UPDATE jev_api.source_rows SET active = FALSE WHERE row_id = %s AND revision = %s",
            old_key,
        )
        conn.execute(
            """UPDATE jev_api.row_jobs
                  SET status = 'superseded', lease_token = NULL, lease_until = NULL
                WHERE row_id = %s AND revision = %s AND status IN ('queued', 'running', 'failed')""",
            old_key,
        )
        conn.execute(
            """UPDATE jev_api.review_tasks
                  SET status = 'superseded', decision_revision = decision_revision + 1
                WHERE row_id = %s AND revision = %s AND status IN ('open', 'changes_requested')""",
            old_key,
        )
        conn.execute(
            """INSERT INTO jev_api.source_rows
                 (row_id, revision, person_id, raw, context, active, removed, source_key, source_version)
               VALUES (%s, %s, %s, %s, %s, TRUE, FALSE, %s, %s)""",
            (row_id, new_rev, person_id, current["raw"], current["context"],
             current["source_key"], current["source_version"]),
        )
        src_row = conn.execute(
            'SELECT source_id FROM source."row" WHERE row_id = %s AND source_revision = %s',
            old_key,
        ).fetchone()
        if src_row is not None:
            sync_source_row(
                conn,
                row_id=row_id,
                revision=new_rev,
                source_id=src_row["source_id"],
                person_id=person_id,
                raw_json=current["raw"],
            )
        conn.execute(
            "INSERT INTO jev_api.row_jobs (row_id, revision, status) VALUES (%s, %s, 'queued')",
            (row_id, new_rev),
        )
        queued_count += 1
    return queued_count, True


def process_next_refresh_job(
    db,
    *,
    lease_seconds=DEFAULT_LEASE_SECONDS,
    retry_backoff_seconds=DEFAULT_RETRY_BACKOFF_SECONDS,
):
    """대기 중인 RULE_CHANGE 재판정 작업 하나를 처리한다. 처리한 작업이 있으면 True."""
    job = claim_refresh_job(db, lease_seconds=lease_seconds)
    if job is None:
        return False
    job_id = job["job_id"]
    attempt_count = job["attempt_count"]
    try:
        from_review = False
        target_branch = None
        with db.transaction(write=False) as conn:
            rule = None
            if job["rule_id"] is not None:
                rule = conn.execute(
                    """SELECT rule_id, revision, entity_type, alias_key, tech_id, status, conditions
                         FROM dictionary.rule_version
                        WHERE rule_id = %s
                        ORDER BY revision DESC
                        LIMIT 1""",
                    (job["rule_id"],),
                ).fetchone()
            if rule is None or rule["entity_type"] not in BRANCH_FOR_ENTITY:
                matched = []
            else:
                target_branch = BRANCH_FOR_ENTITY[rule["entity_type"]]
                raw_conditions = rule["conditions"]
                conditions = raw_conditions if isinstance(raw_conditions, dict) else (decode(raw_conditions) if raw_conditions else {})
                meta = conditions.get("meta") if isinstance(conditions, dict) else None
                has_task_meta = isinstance(meta, dict) and bool(meta.get("task_id"))
                if has_task_meta and rule["status"] != "active":
                    matched = []
                else:
                    from_review = has_task_meta
                    matched = _find_affected_rows(
                        conn,
                        job_id=job_id,
                        entity_type=rule["entity_type"],
                        alias_key=rule["alias_key"],
                        open_cards_only=from_review,
                    )

        by_person = {}
        for row in matched:
            by_person.setdefault(row["person_id"], {})[row["row_id"]] = int(row["revision"])

        total_queued = 0
        for person_id in sorted(by_person.keys()):
            with db.transaction() as conn:
                queued, still_owned = _requeue_person_rows(
                    conn,
                    job_id=job_id,
                    attempt_count=attempt_count,
                    person_id=person_id,
                    candidate_revisions=by_person[person_id],
                    open_cards_only=from_review,
                    branch=target_branch,
                )
                if not still_owned:
                    LOGGER.warning("재판정 작업 %s 소유권 상실(attempt=%d)로 중단", job_id, attempt_count)
                    return True
                total_queued += queued

        with db.transaction() as conn:
            conn.execute(
                """UPDATE ops.refresh_job
                      SET status = 'done', lease_expires_at = NULL
                    WHERE job_id = %s AND status = 'running' AND attempt_count = %s""",
                (job_id, attempt_count),
            )
        LOGGER.info("재판정 작업 %s 완료 (재큐잉 %d건)", job_id, total_queued)
    except Exception:
        LOGGER.exception("재판정 작업 %s 처리 실패", job_id)
        with db.transaction() as conn:
            if attempt_count >= MAX_ATTEMPTS:
                conn.execute(
                    """UPDATE ops.refresh_job
                          SET status = 'failed', lease_expires_at = NULL
                        WHERE job_id = %s AND status = 'running' AND attempt_count = %s""",
                    (job_id, attempt_count),
                )
            else:
                # 짧은 백오프 뒤 lease 만료 재선점으로 재시도 (워커 루프 즉시 소진 방지)
                conn.execute(
                    """UPDATE ops.refresh_job
                          SET status = 'running',
                              lease_expires_at = now() + make_interval(secs => %s)
                        WHERE job_id = %s AND status = 'running' AND attempt_count = %s""",
                    (retry_backoff_seconds, job_id, attempt_count),
                )
    return True
