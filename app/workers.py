"""DB에 저장된 작업을 처리한다. API 서버와 별도 프로세스로 실행한다."""

import argparse
import logging
import os
import time
from contextlib import closing
from uuid import uuid4

from jev_loop import prompts
from jev_loop.data import load_env
from jev_loop.growth import jev_entries
from jev_loop.jev_client import jev_client_from_env
from jev_loop.participation import is_approved
from jev_loop.project_row import as_of_date, normalize_project_row
from jev_loop.run import quiet_dry_run

from app.db import Database, decode, dsn_from_env, encode, register_alias, with_rules
from app.rds_resources import load_resources_from_rds
from app.services.publication import rebuild_participations
from app.services.rds_sync import sync_work_career
from app.services.refresh import process_next_refresh_job

LOGGER = logging.getLogger(__name__)


def api_mode(*, dry_run=False):
    mode = os.getenv("JEVE_API_MODE", "live")
    if mode not in ("live", "demo"):
        raise ValueError("JEVE_API_MODE는 live 또는 demo여야 합니다.")
    return "demo" if dry_run else mode


def database_from_env(mode=None, *, max_size=4):
    api_mode() if mode is None else mode
    return Database(dsn_from_env(), min_size=1, max_size=max_size)


def claim_job(db, lease_seconds=1800):
    now, token = time.time(), uuid4().hex
    with db.transaction() as connection:
        job = connection.execute(
            """SELECT job.job_id, job.row_id, job.revision, source.person_id, source.raw, source.context
               FROM jev_api.row_jobs AS job
               JOIN jev_api.source_rows AS source ON source.row_id = job.row_id AND source.revision = job.revision
               WHERE source.active = TRUE AND
                   (job.status = 'queued' OR (job.status = 'running' AND job.lease_until <= %s))
                 AND NOT EXISTS (
                     SELECT 1 FROM jev_api.row_jobs AS peer
                     JOIN jev_api.source_rows AS current ON current.row_id = peer.row_id AND current.revision = peer.revision
                     WHERE current.person_id = source.person_id AND current.active = TRUE
                       AND peer.status = 'running' AND peer.lease_until > %s
                 )
               ORDER BY job.job_id
               FOR UPDATE OF job SKIP LOCKED
               LIMIT 1""",
            (now, now),
        ).fetchone()
        if job is None:
            return None
        connection.execute(
            """UPDATE jev_api.row_jobs SET status = 'running', lease_token = %s, lease_until = %s
               WHERE job_id = %s""",
            (token, now + lease_seconds, job["job_id"]),
        )
        return dict(job, lease_token=token)


def finish_job(db, job, *, result=None, error=None, resources=None):
    """결과 저장, 검토 카드, 참여 재계산. resources가 있으면 Jev 0.95 이상 표기를 RDS 사전에 등록한다."""
    with db.transaction() as connection:
        update = connection.execute(
            """UPDATE jev_api.row_jobs SET status = %s, error = %s, lease_token = NULL, lease_until = NULL
               WHERE job_id = %s AND status = 'running' AND lease_token = %s
                 AND EXISTS (SELECT 1 FROM jev_api.source_rows
                             WHERE row_id = jev_api.row_jobs.row_id
                               AND revision = jev_api.row_jobs.revision
                               AND active = TRUE)""",
            ("failed" if error else "completed", error, job["job_id"], job["lease_token"]),
        )
        if update.rowcount != 1:
            return
        if error:
            connection.execute(
                """UPDATE ops.refresh_target
                      SET status = 'failed'
                    WHERE row_id = %s
                      AND expected_source_revision < %s
                      AND status = 'queued'""",
                (job["row_id"], job["revision"]),
            )
            return
        connection.execute(
            """INSERT INTO jev_api.row_results (row_id, revision, person_id, result, created_at)
               VALUES (%s, %s, %s, %s, now())""",
            (job["row_id"], job["revision"], job["person_id"], encode(result)),
        )
        has_issues = False
        for branch, value in result["branches"].items():
            if value["issues"]:
                has_issues = True
                connection.execute(
                    """INSERT INTO jev_api.review_tasks (row_id, revision, branch, status, created_at)
                       VALUES (%s, %s, %s, 'open', now())""",
                    (job["row_id"], job["revision"], branch),
                )
        sync_work_career(
            connection,
            row_id=job["row_id"],
            revision=job["revision"],
            result=result,
            review_status="pending" if has_issues else "auto",
        )
        if resources is not None:
            for kind, text, item_id in sorted(jev_entries(result)):
                register_alias(connection, resources, kind, text, item_id, "jev", row_id=job["row_id"])
        if is_approved(result):
            rebuild_participations(connection, job["person_id"])
        connection.execute(
            """UPDATE ops.refresh_target
                  SET status = 'done'
                WHERE row_id = %s
                  AND expected_source_revision < %s
                  AND status = 'queued'""",
            (job["row_id"], job["revision"]),
        )


