"""정규화 접수·판정·확정 결과를 정식 RDS ERD 테이블(identity, source, work, final, ops)에 동기화한다."""
import datetime
import hashlib
import logging
import os

from app.db import decode, encode
from jev_loop.data import lookup_key, to_date

log = logging.getLogger(__name__)
PROFICIENCY_LEVELS = ((7, "상"), (3, "중"), (0, "하"))


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _proficiency(project_count):
    return next(level for floor, level in PROFICIENCY_LEVELS if project_count >= floor)


def parse_rds_date(value):
    if value is None:
        return None
    if isinstance(value, datetime.date):
        return value
    text = str(value).strip()
    if len(text) == 8 and text.isdigit():
        return to_date(text)
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        return None


def final_sync_enabled():
    """초기 200명 재접수 전까지 기존 dev final.* 덮어쓰기를 막는 환경변수 스위치."""
    return os.getenv("JEVE_SYNC_FINAL_RDS", "true").strip().lower() in ("1", "true", "yes", "on")


def sync_person_and_document(conn, profile, *, source_key=None, source_version=None):
    """identity.person과 source.document를 upsert하고 source_id를 반환한다.

    기존 person의 실명·입사일은 프로필에 값이 없을 때 기본값으로 덮어쓰지 않고 유지하며,
    실제 값이 바뀐 경우에만 revision을 +1 한다.
    """
    person_id = profile["person_id"]
    raw_name = (profile.get("person_name") or profile.get("name") or "").strip()[:100] or None
    raw_start = parse_rds_date(profile.get("start_year"))
    raw_ax = parse_rds_date(profile.get("ax_start_year"))

    default_date = datetime.date(2000, 1, 1)
    insert_name = raw_name or person_id[:100]
    insert_start = raw_start or default_date
    insert_ax = raw_ax or insert_start

    conn.execute(
        """INSERT INTO identity.person (person_id, person_name, start_year, ax_start_year, revision, updated_at)
           VALUES (%s, %s, %s, %s, 1, now())
           ON CONFLICT (person_id) DO UPDATE
           SET person_name   = COALESCE(%s, identity.person.person_name),
               start_year    = COALESCE(%s, identity.person.start_year),
               ax_start_year = COALESCE(%s, identity.person.ax_start_year),
               revision      = identity.person.revision + 1,
               updated_at    = now()
           WHERE (identity.person.person_name, identity.person.start_year, identity.person.ax_start_year)
                 IS DISTINCT FROM (
                     COALESCE(%s, identity.person.person_name),
                     COALESCE(%s, identity.person.start_year),
                     COALESCE(%s, identity.person.ax_start_year)
                 )""",
        (person_id, insert_name, insert_start, insert_ax,
         raw_name, raw_start, raw_ax,
         raw_name, raw_start, raw_ax),
    )

    bucket = os.getenv("S3_BUCKET", "local")[:100]
    object_key = source_key or f"api/{person_id}.json"
    content_hash = _sha256(encode(profile))
    row = conn.execute(
        """INSERT INTO source.document (bucket, object_key, s3_version_id, content_hash)
           VALUES (%s, %s, %s, %s)
           ON CONFLICT (bucket, object_key, content_hash) DO UPDATE
           SET s3_version_id = COALESCE(EXCLUDED.s3_version_id, source.document.s3_version_id)
           RETURNING source_id""",
        (bucket, object_key, source_version, content_hash),
    ).fetchone()
    return row["source_id"]


def sync_source_row(conn, *, row_id, revision, source_id, person_id, raw_json):
    """source."row"에 원천 이력 한 버전을 기록한다."""
    conn.execute(
        """INSERT INTO source."row" (row_id, source_revision, source_id, person_id, raw_json, raw_hash)
           VALUES (%s, %s, %s, %s, %s::jsonb, %s)
           ON CONFLICT (row_id, source_revision) DO NOTHING""",
        (row_id, revision, source_id, person_id, raw_json, _sha256(raw_json)),
    )


