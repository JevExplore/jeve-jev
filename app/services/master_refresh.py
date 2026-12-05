"""고객사, 기술 마스터가 추가되면 그 갈래의 열린 카드를 다시 판정한다 (#80).

- 관리자 마스터 추가(master.change_log applied, create, client 또는 tech)마다 ops.refresh_job(MASTER_CHANGE)을 하나 만든다
- 작업 하나를 잡으면 같은 종류의 밀린 작업을 함께 잡아 열린 카드를 한 번만 돈다
- 그 갈래만 새 마스터로 다시 판정한다. 행 revision, 다른 갈래, 이미 확정된 칸은 그대로 둔다
- 확정되면 카드를 닫고(resolved) decision_log에 master_refresh로 남긴다. 여전히 애매하면 카드를 건드리지 않는다
  (User2가 보던 카드가 바뀌지 않게. 새 마스터는 '목록에 없음'에서 고를 수 있다)
- 프로젝트, 역할 마스터 추가는 대상이 아니다
"""

import logging
import time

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
LEASE_TOUCH_SECONDS = 60
DEFAULT_SLICE_CARDS = 20

# 워커가 쓰는 마스터에 고객사, 기술 추가가 몇 건 들어갔는지. 판정을 저장할 때 이 값이 바뀌었으면 다시 판정한다
MASTER_GENERATION_SQL = """SELECT count(*) AS generation FROM master.change_log
 WHERE status = 'applied' AND change = 'create' AND entity IN ('client', 'tech')"""

# 잡을 수 있는 작업: 대기 중이거나 임대가 끝난 것. 같은 종류를 다른 워커가 돌고 있으면 그 워커가 끝낸 뒤에
ACTIVE_JOB = """job.trigger_type = 'MASTER_CHANGE'
  AND (job.status = 'pending' OR (job.status = 'running' AND (job.lease_expires_at IS NULL OR job.lease_expires_at <= now())))
  AND NOT EXISTS (SELECT 1 FROM ops.refresh_job AS other
                    JOIN master.change_log AS other_log USING (change_id)
                   WHERE other.trigger_type = 'MASTER_CHANGE' AND other_log.entity = log.entity
                     AND other.status = 'running' AND other.lease_expires_at > clock_timestamp())"""


def master_generation(conn):
    return conn.execute(MASTER_GENERATION_SQL).fetchone()["generation"]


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
        # 워커가 여럿이면 같은 종류 작업을 나눠 잡아 같은 카드에 Jev를 두 번 부를 수 있어서 한 번에 하나씩 잡는다
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('master_refresh:claim'))")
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


class CardsFailed(RuntimeError):
    """카드 몇 장이 오류로 다시 판정되지 못함. 나머지를 다 돈 뒤 작업을 재시도로 돌린다"""


class LostJobs(RuntimeError):
    """임대가 끝나 다른 워커가 작업을 다시 잡음. 이 워커는 더 쓰지 않고 멈춘다"""


# 잡을 때 받은 시도 번호가 그대로이고 임대가 남은 작업만 이 워커 것이다
OWNED_JOBS = """SELECT job.job_id
  FROM ops.refresh_job AS job
  JOIN unnest(%s::uuid[], %s::int[]) AS claim(job_id, attempt)
    ON claim.job_id = job.job_id AND claim.attempt = job.attempt_count
 WHERE job.status = 'running' AND job.lease_expires_at > clock_timestamp()
 ORDER BY job.job_id"""


def _claim_args(jobs):
    return [job["job_id"] for job in jobs], [job["attempt_count"] for job in jobs]


def _check_owned(conn, jobs):
    """카드를 쓰는 트랜잭션 안에서 작업을 잠그고 아직 이 워커 것인지 본다"""
    owned = conn.execute(OWNED_JOBS + " FOR SHARE OF job", _claim_args(jobs)).fetchall()
    if len(owned) != len(jobs):
        raise LostJobs()


def _update_owned(conn, jobs, assignment, params=()):
    ids, attempts = _claim_args(jobs)
    return conn.execute(
        f"""UPDATE ops.refresh_job AS job SET {assignment}
              FROM unnest(%s::uuid[], %s::int[]) AS claim(job_id, attempt)
             WHERE claim.job_id = job.job_id AND claim.attempt = job.attempt_count AND job.status = 'running'""",
        (*params, ids, attempts),
    ).rowcount


def _extend_lease(db, jobs, lease_seconds):
    with db.transaction() as conn:
        _check_owned(conn, jobs)
        _update_owned(conn, jobs, "lease_expires_at = now() + make_interval(secs => %s)", (lease_seconds,))


