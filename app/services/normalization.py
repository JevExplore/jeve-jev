"""Register current profile snapshots and queue only the rows that changed."""
import re

from app.db import decode, encode
from app.services.publication import rebuild_participations
from app.services.profile_summary import extract_profile_fields, sync_person_profile_from_db
from app.services.rds_sync import final_sync_enabled, sync_person_and_document, sync_source_row
from jev_loop.data import to_date
from jev_loop.project_row import CONTEXT_KEYS


PERSON_ID = re.compile(r"V[0-9]{4,}")
ROW_ID = re.compile(r"(V[0-9]{4,})-([0-9]{3,})")
SEQUENCER = re.compile(r"[0-9a-fA-F]+")


class SourceConflict(ValueError):
    """A snapshot conflicts with the profile's authoritative source."""


def _profile_rows(profile):
    if not isinstance(profile, dict):
        raise ValueError("프로필은 JSON 객체여야 합니다.")
    person_id = profile.get("person_id")
    if not isinstance(person_id, str) or not PERSON_ID.fullmatch(person_id):
        raise ValueError("person_id는 V0001 형식이어야 합니다.")
    project_rows = profile.get("project")
    if not isinstance(project_rows, list):
        raise ValueError("project에는 전체 프로젝트 이력 배열을 보내야 합니다.")

    rows = {}
    for row in project_rows:
        if not isinstance(row, dict):
            raise ValueError("project의 각 이력은 JSON 객체여야 합니다.")
        row_id = row.get("row_id")
        match = ROW_ID.fullmatch(row_id) if isinstance(row_id, str) else None
        if not match or match[1] != person_id or int(match[2]) == 0:
            raise ValueError("row_id는 해당 사람의 V0001-001 형식이어야 합니다.")
        if row_id in rows:
            raise ValueError(f"중복 row_id: {row_id}")
        if any(row.get(key) is not None and not isinstance(row[key], str) for key in CONTEXT_KEYS):
            raise ValueError(f"프로젝트 이력의 원천 칸은 문자열 또는 null이어야 합니다: {row_id}")
        rows[row_id] = encode(row)
    return person_id, rows


def _row_context(profile):
    joined = profile.get("ax_start_year")
    if joined is not None and not isinstance(joined, str):
        raise ValueError("ax_start_year는 YYYYMMDD 문자열 또는 null이어야 합니다.")
    if joined and to_date(joined) is None:
        raise ValueError("ax_start_year는 유효한 YYYYMMDD 날짜여야 합니다.")
    jobs = profile.get("job_profile", [])
    if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
        raise ValueError("job_profile은 직무 객체의 배열이어야 합니다.")
    return encode({"ax_start_year": joined or None,
                   "job_profile": [{key: job.get(key) for key in ("job", "skillset")} for job in jobs]})


def _is_replay(profile, version, sequencer):
    if sequencer is not None and profile["source_sequencer"] is not None:
        return int(sequencer, 16) <= int(profile["source_sequencer"], 16)
    return version not in (None, "null") and version == profile["source_version"]


def _validate_source_revision(source_key, version, sequencer):
    if sequencer is not None and (
            not isinstance(sequencer, str) or not SEQUENCER.fullmatch(sequencer)):
        raise ValueError("S3 sequencer는 16진수 문자열이어야 합니다.")
    if source_key is None and (version is not None or sequencer is not None):
        raise ValueError("S3 버전 정보를 기록하려면 source_key가 필요합니다.")


def _summary(person_id, *, ignored_stale=False):
    return {"person_id": person_id, "changed_row_ids": [], "removed_row_ids": [],
            "unchanged_count": 0, "job_ids": [], "ignored_stale": ignored_stale}


def _find_source(conn, source_key):
    return conn.execute(
        "SELECT person_id, source_version, source_sequencer FROM jev_api.profiles WHERE source_key = %s",
        (source_key,),
    ).fetchone()


def stale_source_summary(db, *, source_key, source_version, source_sequencer):
    """Return an ignored result if this exact object's notification is already superseded."""
    _validate_source_revision(source_key, source_version, source_sequencer)
    with db.transaction(write=False) as conn:
        owner = _find_source(conn, source_key)
        if owner is not None and _is_replay(owner, source_version, source_sequencer):
            return _summary(owner["person_id"], ignored_stale=True)
    return None