def sync_work_career(conn, *, row_id, revision, result, review_status, preserve_catalog_revision=False):
    """work.career를 정규화 결과로 upsert한다 (기간이 유효한 행만 — CHECK 제약 보호).

    preserve_catalog_revision=True일 때는 이미 존재하는 행의 evaluated_catalog_revision을 덮어쓰지 않아,
    다른 행 때문에 사전 버전이 올라도 재판정하지 않은 행의 career.revision과 final.approval 재사용이 유지된다.
    """
    common = result.get("common") or {}
    cp = (result.get("branches") or {}).get("client_project") or {}
    period_start = parse_rds_date(cp.get("period_start") or common.get("period_start"))
    period_end = parse_rds_date(cp.get("period_end") or common.get("period_end"))
    duration = cp.get("duration_months") if cp.get("duration_months") is not None else common.get("duration_months")
    if (period_start is None or period_end is None) and (duration is None or duration <= 0):
        return
    period_end_type = cp.get("period_end_type") or common.get("period_end_type") or "recorded"
    if period_end_type not in ("recorded", "planned"):
        period_end_type = "recorded"
    pre_hire = cp.get("pre_hire") if cp.get("pre_hire") is not None else common.get("is_before_joining")
    pending_branches = [
        branch for branch, value in (result.get("branches") or {}).items()
        if value and value.get("issues")
    ]
    cat_row = conn.execute(
        "SELECT revision, baseline_cutoff FROM dictionary.catalog WHERE catalog_id = 1"
    ).fetchone()
    catalog_rev = cat_row["revision"] if cat_row else None
    baseline_cutoff = cat_row["baseline_cutoff"] if cat_row else None
    load_phase = "baseline" if (period_start and baseline_cutoff and period_start <= baseline_cutoff) else "incremental"

    # source."row"가 없는 레거시/단독 테스트 행이면 건너뜀
    exists = conn.execute(
        'SELECT 1 FROM source."row" WHERE row_id = %s AND source_revision = %s',
        (row_id, revision),
    ).fetchone()
    if exists is None:
        return

    if preserve_catalog_revision:
        catalog_set = "COALESCE(work.career.evaluated_catalog_revision, EXCLUDED.evaluated_catalog_revision)"
        distinct_left = """(work.career.pre_hire, work.career.period_start, work.career.period_end,
                  work.career.duration_months, work.career.period_end_type, work.career.load_phase,
                  work.career.review_status, work.career.pending_branches)"""
        distinct_right = """(EXCLUDED.pre_hire, EXCLUDED.period_start, EXCLUDED.period_end,
                  EXCLUDED.duration_months, EXCLUDED.period_end_type, EXCLUDED.load_phase,
                  EXCLUDED.review_status, EXCLUDED.pending_branches)"""
    else:
        catalog_set = "EXCLUDED.evaluated_catalog_revision"
        distinct_left = """(work.career.pre_hire, work.career.period_start, work.career.period_end,
                  work.career.duration_months, work.career.period_end_type, work.career.load_phase,
                  work.career.review_status, work.career.pending_branches,
                  work.career.evaluated_catalog_revision)"""
        distinct_right = """(EXCLUDED.pre_hire, EXCLUDED.period_start, EXCLUDED.period_end,
                  EXCLUDED.duration_months, EXCLUDED.period_end_type, EXCLUDED.load_phase,
                  EXCLUDED.review_status, EXCLUDED.pending_branches,
                  EXCLUDED.evaluated_catalog_revision)"""

    conn.execute(
        f"""INSERT INTO work.career
             (row_id, source_revision, pre_hire, period_start, period_end, duration_months,
              period_end_type, load_phase, review_status, pending_branches,
              evaluated_catalog_revision, updated_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
           ON CONFLICT (row_id, source_revision) DO UPDATE
           SET pre_hire = EXCLUDED.pre_hire,
               period_start = EXCLUDED.period_start,
               period_end = EXCLUDED.period_end,
               duration_months = EXCLUDED.duration_months,
               period_end_type = EXCLUDED.period_end_type,
               load_phase = EXCLUDED.load_phase,
               review_status = EXCLUDED.review_status,
               pending_branches = EXCLUDED.pending_branches,
               revision = work.career.revision + 1,
               evaluated_catalog_revision = {catalog_set},
               updated_at = now()
           WHERE {distinct_left} IS DISTINCT FROM {distinct_right}""",
        (row_id, revision, pre_hire, period_start, period_end, duration,
         period_end_type, load_phase, review_status, pending_branches, catalog_rev),
    )


