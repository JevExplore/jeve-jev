"""DB에 저장된 작업을 처리한다. API 서버와 별도 프로세스로 실행한다."""

import argparse
import logging
import math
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
from app.services.master_refresh import MasterRefresher, enqueue_master_refresh_jobs, master_generation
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


def finish_job(db, job, *, result=None, error=None, resources=None, generation=None):
    """결과 저장, 검토 카드, 참여 재계산. resources가 있으면 Jev 0.95 이상 표기를 RDS 사전에 등록한다.

    generation은 판정에 쓴 마스터의 고객사, 기술 추가 건수. 고객사나 기술이 User2 대기로 가는데 그 사이 마스터가
    추가됐으면 저장하지 않고 작업을 큐로 돌려 'stale'을 돌려준다. 마스터 추가 재판정이 이 행을 못 보고 끝나 이전
    마스터로 User2 대기가 생기는 것을 막는다 (#80)
    """
    with db.transaction() as connection:
        if result is not None and generation is not None and any(
            result["branches"][branch]["issues"] for branch in ("client_project", "tech") if branch in result["branches"]
        ) and master_generation(connection) != generation:
            connection.execute(
                """UPDATE jev_api.row_jobs SET status = 'queued', lease_token = NULL, lease_until = NULL
                   WHERE job_id = %s AND status = 'running' AND lease_token = %s""",
                (job["job_id"], job["lease_token"]),
            )
            return "stale"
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


def process_next(db, resources, ask_jev, as_of, *, strict_period=False, generation=None):
    """작업 하나. 사전은 RDS dictionary.rule_version 최신 상태를 반영해 쓴다.

    마스터가 바뀌어 저장하지 않고 큐로 돌렸으면 'stale' (워커는 마스터를 바로 다시 읽는다)"""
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
        if finish_job(db, job, result=result, resources=resources, generation=generation) == "stale":
            return "stale"
    return True


# 관리자가 화면에서 마스터를 추가하면 server가 master.change_log에 applied로 남긴다 (jeve-server#150).
# 직접 넣은 행도 알아채도록 마스터 테이블 행 수도 같이 본다
MASTER_SIGNATURE_SQL = """
SELECT (SELECT count(*) FROM master.change_log WHERE status = 'applied') AS changes,
       (SELECT count(*) FROM master.change_log
         WHERE status = 'applied' AND change = 'create' AND entity IN ('client', 'tech')) AS generation,
       (SELECT max(changed_at) FROM master.change_log WHERE status = 'applied') AS last_change,
       (SELECT count(*) FROM master.domain) AS domains,
       (SELECT count(*) FROM master.client) AS clients,
       (SELECT count(*) FROM master.program) AS programs,
       (SELECT count(*) FROM master.project) AS projects,
       (SELECT count(*) FROM master.tech) AS techs,
       (SELECT count(*) FROM master.role) AS roles
"""


def master_signature(db):
    with db.transaction(write=False) as connection:
        # 잠금 등으로 오래 막히면 작업 처리까지 멈추니 짧게 끊고, 실패로 보고 이전 마스터로 계속 처리
        connection.execute("SET LOCAL statement_timeout = '2s'")
        row = connection.execute(MASTER_SIGNATURE_SQL).fetchone()
    return tuple(row[key] for key in ("changes", "generation", "last_change", "domains", "clients", "programs",
                                      "projects", "techs", "roles"))


DEFAULT_MASTER_CHECK_SECONDS = 10.0


def master_check_interval():
    """JEVE_MASTER_CHECK_SECONDS. 비었거나 숫자가 아니거나 0 이하, 무한대면 기본 10초"""
    text = os.getenv("JEVE_MASTER_CHECK_SECONDS", "").strip()
    if not text:
        return DEFAULT_MASTER_CHECK_SECONDS
    try:
        value = float(text)
    except ValueError:
        value = None
    if value is None or not math.isfinite(value) or value <= 0:
        LOGGER.warning("JEVE_MASTER_CHECK_SECONDS=%r는 쓸 수 없어 기본 %s초로 확인", text, DEFAULT_MASTER_CHECK_SECONDS)
        return DEFAULT_MASTER_CHECK_SECONDS
    return value


