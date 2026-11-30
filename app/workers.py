"""DB에 저장된 작업을 처리한다. API 서버와 별도 프로세스로 실행한다."""

import argparse
import logging
import os
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from jev_loop import prompts
from jev_loop.data import load_env
from jev_loop.growth import jev_entries
from jev_loop.jev_client import jev_client_from_env
from jev_loop.participation import is_approved
from jev_loop.project_row import as_of_date, load_resources, normalize_project_row
from jev_loop.run import quiet_dry_run

from app.db import Database, decode, encode, register_alias, with_rules
from app.services.publication import rebuild_participations

LOGGER = logging.getLogger(__name__)
OUTPUT_DIR = Path(__file__).resolve().parents[1] / "output"


def api_mode(*, dry_run=False):
    mode = os.getenv("JEVE_API_MODE", "live")
    if mode not in ("live", "demo"):
        raise ValueError("JEVE_API_MODE는 live 또는 demo여야 합니다.")
    return "demo" if dry_run else mode


def database_from_env(mode=None):
    mode = mode or api_mode()
    live_path = Path(os.getenv("JEVE_API_DB") or OUTPUT_DIR / "fastapi.sqlite3").expanduser()
    demo_path = Path(os.getenv("JEVE_API_DEMO_DB") or OUTPUT_DIR / "fastapi-demo.sqlite3").expanduser()
    if live_path.resolve() == demo_path.resolve():
        raise ValueError("JEVE_API_DB와 JEVE_API_DEMO_DB에는 서로 다른 파일을 지정하세요.")
    return Database(demo_path if mode == "demo" else live_path)


def claim_job(db, lease_seconds=1800):
    now, token = time.time(), uuid4().hex
    with db.transaction() as connection:
        job = connection.execute(
            """SELECT job.job_id, job.row_id, job.revision, source.person_id, source.raw, source.context
               FROM row_jobs AS job
               JOIN source_rows AS source ON source.row_id = job.row_id AND source.revision = job.revision
               WHERE source.active = 1 AND
                   (job.status = 'queued' OR (job.status = 'running' AND job.lease_until <= ?))
                 AND NOT EXISTS (
                     SELECT 1 FROM row_jobs AS peer
                     JOIN source_rows AS current ON current.row_id = peer.row_id AND current.revision = peer.revision
                     WHERE current.person_id = source.person_id AND current.active = 1
                       AND peer.status = 'running' AND peer.lease_until > ?
                 )
               ORDER BY job.job_id LIMIT 1""",
            (now, now),
        ).fetchone()
        if job is None:
            return None
        connection.execute(
            """UPDATE row_jobs SET status = 'running', lease_token = ?, lease_until = ?
               WHERE job_id = ?""",
            (token, now + lease_seconds, job["job_id"]),
        )
        return dict(job, lease_token=token)


def finish_job(db, job, *, result=None, error=None, resources=None):
    """결과 저장, 검토 카드, 참여 재계산. resources가 있으면 Jev 0.95 이상 표기를 사전에 등록한다."""
    with db.transaction() as connection:
        update = connection.execute(
            """UPDATE row_jobs SET status = ?, error = ?, lease_token = NULL, lease_until = NULL
               WHERE job_id = ? AND status = 'running' AND lease_token = ?
                 AND EXISTS (SELECT 1 FROM source_rows
                             WHERE row_id = row_jobs.row_id AND revision = row_jobs.revision AND active = 1)""",
            ("failed" if error else "completed", error, job["job_id"], job["lease_token"]),
        )
        if update.rowcount != 1 or error:
            return
        connection.execute(
            "INSERT INTO row_results (row_id, revision, person_id, result, created_at) VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)",
            (job["row_id"], job["revision"], job["person_id"], encode(result)),
        )
        connection.executemany(
            """INSERT INTO review_tasks (row_id, revision, branch, status, created_at)
               VALUES (?, ?, ?, 'open', CURRENT_TIMESTAMP)""",
            ((job["row_id"], job["revision"], branch) for branch, value in result["branches"].items()
             if value["issues"]),
        )
        if resources is not None:
            for kind, text, item_id in jev_entries(result):
                register_alias(connection, resources, kind, text, item_id, "jev", row_id=job["row_id"])
        if is_approved(result):
            rebuild_participations(connection, job["person_id"])


def process_next(db, resources, ask_jev, as_of, *, strict_period=False):
    """작업 하나. 사전은 시작 사전(resources) 위에 운영 중 등록을 얹어 쓴다 (채택 파이프라인).

    strict_period=True면 참여 기간을 품는 계약이 없을 때 그 고객사 전체로 넓히지 않는다 (PROJECT_PERIOD_CONFLICT).
    채택 파이프라인 결과(README)는 넓히는 쪽(False)으로 냈다.
    """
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
    resources = load_resources()
    ask_jev = quiet_dry_run if dry_run else jev_client_from_env()
    while True:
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
        db = database_from_env(mode)
    except ValueError as error:
        parser.error(str(error))
    db.initialize()
    LOGGER.info("모드 %s, DB %s", mode, db.path)
    if args.sqs:
        run_sqs(db, once=args.once)
    else:
        prompts.set_language(args.lang)
        LOGGER.info("Jev 프롬프트 %s / %s", prompts.field_version(), prompts.client_project_version())
        run_normalizer(db, dry_run=mode == "demo", once=args.once, strict_period=args.strict_period)


if __name__ == "__main__":
    main()
