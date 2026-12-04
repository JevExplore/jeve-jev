"""DB에 저장된 작업을 처리한다. API 서버와 별도 프로세스로 실행한다."""

import argparse
import logging
import os
import time
from contextlib import closing
from uuid import uuid4

from jev_loop import prompts
from jev_loop.data import load_env, parse_period
from jev_loop.field_pipeline import DEFAULT_THRESHOLD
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


# 기준 연도 이하 행은 데이터 관리자가 교정한 것으로 보고, Jev 확신도가 이 값 이상이면 사람 검토 없이 확정한다.
# 0.7은 DESIGN.md의 하한. 사전 별칭 등록(growth.REGISTER 0.95)은 따로라서 이 값으로 확정한 후보는 사전에 안 올라간다.
BASELINE_THRESHOLD = 0.7


def baseline_threshold(connection, raw):
    """시작일이 dictionary.catalog.baseline_cutoff 이하인 행이면 낮춘 확신도 기준, 아니면 None(기본 기준).

    work.career.load_phase(rds_sync.sync_work_career)와 같은 값·같은 비교를 쓴다.
    기간 형식이 안 맞거나 개월 수만 있는 행은 연도를 알 수 없어 기본 기준을 그대로 쓴다.
    """
    period = parse_period(raw.get("period"))
    if period is None:
        return None
    catalog = connection.execute(
        "SELECT baseline_cutoff FROM dictionary.catalog WHERE catalog_id = 1"
    ).fetchone()
    cutoff = catalog["baseline_cutoff"] if catalog else None
    if cutoff is None or period[0] > cutoff.strftime("%Y%m%d"):
        return None
    return BASELINE_THRESHOLD


def process_next(db, resources, ask_jev, as_of, *, strict_period=False):
    """작업 하나. 사전은 RDS dictionary.rule_version 최신 상태를 반영해 쓴다."""
    job = claim_job(db)
    if job is None:
        return False
    raw = decode(job["raw"])
    with db.transaction(write=False) as connection:
        effective = with_rules(connection, resources)
        baseline = baseline_threshold(connection, raw)
    try:
        result = normalize_project_row(
            raw, decode(job["context"]), effective, ask_jev,
            threshold=baseline or DEFAULT_THRESHOLD,
            as_of=as_of, strict_project_period=strict_period,
        )
        if baseline:
            result["baseline"] = {"threshold": baseline}
    except Exception as error:
        LOGGER.exception("정규화 작업 %s 실패", job["job_id"])
        finish_job(db, job, error=type(error).__name__)
    else:
        finish_job(db, job, result=result, resources=resources)
    return True


HEARTBEAT_PATH = os.getenv("JEVE_WORKER_HEARTBEAT", "/tmp/jeve-worker-heartbeat")


def touch_heartbeat(path=None):
    """루프가 돌 때마다 파일 시각을 갱신. k8s livenessProbe가 이 시각이 오래되면 컨테이너를 재시작함"""
    try:
        with open(path or HEARTBEAT_PATH, "a"):
            os.utime(path or HEARTBEAT_PATH, None)
    except OSError:
        LOGGER.warning("워커 heartbeat 파일 갱신 실패", exc_info=False)


