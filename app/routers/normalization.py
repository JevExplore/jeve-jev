"""원천 프로필 접수, 작업 상태와 확정 결과 조회."""

from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Query, Request, status

from jev_loop.participation import is_approved

from app.db import decode
from app.schemas import IngestResult, JobStatus, ProfileSnapshot
from app.services.normalization import ProfileRevisionConflict, SourceConflict, ingest_profile
from app.services.publication import get_evidence, list_batches, list_events, list_participations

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
            f"SELECT {JOB_COLUMNS} FROM row_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        if job is None:
            raise HTTPException(404, "정규화 작업을 찾을 수 없습니다.")
        return dict(job)


@router.post("/jobs/{job_id}/retry", status_code=status.HTTP_202_ACCEPTED, response_model=JobStatus)
def retry_job(job_id: int, request: Request):
    with request.app.state.db.transaction() as connection:
        updated = connection.execute(
            """UPDATE row_jobs SET status = 'queued', error = NULL
               WHERE job_id = ? AND status = 'failed'
                 AND EXISTS (SELECT 1 FROM source_rows
                             WHERE row_id = row_jobs.row_id AND revision = row_jobs.revision AND active = 1)""",
            (job_id,),
        )
        job = connection.execute(f"SELECT {JOB_COLUMNS} FROM row_jobs WHERE job_id = ?", (job_id,)).fetchone()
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
                      EXISTS(SELECT 1 FROM review_tasks AS review
                             WHERE review.row_id = row.row_id AND review.revision = row.revision
                               AND review.status = 'changes_requested') AS changes_requested
               FROM source_rows AS row
               JOIN row_jobs AS job USING (row_id, revision)
               LEFT JOIN row_results AS result USING (row_id, revision)
               WHERE row.row_id = ? AND row.active = 1""",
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


@router.get("/outbox")
def get_outbox(request: Request, after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    events = list_events(request.app.state.db, after, limit)
    return {"events": events, "next_after": events[-1]["event_id"] if events else after}


@router.get("/outbox/batches")
def get_outbox_batches(request: Request, after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200)):
    return list_batches(request.app.state.db, after, limit)


@router.get("/dictionary")
def list_dictionary_rules(request: Request, kind: str | None = None, status: str | None = None,
                          include_base: bool = False):
    """운영 중 사전에 더하거나 막은 표기 (시작 사전 n_data/dictionary 0.4.0 위에 얹힌 것).

    include_base=true면 시작 사전 0.4.0의 확정 표기도 origin 'baseline'으로 같이 준다 (#38).
    """
    base = []
    if include_base:
        resources = request.app.state.get_resources()
        for name, branch in (("client", "client_project"), ("tech", "tech"), ("role", "role")):
            if kind in (None, name) and status in (None, "active"):
                base += [{"rule_id": None, "kind": name, "alias_key": key, "item_id": item_id, "origin": "baseline",
                          "status": "active", "row_id": None, "task_id": None, "actor": None, "reason": None,
                          "created_at": None}
                         for key, item_id in sorted((resources[branch]["dictionary"] or {}).items())]
    with request.app.state.db.transaction(write=False) as connection:
        rules = connection.execute(
            """SELECT rule_id, kind, alias_key, item_id, origin, status, row_id, task_id, actor, reason, created_at
               FROM dictionary_rules WHERE (? IS NULL OR kind = ?) AND (? IS NULL OR status = ?)
               ORDER BY rule_id""",
            (kind, kind, status, status),
        ).fetchall()
    return {"rules": base + [dict(rule) for rule in rules]}