def process_next(db, resources, ask_jev, as_of, *, strict_period=False):
    """작업 하나. 사전은 RDS dictionary.rule_version 최신 상태를 반영해 쓴다."""
    job = claim_job(db)
    if job is None:
        return False
    with db.transaction(write=False) as connection:
        effective = with_rules(connection, resources)
    try:
        result = normalize_project_row(
            decode(job["raw"]), decode(job["context"]), effective, ask_jev,
            as_of=as_of, strict_project_period=strict_period,
        )
    except Exception as error:
        LOGGER.exception("정규화 작업 %s 실패", job["job_id"])
        finish_job(db, job, error=type(error).__name__)
    else:
        finish_job(db, job, result=result, resources=resources)
    return True


def run_normalizer(db, *, dry_run, once, strict_period=False):
    as_of = as_of_date()
    resources = load_resources_from_rds(db)
    ask_jev = quiet_dry_run if dry_run else jev_client_from_env()
    while True:
        if process_next_refresh_job(db):
            continue
        if process_next(db, resources, ask_jev, as_of, strict_period=strict_period):
            continue
        if once:
            return
        time.sleep(1)


def run_sqs(db, *, once):
    import boto3

    from app.s3_source import poll_sqs

    queue_url = os.environ["JEVE_SQS_URL"]
    bucket = os.environ["JEVE_RAW_BUCKET"]
    prefix = os.getenv("JEVE_RAW_PREFIX", "")
    with closing(boto3.client("s3")) as s3, closing(boto3.client("sqs")) as sqs:
        while True:
            poll_sqs(db, s3, sqs, queue_url, bucket=bucket, prefix=prefix, wait_seconds=0 if once else 20)
            if once:
                return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="Jev 호출 없이 정규화")
    modes.add_argument("--sqs", action="store_true", help="SQS에서 S3 원천 변경을 받아 작업 등록")
    parser.add_argument("--lang", choices=("en", "ko"), default="en", help="Jev 지시문 언어")
    parser.add_argument("--once", action="store_true", help="현재 작업을 처리하고 종료 (SQS는 1회 조회)")
    parser.add_argument("--strict-period", action="store_true",
                        help="참여 기간을 품는 계약이 없으면 고객사 전체로 넓히지 않음 (PROJECT_PERIOD_CONFLICT)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    load_env()
    try:
        mode = api_mode(dry_run=args.dry_run)
        if args.sqs and mode == "demo":
            raise ValueError("실제 SQS 원천 워커는 JEVE_API_MODE=live에서 실행하세요.")
        db = database_from_env(mode, max_size=2)
    except ValueError as error:
        parser.error(str(error))
    db.initialize()
    LOGGER.info("모드 %s, RDS %s", mode, db.path)
    try:
        if args.sqs:
            run_sqs(db, once=args.once)
        else:
            prompts.set_language(args.lang)
            LOGGER.info("Jev 프롬프트 %s / %s", prompts.field_version(), prompts.client_project_version())
            run_normalizer(db, dry_run=mode == "demo", once=args.once, strict_period=args.strict_period)
    finally:
        db.close()


if __name__ == "__main__":
    main()
