"""원천 프로필 접수, 작업 상태와 확정 결과 조회."""

from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Query, Request, status

from jev_loop.participation import is_approved

from app.db import LATEST_RULES_SQL, decode
from app.schemas import IngestResult, JobStatus, ProfileSnapshot
from app.services.normalization import ProfileRevisionConflict, SourceConflict, ingest_profile
from app.services.publication import get_evidence, list_participations
from app.services.rds_sync import final_sync_enabled

router = APIRouter(prefix="/normalization", tags=["normalization"])

JOB_COLUMNS = "job_id, row_id, revision, status, error"


@router.put("/profiles/{person_id}", status_code=status.HTTP_202_ACCEPTED, response_model=IngestResult)
def submit_profile(person_id: str, snapshot: ProfileSnapshot, request: Request,
                   if_match: Optional[str] = Header(default=None)):
    """한 사람의 전체 프로필을 등록한다. 실제 S3는 SQS 워커가 읽는다.

    If-Match에 마지막으로 받은 profile_revision(처음이면 0)을 넣으면, 그사이 다른 저장이 있었을 때 412로 막는다.
    """
    if person_id != snapshot.person_id:
        raise HTTPException(422, "URL과 프로필의 person_id가 다릅니다.")
    expected = None
    if if_match is not None:
        value = if_match.strip().strip('"')
        if not value.isdigit():
            raise HTTPException(422, "If-Match에는 profile_revision 숫자를 넣으세요.")
        expected = int(value)
    try:
        return ingest_profile(request.app.state.db, snapshot.model_dump(mode="json"), expected_revision=expected)
    except ProfileRevisionConflict as error:
        raise HTTPException(412, str(error)) from error
    except SourceConflict as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@router.get("/jobs/{job_id}", response_model=JobStatus)
def get_job(job_id: int, request: Request):
    with request.app.state.db.transaction(write=False) as connection:
        job = connection.execute(
            f"SELECT {JOB_COLUMNS} FROM jev_api.row_jobs WHERE job_id = %s", (job_id,)
        ).fetchone()
        if job is None:
            raise HTTPException(404, "정규화 작업을 찾을 수 없습니다.")
        return dict(job)


@router.post("/jobs/{job_id}/retry", status_code=status.HTTP_202_ACCEPTED, response_model=JobStatus)
def retry_job(job_id: int, request: Request):
    with request.app.state.db.transaction() as connection:
        updated = connection.execute(
            """UPDATE jev_api.row_jobs SET status = 'queued', error = NULL
               WHERE job_id = %s AND status = 'failed'
                 AND EXISTS (SELECT 1 FROM jev_api.source_rows
                             WHERE row_id = jev_api.row_jobs.row_id
                               AND revision = jev_api.row_jobs.revision
                               AND active = TRUE)""",
            (job_id,),
        )
        job = connection.execute(
            f"SELECT {JOB_COLUMNS} FROM jev_api.row_jobs WHERE job_id = %s", (job_id,)
        ).fetchone()
        if job is None:
            raise HTTPException(404, "정규화 작업을 찾을 수 없습니다.")
        if updated.rowcount != 1:
            raise HTTPException(409, "실패한 최신 원천 행의 작업만 다시 실행할 수 있습니다.")
        return dict(job)