def _open_cards(db, branch, after=0, limit=None):
    """task_id가 after보다 큰 User2 대기 카드 limit장. (카드, 마지막 task_id, 끝까지 봤는지)

    판정에서 검토 항목이 나온 카드만 돌린다. 관리자가 자동 확정된 칸을 확인하려고 연 카드(POST /reviews)는 뺀다
    """
    with db.transaction(write=False) as conn:
        cards = conn.execute(
            """SELECT tasks.task_id, tasks.row_id, tasks.revision, tasks.decision_revision,
                      source.person_id, source.raw, source.context, results.result
                 FROM jev_api.review_tasks AS tasks
                 JOIN jev_api.source_rows AS source USING (row_id, revision)
                 JOIN jev_api.row_results AS results USING (row_id, revision)
                WHERE tasks.branch = %s AND tasks.status = 'open' AND source.active = TRUE AND tasks.task_id > %s
                  AND NOT EXISTS (SELECT 1 FROM jev_api.review_tasks AS held
                                   WHERE held.row_id = tasks.row_id AND held.revision = tasks.revision
                                     AND held.status = 'changes_requested')
                ORDER BY tasks.task_id
                LIMIT %s""",
            (branch, after, limit),
        ).fetchall()
    last = cards[-1]["task_id"] if cards else after
    finished = limit is None or len(cards) < limit
    return [card for card in cards if decode(card["result"])["branches"][branch].get("issues")], last, finished


def _keeps_confirmed(branch, previous_card, new_card):
    """이미 확정돼 있던 코드는 다시 판정해도 그대로여야 한다. 아니면 None(카드를 그대로 둠), 맞으면 넣을 갈래"""
    if branch == "tech":
        previous = {item["id"]: item for item in previous_card.get("confirmed") or []}
        if not previous.keys() <= {item["id"] for item in new_card["confirmed"]}:
            return None
        return dict(new_card, confirmed=[previous.get(item["id"], item) for item in new_card["confirmed"]])
    if previous_card.get("client_id") not in (None, new_card.get("client_id")):
        return None
    return new_card


def _close_card(db, card, branch, new_card, resources, change_ids, jobs):
    """다시 판정해 확정된 갈래를 결과에 넣고 카드를 닫는다. 'resolved', 'kept'(확정 코드와 어긋남), 'skipped'(그 사이 바뀜)"""
    with db.transaction() as conn:
        # 카드 답변(decide)과 같은 잠금. 같은 행의 다른 카드 답변이 결과를 덮어쓰지 않게 먼저 잡는다
        conn.execute("SELECT 1 FROM jev_api.profiles WHERE person_id = %s FOR UPDATE", (card["person_id"],))
        current = conn.execute(
            """SELECT tasks.status, tasks.decision_revision, source.active, results.result,
                      EXISTS (SELECT 1 FROM jev_api.review_tasks AS held
                               WHERE held.row_id = tasks.row_id AND held.revision = tasks.revision
                                 AND held.status = 'changes_requested') AS held
                 FROM jev_api.review_tasks AS tasks
                 JOIN jev_api.source_rows AS source USING (row_id, revision)
                 JOIN jev_api.row_results AS results USING (row_id, revision)
                WHERE tasks.task_id = %s
                FOR UPDATE OF tasks""",
            (card["task_id"],),
        ).fetchone()
        if (current is None or current["status"] != "open" or not current["active"] or current["held"]
                or current["decision_revision"] != card["decision_revision"]):
            return "skipped"
        result = decode(current["result"])
        previous_card = result["branches"][branch]
        if not previous_card.get("issues"):
            return "skipped"   # 그 사이 확정됐거나 관리자가 확인하려고 연 카드
        merged = _keeps_confirmed(branch, previous_card, new_card)
        if merged is None:
            return "kept"
        _check_owned(conn, jobs)
        result["branches"][branch] = merged
        conn.execute(
            "UPDATE jev_api.row_results SET result = %s WHERE row_id = %s AND revision = %s",
            (encode(result), card["row_id"], card["revision"]),
        )
        conn.execute(
            "UPDATE jev_api.review_tasks SET status = 'resolved', decision_revision = decision_revision + 1 WHERE task_id = %s",
            (card["task_id"],),
        )
        if branch == "client_project":
            codes = {key: merged.get(key) for key in ("project_id", "client_id", "pre_hire")}
        else:
            codes = {"item_ids": [item["id"] for item in merged["confirmed"]]}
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
    return "resolved"