def _resolve_declared_techs(conn, person_id, existing_declared):
    """jev_api.profiles.context의 held_tech를 RDS master.tech·활성 기술 사전으로 해석한다.

    프로필에 held_tech 키 자체가 없는 부분 요청이면 기존 declared=true 값을 유지한다.
    """
    profile_row = conn.execute(
        "SELECT context FROM jev_api.profiles WHERE person_id = %s",
        (person_id,),
    ).fetchone()
    if profile_row is None or not profile_row["context"]:
        return set(existing_declared)
    meta = decode(profile_row["context"])
    if not isinstance(meta, dict) or "held_tech" not in meta:
        return set(existing_declared)
    raw_items = meta.get("held_tech")
    if not isinstance(raw_items, list) or not raw_items:
        return set()

    tech_rows = conn.execute("SELECT tech_id, name FROM master.tech").fetchall()
    valid_ids = {r["tech_id"] for r in tech_rows}
    by_name = {lookup_key(r["name"]): r["tech_id"] for r in tech_rows if r["name"]}

    alias_rows = conn.execute(
        """SELECT v.alias_key, v.tech_id
             FROM dictionary.rule_version v
            WHERE v.entity_type = 'tech'
              AND v.status = 'active'
              AND v.tech_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM dictionary.rule_version newer
                   WHERE newer.rule_id = v.rule_id AND newer.revision > v.revision
              )"""
    ).fetchall()
    by_alias = {r["alias_key"]: r["tech_id"] for r in alias_rows if r["tech_id"] in valid_ids}

    declared = set()
    for item in raw_items:
        if isinstance(item, dict):
            direct = item.get("tech_id")
            if isinstance(direct, str) and direct in valid_ids:
                declared.add(direct)
                continue
            text = item.get("tech") or item.get("name")
        elif isinstance(item, str):
            text = item
        else:
            continue
        if not isinstance(text, str) or not text.strip():
            continue
        cleaned = text.strip()
        if cleaned in valid_ids:
            declared.add(cleaned)
            continue
        key = lookup_key(cleaned)
        matched = by_name.get(key) or by_alias.get(key)
        if matched:
            declared.add(matched)
    return declared