class WorkerResources:
    """워커가 쓰는 마스터와 사전. 마스터가 바뀌면 다시 읽는다 (#76).

    확인은 interval초에 한 번만 한다 (마스터 전체를 다시 읽는 건 바뀌었을 때만).
    이미 검토로 간 행은 고객사, 기술 마스터 추가 때만 그 갈래 카드를 다시 판정한다 (#80, app/services/master_refresh.py).
    카드 답변 API는 요청마다 마스터를 새로 읽어서 새 마스터를 바로 고를 수 있다
    """

    def __init__(self, db, *, interval=None, clock=time.monotonic):
        self.db, self.clock = db, clock
        self.interval = master_check_interval() if interval is None else interval
        try:
            self.signature = master_signature(db)   # 읽는 도중 바뀐 것도 다음 확인에서 잡히도록 먼저 본다
        except Exception:
            # 확인만 실패하면 마스터는 읽고 시작한다. 다음 확인이 되는 순간 한 번 다시 읽는다
            LOGGER.exception("처음 마스터 변경 확인 실패. 마스터를 읽고 시작해 다음 주기에 다시 확인")
            self.signature = None
        # 읽은 마스터의 고객사, 기술 추가 건수 (finish_job이 저장 직전에 비교). 확인이 안 되면 None이라 비교하지 않는다
        self.generation = self.signature[1] if self.signature else None
        self.resources = load_resources_from_rds(db)
        self.next_check = clock() + self.interval

    def get(self):
        if self.clock() < self.next_check:
            return self.resources
        self.next_check = self.clock() + self.interval
        try:
            signature = master_signature(self.db)
            if signature != self.signature:
                self.resources = load_resources_from_rds(self.db)
                LOGGER.info("마스터가 바뀌어 다시 읽음 (applied 변경 %s건)", signature[0])
                self.signature = signature
            self.generation = signature[1]
        except Exception:
            LOGGER.exception("마스터 변경 확인 실패. 이전 마스터로 계속 처리")
            self.generation = None   # 확인이 안 되면 저장 직전 비교도 하지 않는다 (같은 행을 계속 다시 돌지 않게)
        return self.resources

    def check_now(self):
        """다음 get()에서 바로 마스터 변경을 확인한다"""
        self.next_check = self.clock()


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
    resources = WorkerResources(db)
    ask_jev = quiet_dry_run if dry_run else jev_client_from_env()
    scan_cfg = s3_scan_config()
    scan_enabled = (not dry_run) and scan_cfg["enabled"] and bool(scan_cfg["bucket"])
    s3_client = make_s3_client() if scan_enabled else None
    failed_versions = {}
    next_scan_at = 0.0
    next_master_enqueue_at = 0.0
    refresher = MasterRefresher(db, ask_jev, as_of, strict_period=strict_period, on_progress=touch_heartbeat)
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
            # dry-run은 Jev 답이 모두 판단 불가라 작업만 소진하니 마스터 추가 재판정을 하지 않는다
            if not dry_run and time.monotonic() >= next_master_enqueue_at:
                try:
                    enqueue_master_refresh_jobs(db)
                except Exception:
                    LOGGER.exception("마스터 추가 재판정 작업 만들기 실패")
                next_master_enqueue_at = time.monotonic() + resources.interval
            if process_next_refresh_job(db):
                continue
            # 새 행 판정을 먼저 하고, User2 대기 다시 판정은 몇 장씩 끼워서 돈다
            current = resources.get()
            outcome = process_next(db, current, ask_jev, as_of, strict_period=strict_period,
                                   generation=resources.generation)
            if outcome == "stale":
                resources.check_now()
            if not dry_run and refresher.step():
                continue
            if outcome:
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