def run_normalizer(db, *, dry_run, once, strict_period=False):
    from app.s3_source import make_s3_client, s3_scan_config, scan_s3_prefix

    touch_heartbeat()
    as_of = as_of_date()
    resources = load_resources_from_rds(db)
    ask_jev = quiet_dry_run if dry_run else jev_client_from_env()
    scan_cfg = s3_scan_config()
    scan_enabled = (not dry_run) and scan_cfg["enabled"] and bool(scan_cfg["bucket"])
    s3_client = make_s3_client() if scan_enabled else None
    failed_versions = {}
    next_scan_at = 0.0
    if scan_enabled:
        LOGGER.info(
            "S3 원천 자동 스캔 활성화: s3://%s/%s (주기 %d초)",
            scan_cfg["bucket"], scan_cfg["prefix"], scan_cfg["interval_seconds"],
        )
    try:
        while True:
            touch_heartbeat()
            if s3_client is not None and time.monotonic() >= next_scan_at:
                try:
                    summary = scan_s3_prefix(
                        db, s3_client, bucket=scan_cfg["bucket"], prefix=scan_cfg["prefix"],
                        failed_versions=failed_versions,
                    )
                    if summary["changed_profiles"] or summary["unchanged_profiles"] or summary["errors"]:
                        LOGGER.info(
                            "S3 스캔 완료: scanned=%d changed=%d unchanged=%d skipped=%d queued=%d errors=%d",
                            summary["scanned"], summary["changed_profiles"], summary["unchanged_profiles"],
                            summary["skipped"], summary["queued_jobs"], len(summary["errors"]),
                        )
                except Exception:
                    LOGGER.exception("S3 원천 자동 스캔 실패")
                next_scan_at = time.monotonic() + scan_cfg["interval_seconds"]
            if process_next_refresh_job(db):
                continue
            if process_next(db, resources, ask_jev, as_of, strict_period=strict_period):
                continue
            if once:
                return
            time.sleep(1)
    finally:
        if s3_client is not None:
            s3_client.close()


def run_s3_scan(db, *, once):
    from app.s3_source import make_s3_client, s3_scan_config, scan_s3_prefix

    cfg = s3_scan_config()
    if not cfg["bucket"]:
        raise RuntimeError("S3 스캔 버킷(S3_BUCKET / JEVE_S3_SCAN_BUCKET / JEVE_RAW_BUCKET)이 설정되지 않았습니다.")
    failed_versions = {}
    with closing(make_s3_client()) as s3:
        while True:
            summary = scan_s3_prefix(
                db, s3, bucket=cfg["bucket"], prefix=cfg["prefix"], failed_versions=failed_versions,
            )
            LOGGER.info(
                "S3 스캔 완료: scanned=%d changed=%d unchanged=%d skipped=%d queued=%d errors=%d",
                summary["scanned"], summary["changed_profiles"], summary["unchanged_profiles"],
                summary["skipped"], summary["queued_jobs"], len(summary["errors"]),
            )
            if once:
                return
            time.sleep(cfg["interval_seconds"])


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
    modes.add_argument("--scan-s3", action="store_true", help="S3 원천 접두사를 직접 스캔해 변경 프로필 접수")
    parser.add_argument("--lang", choices=("en", "ko"), default="en", help="Jev 지시문 언어")
    parser.add_argument("--once", action="store_true", help="현재 작업을 처리하고 종료 (SQS·S3 스캔은 1회 조회)")
    parser.add_argument("--strict-period", action="store_true",
                        help="참여 기간을 품는 계약이 없으면 고객사 전체로 넓히지 않음 (PROJECT_PERIOD_CONFLICT)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    load_env()
    try:
        mode = api_mode(dry_run=args.dry_run)
        if (args.sqs or args.scan_s3) and mode == "demo":
            raise ValueError("실제 S3 원천 워커는 JEVE_API_MODE=live에서 실행하세요.")
        db = database_from_env(mode, max_size=2)
    except ValueError as error:
        parser.error(str(error))
    db.initialize()
    LOGGER.info("모드 %s, RDS %s", mode, db.path)
    try:
        if args.sqs:
            run_sqs(db, once=args.once)
        elif args.scan_s3:
            run_s3_scan(db, once=args.once)
        else:
            prompts.set_language(args.lang)
            LOGGER.info("Jev 프롬프트 %s / %s", prompts.field_version(), prompts.client_project_version())
            run_normalizer(db, dry_run=mode == "demo", once=args.once, strict_period=args.strict_period)
    finally:
        db.close()


if __name__ == "__main__":
    main()