def sync_person_tech(conn, person_id, participations):
    """확정 참여 구간 기술 + 원천 held_tech 기준으로 final.person_tech와 ops.outbox를 동기화한다."""
    prev_rows = {
        row["tech_id"]: row
        for row in conn.execute(
            """SELECT tech_id, proficiency, project_count, declared, publish_revision
                 FROM final.person_tech
                WHERE person_id = %s""",
            (person_id,),
        ).fetchall()
    }
    max_outbox_revs = {
        row["aggregate_id"]: row["max_rev"]
        for row in conn.execute(
            """SELECT aggregate_id, MAX(publish_revision) AS max_rev
                 FROM ops.outbox
                WHERE aggregate = 'person_tech' AND person_id = %s
                GROUP BY aggregate_id""",
            (person_id,),
        ).fetchall()
    }

    used = {}
    for item in participations:
        for seg in item.get("segments", []):
            project_key = item.get("project_id") or seg["row_id"]
            for tech_id in seg.get("tech_ids", []):
                used.setdefault(tech_id, set()).add(project_key)

    existing_declared = {tid for tid, row in prev_rows.items() if row["declared"]}
    declared = _resolve_declared_techs(conn, person_id, existing_declared)

    candidate_ids = sorted(declared | set(used.keys()))
    if candidate_ids:
        valid_ids = {
            r["tech_id"]
            for r in conn.execute(
                "SELECT tech_id FROM master.tech WHERE tech_id = ANY(%s)",
                (candidate_ids,),
            ).fetchall()
        }
    else:
        valid_ids = set()

    desired = {}
    for tech_id in candidate_ids:
        if tech_id not in valid_ids:
            continue
        count = len(used.get(tech_id, ()))
        desired[tech_id] = {
            "proficiency": _proficiency(count),
            "project_count": count,
            "declared": tech_id in declared,
        }

    def agg_id_for(tid):
        aid = f"{person_id}:{tid}"
        if len(aid) > 20:
            raise ValueError(f"ops.outbox aggregate_id 길이 초과(최대 20자): {aid}")
        return aid

    def next_rev(tid):
        prev_rev = prev_rows[tid]["publish_revision"] if tid in prev_rows else 0
        return max(prev_rev, max_outbox_revs.get(agg_id_for(tid), 0)) + 1

    deleted = prev_rows.keys() - desired.keys()
    changed = bool(deleted)
    for tech_id in sorted(deleted):
        conn.execute(
            "DELETE FROM final.person_tech WHERE person_id = %s AND tech_id = %s",
            (person_id, tech_id),
        )
        aid = agg_id_for(tech_id)
        rev = next_rev(tech_id)
        payload = encode({"person_id": person_id, "tech_id": tech_id})
        conn.execute(
            """INSERT INTO ops.outbox
                 (aggregate, aggregate_id, person_id, publish_revision, event_type, payload, payload_hash)
               VALUES ('person_tech', %s, %s, %s, 'DELETE', %s::jsonb, %s)""",
            (aid, person_id, rev, payload, _sha256(payload)),
        )

    for tech_id, spec in sorted(desired.items()):
        prev = prev_rows.get(tech_id)
        if prev is not None and (
            prev["proficiency"] == spec["proficiency"]
            and prev["project_count"] == spec["project_count"]
            and prev["declared"] == spec["declared"]
        ):
            continue
        changed = True
        aid = agg_id_for(tech_id)
        rev = next_rev(tech_id)
        conn.execute(
            """INSERT INTO final.person_tech
                 (person_id, tech_id, proficiency, project_count, declared, publish_revision)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (person_id, tech_id) DO UPDATE
               SET proficiency = EXCLUDED.proficiency,
                   project_count = EXCLUDED.project_count,
                   declared = EXCLUDED.declared,
                   publish_revision = EXCLUDED.publish_revision""",
            (person_id, tech_id, spec["proficiency"], spec["project_count"], spec["declared"], rev),
        )
        payload = encode({
            "person_id": person_id,
            "tech_id": tech_id,
            "proficiency": spec["proficiency"],
            "project_count": spec["project_count"],
            "declared": spec["declared"],
            "publish_revision": rev,
        })
        conn.execute(
            """INSERT INTO ops.outbox
                 (aggregate, aggregate_id, person_id, publish_revision, event_type, payload, payload_hash)
               VALUES ('person_tech', %s, %s, %s, 'UPSERT', %s::jsonb, %s)""",
            (aid, person_id, rev, payload, _sha256(payload)),
        )
    return changed