def _replace_row(conn, person_id, row_id, previous, raw, context, source_key, source_version, source_id):
    """Keep prior revisions for audit and deactivate their in-flight jobs and cards."""
    removed = raw is None
    revision = 1 if previous is None else previous["revision"] + 1
    if previous is not None and previous["active"]:
        old_key = (row_id, previous["revision"])
        conn.execute("UPDATE jev_api.source_rows SET active = FALSE WHERE row_id = %s AND revision = %s", old_key)
        conn.execute("""UPDATE jev_api.row_jobs SET status = 'superseded', lease_token = NULL, lease_until = NULL
                        WHERE row_id = %s AND revision = %s AND status IN ('queued', 'running', 'failed')""",
                     old_key)
        conn.execute("""UPDATE jev_api.review_tasks SET status = 'superseded', decision_revision = decision_revision + 1
                        WHERE row_id = %s AND revision = %s AND status IN ('open', 'changes_requested')""", old_key)
    stored_raw = previous["raw"] if removed else raw
    conn.execute("""INSERT INTO jev_api.source_rows
                      (row_id, revision, person_id, raw, context, active, removed, source_key, source_version)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                 (row_id, revision, person_id, stored_raw, context,
                  not removed, removed, source_key, source_version))
    sync_source_row(conn, row_id=row_id, revision=revision, source_id=source_id,
                    person_id=person_id, raw_json=stored_raw)
    if removed:
        return None
    job = conn.execute(
        "INSERT INTO jev_api.row_jobs (row_id, revision, status) VALUES (%s, %s, 'queued') RETURNING job_id",
        (row_id, revision),
    ).fetchone()
    return job["job_id"]


class ProfileRevisionConflict(ValueError):
    """If-Match로 보낸 프로필 버전이 지금과 다름 (늦게 다시 온 예전 요청). 412로 돌려준다."""


def ingest_profile(db, profile, *, source_key=None, source_version=None, source_sequencer=None,
                   expected_revision=None):
    """Persist a full profile snapshot, including deletions, in one PostgreSQL transaction."""
    _validate_source_revision(source_key, source_version, source_sequencer)

    with db.transaction() as conn:
        owner = _find_source(conn, source_key) if source_key is not None else None
        if owner is not None and _is_replay(owner, source_version, source_sequencer):
            return _summary(owner["person_id"], ignored_stale=True)

        person_id, rows = _profile_rows(profile)
        current = conn.execute(
            "SELECT profile_revision, source_key, context FROM jev_api.profiles WHERE person_id = %s FOR UPDATE",
            (person_id,),
        ).fetchone()
        current_revision = current["profile_revision"] if current is not None else 0
        if expected_revision is not None and expected_revision != current_revision:
            raise ProfileRevisionConflict(
                f"프로필 버전이 다릅니다 (보낸 값 {expected_revision}, 지금 {current_revision}). 최신 프로필로 다시 보내세요.")
        context = _row_context(profile)
        profile_context = encode({key: value for key, value in profile.items() if key != "project"})
        prev_meta = decode(current["context"]) if (current is not None and current["context"]) else {}
        prev_meta = prev_meta if isinstance(prev_meta, dict) else {}
        summary_dates_changed = any(
            prev_meta.get(key) != profile.get(key) for key in ("start_year", "ax_start_year")
        )
        profile_fields_changed = extract_profile_fields(prev_meta) != extract_profile_fields(profile)
        held_tech_changed = (
            "held_tech" in profile
            and prev_meta.get("held_tech") != profile.get("held_tech")
        )
        summary = _summary(person_id)
        current_source = current["source_key"] if current is not None else None
        if current_source is not None and current_source != source_key:
            raise SourceConflict("등록된 S3 원천 객체에서만 이 프로필을 갱신할 수 있습니다.")
        if owner is not None and owner["person_id"] != person_id:
            raise SourceConflict("같은 S3 객체에서 person_id를 변경할 수 없습니다.")

        source_id = sync_person_and_document(
            conn, profile, source_key=source_key, source_version=source_version,
        )

        conn.execute("""INSERT INTO jev_api.profiles (person_id, context, source_key, source_version, source_sequencer)
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT (person_id) DO UPDATE SET context = EXCLUDED.context,
                          source_key = EXCLUDED.source_key, source_version = EXCLUDED.source_version,
                          source_sequencer = EXCLUDED.source_sequencer""",
                     (person_id, profile_context, source_key, source_version, source_sequencer))
        prior_rows = conn.execute("""SELECT sr.* FROM jev_api.source_rows sr
                                     JOIN (SELECT row_id, MAX(revision) AS revision
                                           FROM jev_api.source_rows WHERE person_id = %s GROUP BY row_id) AS latest
                                       USING (row_id, revision)""", (person_id,)).fetchall()
        previous_by_id = {item["row_id"]: item for item in prior_rows}
        for row_id in sorted(rows, key=lambda key: int(key.rsplit("-", 1)[1])):
            previous = previous_by_id.get(row_id)
            raw = rows[row_id]
            if previous and previous["active"] and previous["raw"] == raw and previous["context"] == context:
                summary["unchanged_count"] += 1
                continue
            job_id = _replace_row(conn, person_id, row_id, previous, raw, context,
                                  source_key, source_version, source_id)
            summary["job_ids"].append(job_id)
            summary["changed_row_ids"].append(row_id)

        for row_id in sorted(previous_by_id.keys() - rows.keys()):
            previous = previous_by_id[row_id]
            if previous["active"]:
                _replace_row(conn, person_id, row_id, previous, None, context,
                             source_key, source_version, source_id)
                summary["removed_row_ids"].append(row_id)
        if summary["removed_row_ids"] or (held_tech_changed and (current is not None or bool(profile.get("held_tech")))):
            rebuild_participations(conn, person_id)
        elif final_sync_enabled():
            sync_person_profile_from_db(conn, person_id, mark_summary_pending=summary_dates_changed)
        changed = (summary["changed_row_ids"] or summary["removed_row_ids"] or held_tech_changed
                   or profile_fields_changed or summary_dates_changed)
        revision = current_revision + int(bool(changed))
        conn.execute("UPDATE jev_api.profiles SET profile_revision = %s WHERE person_id = %s",
                     (revision, person_id))
        summary["profile_revision"] = revision
    return summary