class MasterRefresher:
    """워커 루프에서 User2 대기 카드를 max_cards장씩 다시 판정한다 (None이면 한 번에 전부).

    한 번에 다 돌면 그동안 S3 스캔과 새 행 판정이 밀려서, 몇 장씩 돌고 루프로 돌아간다.
    잡은 작업과 어디까지 돌았는지는 이 객체가 들고 있고, 임대는 조각마다 늘린다.
    on_progress는 Jev 호출 사이와 카드마다 부른다 (워커 heartbeat)
    """

    def __init__(self, db, ask_jev, as_of, *, strict_period=False, max_cards=DEFAULT_SLICE_CARDS,
                 lease_seconds=DEFAULT_LEASE_SECONDS, retry_backoff_seconds=DEFAULT_RETRY_BACKOFF_SECONDS,
                 on_progress=None):
        self.db, self.ask_jev, self.as_of = db, ask_jev, as_of
        self.strict_period, self.max_cards = strict_period, max_cards
        self.lease_seconds, self.retry_backoff_seconds = lease_seconds, retry_backoff_seconds
        self.on_progress = on_progress
        self.current = None

    def step(self):
        """작업이 있으면 카드 한 조각을 처리하고 True. 없으면 False"""
        if self.current is None:
            claimed = claim_master_jobs(self.db, lease_seconds=self.lease_seconds)
            if claimed is None:
                return False
            entity, jobs = claimed
            resources = load_resources_from_rds(self.db)   # 막 추가된 마스터가 들어가도록 여기서 새로 읽는다
            with self.db.transaction(write=False) as conn:
                effective = with_rules(conn, resources)
            self.current = {"branch": REFRESH_BRANCH[entity], "jobs": jobs, "after": 0,
                            "resources": resources, "effective": effective,
                            "change_ids": [str(job["change_id"]) for job in jobs],
                            "summary": {"checked": 0, "resolved": 0, "kept": 0, "skipped": 0, "failed": 0}}
        current = self.current
        try:
            finished = self._slice(current)
            if not finished:
                return True
            if current["summary"]["failed"]:
                raise CardsFailed(current["summary"])
            with self.db.transaction() as conn:
                _update_owned(conn, current["jobs"], "status = 'done', lease_expires_at = NULL")
            LOGGER.info("마스터 추가 %d건으로 %s 카드 다시 판정: %s", len(current["jobs"]), current["branch"],
                        current["summary"])
        except LostJobs:
            LOGGER.warning("마스터 추가 재판정 %s: 임대가 끝나 다른 워커가 이어받음. 이 워커는 멈춤", current["branch"])
        except Exception:
            LOGGER.exception("마스터 추가 재판정 실패 (%s, 작업 %d건)", current["branch"], len(current["jobs"]))
            with self.db.transaction() as conn:
                _update_owned(
                    conn, current["jobs"],
                    """status = CASE WHEN job.attempt_count >= %s THEN 'failed' ELSE 'running' END,
                       lease_expires_at = CASE WHEN job.attempt_count >= %s THEN NULL
                                               ELSE now() + make_interval(secs => %s) END""",
                    (MAX_ATTEMPTS, MAX_ATTEMPTS, self.retry_backoff_seconds),
                )
        self.current = None
        return True

    def _slice(self, current):
        """다음 카드 몇 장. 마지막 카드까지 돌았으면 True"""
        db, branch, jobs, summary = self.db, current["branch"], current["jobs"], current["summary"]
        last_touch = [time.monotonic()]

        def touch(force=False):
            # 기술 카드 한 장에 Jev를 여러 번 부를 수 있어서, 호출 사이에도 임대와 heartbeat를 갱신한다 (최대 1분에 한 번)
            if force or time.monotonic() - last_touch[0] >= LEASE_TOUCH_SECONDS:
                _extend_lease(db, jobs, self.lease_seconds)
                if self.on_progress is not None:
                    self.on_progress()
                last_touch[0] = time.monotonic()

        def ask(state, questions):
            touch()
            answers = self.ask_jev(state, questions)
            ask.served_model = getattr(self.ask_jev, "served_model", None)   # 실제 응답한 모델 버전
            return answers

        ask.served_model = getattr(self.ask_jev, "served_model", None)
        cards, current["after"], finished = _open_cards(db, branch, current["after"], self.max_cards)
        for card in cards:
            summary["checked"] += 1
            try:
                result = normalize_project_row(
                    decode(card["raw"]), decode(card["context"]), current["effective"], ask,
                    branches=(branch,), as_of=self.as_of, strict_project_period=self.strict_period,
                )
                new_card = result["branches"][branch]
                if new_card["issues"]:
                    summary["kept"] += 1
                else:
                    summary[_close_card(db, card, branch, new_card, current["resources"], current["change_ids"],
                                        jobs)] += 1
            except LostJobs:
                raise
            except Exception:
                # 카드 한 장의 오류로 뒤 카드가 밀리지 않게 넘어가고, 다 돈 뒤 작업을 재시도로 돌린다
                LOGGER.exception("마스터 추가 재판정: 카드 %s 실패", card["task_id"])
                summary["failed"] += 1
            touch(force=True)
        touch(force=True)   # 조각 사이 루프가 다른 일을 하는 동안에도 임대가 남게
        return finished


def process_next_master_refresh(db, ask_jev, as_of, *, strict_period=False, lease_seconds=DEFAULT_LEASE_SECONDS,
                                retry_backoff_seconds=DEFAULT_RETRY_BACKOFF_SECONDS, on_progress=None):
    """밀린 작업이 있으면 한 종류(고객사 또는 기술)의 User2 대기 카드를 한 번에 전부 다시 판정한다. 처리했으면 True"""
    return MasterRefresher(db, ask_jev, as_of, strict_period=strict_period, max_cards=None,
                           lease_seconds=lease_seconds, retry_backoff_seconds=retry_backoff_seconds,
                           on_progress=on_progress).step()