def sync_final_participations(conn, person_id, participations, approved_by_row, *, deleted_ids, upserted_payloads):
    """확정 참여 목록을 final.*(approval, participation, segment, role, tech, person_tech) 및 ops.outbox에 반영한다."""
    if not final_sync_enabled():
        return

    # 지우기 직전 final.participation 기준으로 기존 id·publish_revision 조회
    prev_revs = {
        row["participation_id"]: row["publish_revision"]
        for row in conn.execute(
            "SELECT participation_id, publish_revision FROM final.participation WHERE person_id = %s",
            (person_id,),
        ).fetchall()
    }
    max_outbox_revs = {
        row["aggregate_id"]: row["max_rev"]
        for row in conn.execute(
            """SELECT aggregate_id, MAX(publish_revision) AS max_rev
               FROM ops.outbox WHERE aggregate = 'participation' AND person_id = %s
               GROUP BY aggregate_id""",
            (person_id,),
        ).fetchall()
    }

    def next_rev(pid):
        return max(prev_revs.get(pid, 0), max_outbox_revs.get(pid, 0)) + 1

    cat_row = conn.execute("SELECT revision FROM dictionary.catalog WHERE catalog_id = 1").fetchone()
    catalog_rev = cat_row["revision"] if cat_row else None

    # 세그먼트가 1건 이상 유효한 참여만 미리 구성 (세그먼트 없는 고아 참여 방지)
    prepared = []
    for item in participations:
        pid = item["participation_id"]
        pre_hire = bool(item.get("pre_hire"))
        project_id = item.get("project_id")
        client_id = item.get("client_id")
        domain_id = item.get("domain_id")
        if not client_id or not domain_id or (not pre_hire and not project_id):
            continue
        p_start = parse_rds_date(item.get("period_start"))
        p_end = parse_rds_date(item.get("period_end"))
        p_dur = item.get("duration_months")
        if (p_start is None or p_end is None) and (p_dur is None or p_dur <= 0):
            continue
        p_end_type = item.get("period_end_type") or "recorded"
        if p_end_type not in ("recorded", "planned"):
            p_end_type = "recorded"

        valid_segments = []
        for seg in item.get("segments", []):
            row_id = seg["row_id"]
            src_rev = seg["source_revision"]
            approved = approved_by_row.get(row_id)
            if approved is None:
                continue
            sync_work_career(
                conn,
                row_id=row_id,
                revision=src_rev,
                result=approved,
                review_status="approved",
                preserve_catalog_revision=True,
            )
            career = conn.execute(
                "SELECT revision FROM work.career WHERE row_id = %s AND source_revision = %s",
                (row_id, src_rev),
            ).fetchone()
            if career is None:
                continue
            valid_segments.append((seg, approved, career["revision"]))

        if not valid_segments:
            log.warning("세그먼트가 없는 참여 %s(%s)는 final.participation 동기화를 건너뜁니다.", pid, person_id)
            continue
        prepared.append((item, p_start, p_end, p_dur, p_end_type, valid_segments))

    # 기존 final 자식 → 부모 순서로 정리 (이 사람의 participation 전체 재구성)
    conn.execute(
        """DELETE FROM final.segment_role
           WHERE row_id IN (
               SELECT ps.row_id FROM final.participation_segment ps
               JOIN final.participation p ON p.participation_id = ps.participation_id
               WHERE p.person_id = %s
           )""",
        (person_id,),
    )
    conn.execute(
        """DELETE FROM final.segment_tech
           WHERE row_id IN (
               SELECT ps.row_id FROM final.participation_segment ps
               JOIN final.participation p ON p.participation_id = ps.participation_id
               WHERE p.person_id = %s
           )""",
        (person_id,),
    )
    conn.execute(
        """DELETE FROM final.participation_segment
           WHERE participation_id IN (SELECT participation_id FROM final.participation WHERE person_id = %s)""",
        (person_id,),
    )
    conn.execute("DELETE FROM final.participation WHERE person_id = %s", (person_id,))

    # 삭제된 참여는 지우기 직전 final.participation 기준(prev_revs - new_ids)으로 산출해 누락 없이 DELETE 발행
    new_ids = {entry[0]["participation_id"] for entry in prepared}
    final_deleted_ids = sorted((set(prev_revs.keys()) - new_ids) | (set(deleted_ids) - new_ids))
    for pid in final_deleted_ids:
        rev = next_rev(pid)
        payload = encode({"participation_id": pid, "person_id": person_id})
        conn.execute(
            """INSERT INTO ops.outbox
                 (aggregate, aggregate_id, person_id, publish_revision, event_type, payload, payload_hash)
               VALUES ('participation', %s, %s, %s, 'DELETE', %s::jsonb, %s)""",
            (pid, person_id, rev, payload, _sha256(payload)),
        )

    for item, p_start, p_end, p_dur, p_end_type, valid_segments in prepared:
        pid = item["participation_id"]
        pre_hire = bool(item.get("pre_hire"))
        rev = next_rev(pid) if pid in upserted_payloads else max(prev_revs.get(pid, 1), 1)

        conn.execute(
            """INSERT INTO final.participation
                 (participation_id, person_id, pre_hire, project_id, program_id, client_id, domain_id,
                  period_start, period_end, duration_months, period_end_type, publish_revision, published_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())""",
            (pid, person_id, pre_hire, item.get("project_id"), item.get("program_id"),
             item.get("client_id"), item.get("domain_id"),
             p_start, p_end, p_dur, p_end_type, rev),
        )

        for seg_no, (seg, approved, career_rev) in enumerate(valid_segments, start=1):
            row_id = seg["row_id"]
            src_rev = seg["source_revision"]
            snap_json = encode(approved)
            snap_hash = _sha256(snap_json)
            existing_approval = conn.execute(
                """SELECT approval_id
                     FROM final.approval
                    WHERE row_id = %s
                      AND source_revision = %s
                      AND career_revision = %s
                      AND snapshot_hash = %s
                    ORDER BY approved_at DESC
                    LIMIT 1""",
                (row_id, src_rev, career_rev, snap_hash),
            ).fetchone()
            if existing_approval is not None:
                approval_id = existing_approval["approval_id"]
            else:
                approval_id = conn.execute(
                    """INSERT INTO final.approval
                         (row_id, source_revision, career_revision, catalog_revision, approved_snapshot, snapshot_hash)
                       VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                       RETURNING approval_id""",
                    (row_id, src_rev, career_rev, catalog_rev, snap_json, snap_hash),
                ).fetchone()["approval_id"]

            s_start = parse_rds_date(seg.get("period_start"))
            s_end = parse_rds_date(seg.get("period_end"))
            s_dur = seg.get("duration_months")
            s_end_type = seg.get("period_end_type") or p_end_type
            if s_end_type not in ("recorded", "planned"):
                s_end_type = "recorded"

            # 다른 person이나 이전 세그먼트에 같은 row_id가 남아 있지 않게 정리
            conn.execute("DELETE FROM final.segment_role WHERE row_id = %s", (row_id,))
            conn.execute("DELETE FROM final.segment_tech WHERE row_id = %s", (row_id,))
            conn.execute("DELETE FROM final.participation_segment WHERE row_id = %s", (row_id,))

            conn.execute(
                """INSERT INTO final.participation_segment
                     (row_id, approval_id, participation_id, segment_no, period_start, period_end,
                      duration_months, period_end_type)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (row_id, approval_id, pid, seg_no, s_start, s_end, s_dur, s_end_type),
            )
            for role_id in seg.get("role_ids", []):
                conn.execute(
                    "INSERT INTO final.segment_role (row_id, role_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (row_id, role_id),
                )
            for tech_id in seg.get("tech_ids", []):
                conn.execute(
                    "INSERT INTO final.segment_tech (row_id, tech_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (row_id, tech_id),
                )

        if pid in upserted_payloads:
            payload = upserted_payloads[pid]
            conn.execute(
                """INSERT INTO ops.outbox
                     (aggregate, aggregate_id, person_id, publish_revision, event_type, payload, payload_hash)
                   VALUES ('participation', %s, %s, %s, 'UPSERT', %s::jsonb, %s)""",
                (pid, person_id, rev, payload, _sha256(payload)),
            )

    tech_changed = sync_person_tech(conn, person_id, [entry[0] for entry in prepared])

    from app.services.profile_summary import sync_person_profile_from_db

    sync_person_profile_from_db(
        conn, person_id, mark_summary_pending=bool(deleted_ids or upserted_payloads or tech_changed),
    )