@router.get("/rows/{row_id}")
def get_row(row_id: str, request: Request):
    with request.app.state.db.transaction(write=False) as connection:
        row = connection.execute(
            """SELECT row.row_id, row.revision, job.job_id, job.status, result.result,
                      EXISTS(SELECT 1 FROM jev_api.review_tasks AS review
                             WHERE review.row_id = row.row_id AND review.revision = row.revision
                               AND review.status = 'changes_requested') AS changes_requested
               FROM jev_api.source_rows AS row
               JOIN jev_api.row_jobs AS job USING (row_id, revision)
               LEFT JOIN jev_api.row_results AS result USING (row_id, revision)
               WHERE row.row_id = %s AND row.active = TRUE""",
            (row_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "현재 원천 이력을 찾을 수 없습니다.")
        result = decode(row["result"]) if row["result"] is not None else None
        if row["changes_requested"]:
            approval_status = "changes_requested"
        elif result is None:
            approval_status = "awaiting_result"
        else:
            approval_status = "approved" if is_approved(result) else "needs_review"
        return {"row_id": row["row_id"], "revision": row["revision"], "job_id": row["job_id"],
                "status": row["status"], "approval_status": approval_status, "result": result}


@router.get("/rows/{row_id}/evidence/{source_revision}")
def get_approved_evidence(row_id: str, source_revision: int, request: Request):
    evidence = get_evidence(request.app.state.db, row_id, source_revision)
    if evidence is None:
        raise HTTPException(404, "해당 버전으로 승인된 원천 근거를 찾을 수 없습니다.")
    return evidence


@router.get("/people/{person_id}/participations")
def get_participations(person_id: str, request: Request):
    return {"person_id": person_id,
            "participations": list_participations(request.app.state.db, person_id)}


@router.get("/dictionary")
def list_dictionary_rules(request: Request, kind: str | None = None, status: str | None = None,
                          include_base: bool = False):
    """RDS dictionary.rule_version의 최신 별칭 규칙. include_base=true면 baseline도 함께 반환한다."""
    with request.app.state.db.transaction(write=False) as connection:
        sql = LATEST_RULES_SQL
        params = []
        if not include_base:
            sql += " AND v.origin <> 'baseline'"
        if kind is not None:
            sql += " AND v.entity_type = %s"
            params.append(kind)
        if status is not None:
            sql += " AND v.status = %s"
            params.append(status)
        sql += " ORDER BY v.created_at, v.alias_key"
        rows = connection.execute(sql, params).fetchall()
    result = []
    for row in rows:
        cond = row["conditions"] if isinstance(row["conditions"], dict) else {}
        meta = cond.get("meta") if isinstance(cond.get("meta"), dict) else {}
        result.append({
            "rule_id": str(row["rule_id"]),
            "kind": row["kind"],
            "alias_key": row["alias_key"],
            "alias_text": row["alias_text"],
            "item_id": row["item_id"],
            "origin": row["origin"],
            "status": row["status"],
            "row_id": meta.get("row_id"),
            "task_id": meta.get("task_id"),
            "actor": meta.get("actor"),
            "reason": row["block_reason"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        })
    return {"rules": result}


@router.post("/s3/scan")
def trigger_s3_scan(request: Request, limit: Optional[int] = Query(default=None, ge=1, le=500)):
    """설정된 S3 원천 접두사(기본 n_data/n_raw/)를 즉시 스캔해 신규·ETag 변경 프로필을 접수한다."""
    from contextlib import closing

    from app.s3_source import make_s3_client, s3_scan_config, scan_s3_prefix

    cfg = s3_scan_config()
    if not cfg["bucket"]:
        raise HTTPException(503, "S3 스캔 버킷이 설정되지 않았습니다.")
    with closing(make_s3_client()) as s3:
        return scan_s3_prefix(request.app.state.db, s3, bucket=cfg["bucket"], prefix=cfg["prefix"], limit=limit)


@router.post("/profile-summaries/backfill")
def trigger_profile_summary_backfill(
    request: Request,
    force: bool = Query(default=False, description="true면 이미 요약이 있는 사람도 다시 요약 대기열에 넣는다"),
):
    """기존 RDS identity.person 전체의 비정규화 프로필을 final.person_profile에 동기화하고 AI 요약 대기열에 등록한다."""
    if not final_sync_enabled():
        raise HTTPException(409, "확정 RDS 동기화가 비활성화되어 프로필 백필을 실행할 수 없습니다.")

    from app.services.profile_summary import backfill_person_profiles

    return backfill_person_profiles(request.app.state.db, force_resummarize=force)
