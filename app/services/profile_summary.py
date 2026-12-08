"""인물 상세용 비정규화 프로필(자격증·전문활동·포상) 동기화 및 비동기 AI 3줄 요약 워커.

- 정규화 확정(final.*) 트랜잭션 안에서 외부 LLM을 동기로 부르지 않고,
  final.person_profile의 summary_status를 'pending'으로 표시해 워커가 비동기로 처리한다.
- 입력 해시(source_hash = 프롬프트 버전 + 모델 + 확정 이력/기술 + 자격/전문활동/포상)가 같으면
  LLM을 다시 부르지 않고 건너뛴다.
- 외부 모델에는 역할·도메인·기술과 프로필 보유 여부만 전달한다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import urllib.error
import urllib.request

from app.db import decode
from app.services.rds_sync import parse_rds_date

LOGGER = logging.getLogger(__name__)

SUMMARY_PROMPT_VERSION = "v2"
DEFAULT_SUMMARY_MODEL = "gpt-6-luna"
MAX_SUMMARY_ATTEMPTS = 3
SUMMARY_LEASE_INTERVAL = "5 minutes"
OPENAI_API_URL = "https://api.openai.com/v1/chat/completions"

SYSTEM_PROMPT = """\
너는 IT 컨설팅·SI 인재 역량 프로필을 간결하게 요약하는 어시스턴트다.
주어진 확정 참여의 역할·도메인·기간, 보유 기술 및 프로필 보유 여부만을 근거로 인물의 핵심 강점을 정확히 3줄(3문장) 한국어로 요약한다.

규칙:
1. 반드시 줄바꿈으로 구분된 3줄(각 1문장)으로만 답한다. 번호·불릿(-, 1.)은 붙이지 않는다.
2. 이름, 사번, 나이 등 개인식별정보를 절대 적지 않는다.
3. 입력 데이터에 없는 사실이나 성과 수치를 추측해 지어내지 않는다.
4. 1줄에는 도메인과 역할, 2줄에는 확인된 기술 강점, 3줄에는 확인된 프로필 보유 항목을 우선 요약한다.
5. 근거가 빠진 항목은 추정하지 말고 확인된 내용으로 채운다. 참여 기간을 합산해 총 경력 연차를 계산하지 않는다.
"""


def summary_enabled() -> bool:
    flag = os.getenv("JEVE_PROFILE_SUMMARY_ENABLED", "true").strip().lower()
    return flag in ("1", "true", "yes", "on") and bool(os.getenv("OPENAI_API_KEY", "").strip())


def summary_model() -> str:
    return os.getenv("JEVE_SUMMARY_MODEL", DEFAULT_SUMMARY_MODEL).strip() or DEFAULT_SUMMARY_MODEL


def has_person_profile_table(conn) -> bool:
    row = conn.execute("SELECT to_regclass('final.person_profile') AS tbl").fetchone()
    return bool(row and row["tbl"] is not None)


def _normalize_certifications(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    items = []
    for entry in raw:
        if isinstance(entry, str):
            text = entry.strip()
            if text:
                items.append({"cert_name": text, "issuer": None, "acquired_date": None})
        elif isinstance(entry, dict):
            name = (entry.get("cert_name") or entry.get("name") or "").strip()
            if not name:
                continue
            issuer = (entry.get("issuer") or "").strip() or None
            acquired = (entry.get("acquired_date") or entry.get("acquiredDate") or "").strip() or None
            items.append({"cert_name": name, "issuer": issuer, "acquired_date": acquired})
    return items


def _normalize_text(raw) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, list):
        lines = [str(item).strip() for item in raw if str(item).strip()]
        text = "\n".join(lines)
    else:
        text = str(raw).strip()
    return text if text and text != "-" else None


def extract_profile_fields(meta: dict | None) -> tuple[list[dict], str | None, str | None]:
    if not isinstance(meta, dict):
        return [], None, None
    return (
        _normalize_certifications(meta.get("certifications")),
        _normalize_text(meta.get("expert_activities")),
        _normalize_text(meta.get("awards")),
    )


def sync_person_profile_from_db(conn, person_id: str, *, mark_summary_pending: bool = True) -> bool:
    """jev_api.profiles.context의 비정규화 필드(자격증·전문활동·포상)를 final.person_profile에 동기화한다.

    final.person_profile 테이블이 아직 없는 환경(V11 마이그레이션 전)이면 조용히 건너뛴다.
    """
    if not has_person_profile_table(conn):
        return False

    person_exists = conn.execute(
        "SELECT 1 FROM identity.person WHERE person_id = %s",
        (person_id,),
    ).fetchone()
    if person_exists is None:
        return False

    profile_row = conn.execute(
        "SELECT context FROM jev_api.profiles WHERE person_id = %s",
        (person_id,),
    ).fetchone()
    meta = decode(profile_row["context"]) if (profile_row and profile_row["context"]) else {}
    certs, expert_activities, awards = extract_profile_fields(meta)
    dates = (parse_rds_date(meta.get("start_year")), parse_rds_date(meta.get("ax_start_year")))
    certs_json = json.dumps(certs, ensure_ascii=False, sort_keys=True)

    if mark_summary_pending:
        conn.execute(
            """INSERT INTO final.person_profile
                 (person_id, career_started_on, joined_company_on, has_source_profile, certifications, expert_activities, awards,
                  summary_status, summary_attempt_count, updated_at)
               VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, 'pending', 0, now())
               ON CONFLICT (person_id) DO UPDATE
               SET career_started_on    = EXCLUDED.career_started_on,
                   joined_company_on    = EXCLUDED.joined_company_on,
                   has_source_profile   = final.person_profile.has_source_profile OR EXCLUDED.has_source_profile,
                   certifications       = EXCLUDED.certifications,
                   expert_activities     = EXCLUDED.expert_activities,
                   awards                = EXCLUDED.awards,
                   summary_status        = 'pending',
                   summary_attempt_count = 0,
                   summary_lease_expires_at = NULL,
                   updated_at            = now()""",
            (person_id, *dates, bool(profile_row and profile_row["context"]), certs_json, expert_activities, awards),
        )
    else:
        conn.execute(
            """INSERT INTO final.person_profile
                 (person_id, career_started_on, joined_company_on, has_source_profile, certifications, expert_activities, awards,
                  summary_status, summary_attempt_count, updated_at)
               VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, 'pending', 0, now())
               ON CONFLICT (person_id) DO UPDATE
               SET career_started_on    = EXCLUDED.career_started_on,
                   joined_company_on    = EXCLUDED.joined_company_on,
                   has_source_profile   = final.person_profile.has_source_profile OR EXCLUDED.has_source_profile,
                   certifications       = EXCLUDED.certifications,
                   expert_activities     = EXCLUDED.expert_activities,
                   awards                = EXCLUDED.awards,
                   summary_status        = CASE
                       WHEN final.person_profile.summary IS NULL
                         OR final.person_profile.certifications IS DISTINCT FROM EXCLUDED.certifications
                         OR final.person_profile.expert_activities IS DISTINCT FROM EXCLUDED.expert_activities
                         OR final.person_profile.awards IS DISTINCT FROM EXCLUDED.awards
                       THEN 'pending'
                       ELSE final.person_profile.summary_status
                   END,
                   summary_attempt_count = CASE
                       WHEN final.person_profile.summary IS NULL
                         OR final.person_profile.certifications IS DISTINCT FROM EXCLUDED.certifications
                         OR final.person_profile.expert_activities IS DISTINCT FROM EXCLUDED.expert_activities
                         OR final.person_profile.awards IS DISTINCT FROM EXCLUDED.awards
                       THEN 0
                       ELSE final.person_profile.summary_attempt_count
                   END,
                   updated_at            = now()""",
            (person_id, *dates, bool(profile_row and profile_row["context"]), certs_json, expert_activities, awards),
        )
    return True


def backfill_person_profiles(db, *, force_resummarize: bool = False) -> dict:
    """현재 RDS identity.person 전체를 대상으로 final.person_profile을 채우고 요약 대기 상태로 둔다."""
    with db.transaction() as conn:
        if not has_person_profile_table(conn):
            return {"synced": 0, "pending": 0, "table_ready": False}
        people = [
            row["person_id"]
            for row in conn.execute("SELECT person_id FROM identity.person ORDER BY person_id").fetchall()
        ]
        synced = 0
        for person_id in people:
            if sync_person_profile_from_db(conn, person_id, mark_summary_pending=force_resummarize):
                synced += 1
        pending = conn.execute(
            "SELECT COUNT(*) AS cnt FROM final.person_profile WHERE summary_status = 'pending'"
        ).fetchone()["cnt"]
    return {"synced": synced, "pending": pending, "table_ready": True}


def build_summary_input(conn, person_id: str) -> dict:
    """원천 서술이나 고객·프로젝트명이 없는 요약 입력을 구성한다."""
    profile = conn.execute(
        "SELECT certifications, expert_activities, awards FROM final.person_profile WHERE person_id = %s",
        (person_id,),
    ).fetchone()
    participations = conn.execute(
        """SELECT p.pre_hire,
                  p.duration_months,
                  p.period_end_type,
                  COALESCE(dom_p.name, dom_c.name) AS domain_name,
                  COALESCE(
                      (SELECT array_agg(DISTINCT r.name ORDER BY r.name)
                         FROM final.participation_segment seg
                         JOIN final.segment_role sr ON sr.row_id = seg.row_id
                         JOIN master.role r ON r.role_id = sr.role_id
                        WHERE seg.participation_id = p.participation_id),
                      ARRAY[]::text[]
                  ) AS roles
             FROM final.participation p
             LEFT JOIN master.project proj ON proj.project_id = p.project_id
             LEFT JOIN master.client cli ON cli.client_id = p.client_id
             LEFT JOIN master.domain dom_p ON dom_p.domain_id = proj.domain_id
             LEFT JOIN master.domain dom_c ON dom_c.domain_id = cli.domain_id
            WHERE p.person_id = %s
            ORDER BY p.period_end DESC NULLS LAST, p.period_start DESC NULLS LAST""",
        (person_id,),
    ).fetchall()
    skills = conn.execute(
        """SELECT t.name, pt.proficiency, pt.project_count, pt.declared
             FROM final.person_tech pt
             JOIN master.tech t ON t.tech_id = pt.tech_id
            WHERE pt.person_id = %s
            ORDER BY pt.project_count DESC, t.name ASC""",
        (person_id,),
    ).fetchall()

    return {
        "participations": [
            {
                "domain": row["domain_name"],
                "roles": list(row["roles"] or []),
                "duration_months": row["duration_months"],
                "ongoing": row["period_end_type"] == "planned",
                "pre_hire": bool(row["pre_hire"]),
            }
            for row in participations
        ],
        "skills": [
            {
                "name": row["name"],
                "proficiency": row["proficiency"],
                "project_count": row["project_count"],
                "declared": bool(row["declared"]),
            }
            for row in skills
        ],
        "has_certifications": bool(profile and profile["certifications"]),
        "has_expert_activities": bool(profile and profile["expert_activities"]),
        "has_awards": bool(profile and profile["awards"]),
    }


def compute_source_hash(summary_input: dict, *, model: str, prompt_version: str = SUMMARY_PROMPT_VERSION) -> str:
    payload = json.dumps(
        {"prompt_version": prompt_version, "model": model, "input": summary_input},
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def call_openai_summary(summary_input: dict, *, model: str, timeout: float = 30.0) -> str:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY가 설정되지 않았습니다.")

    body = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(summary_input, ensure_ascii=False)},
            ],
            "reasoning_effort": "none",
            "max_completion_tokens": 400,
        },
        ensure_ascii=False,
    ).encode("utf-8")

    request = urllib.request.Request(
        OPENAI_API_URL,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        err.close()
        raise RuntimeError(f"OpenAI HTTP {err.code}") from err

    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("OpenAI 응답에 choices가 없습니다.")
    content = (choices[0].get("message") or {}).get("content") or ""
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("OpenAI 요약 결과가 비어 있습니다.")
    return "\n".join(lines[:3])


def _claim_next_summary(db) -> dict | None:
    with db.transaction() as conn:
        if not has_person_profile_table(conn):
            return None
        row = conn.execute(
            """WITH picked AS (
                   SELECT person_id
                     FROM final.person_profile
                    WHERE summary_attempt_count < %s
                      AND (
                          summary_status = 'pending'
                          OR (summary_status = 'processing' AND summary_lease_expires_at < now())
                      )
                    ORDER BY updated_at ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
               )
               UPDATE final.person_profile fp
                  SET summary_status           = 'processing',
                      summary_lease_expires_at = now() + %s::interval,
                      summary_attempt_count    = fp.summary_attempt_count + 1
                 FROM picked
                WHERE fp.person_id = picked.person_id
               RETURNING fp.person_id, fp.summary, fp.summary_source_hash, fp.summary_attempt_count""",
            (MAX_SUMMARY_ATTEMPTS, SUMMARY_LEASE_INTERVAL),
        ).fetchone()
        return dict(row) if row is not None else None


def process_next_profile_summary(db, *, call_llm=None) -> bool:
    """대기 중인 인물 요약 1건을 비동기로 처리한다. 처리한 건이 있으면 True."""
    if call_llm is None and not summary_enabled():
        return False

    claimed = _claim_next_summary(db)
    if claimed is None:
        return False

    person_id = claimed["person_id"]
    model = summary_model()
    try:
        with db.transaction(write=False) as conn:
            summary_input = build_summary_input(conn, person_id)
        source_hash = compute_source_hash(summary_input, model=model)

        if claimed["summary"] and claimed["summary_source_hash"] == source_hash:
            with db.transaction() as conn:
                conn.execute(
                    """UPDATE final.person_profile
                          SET summary_status           = 'done',
                              summary_lease_expires_at = NULL,
                              summary_last_error       = NULL,
                              updated_at               = now()
                        WHERE person_id = %s AND summary_status = 'processing'""",
                    (person_id,),
                )
            return True

        llm_fn = call_llm or (lambda payload: call_openai_summary(payload, model=model))
        summary_text = llm_fn(summary_input)
        with db.transaction() as conn:
            conn.execute(
                """UPDATE final.person_profile
                      SET summary                  = %s,
                          summary_source_hash      = %s,
                          summary_model            = %s,
                          summary_prompt_version   = %s,
                          summary_generated_at     = now(),
                          summary_status           = 'done',
                          summary_attempt_count    = 0,
                          summary_lease_expires_at = NULL,
                          summary_last_error       = NULL,
                          updated_at               = now()
                    WHERE person_id = %s AND summary_status = 'processing'""",
                (summary_text, source_hash, model, SUMMARY_PROMPT_VERSION, person_id),
            )
        LOGGER.info("인물 AI 3줄 요약 생성 완료: person_id=%s model=%s", person_id, model)
        return True
    except Exception as exc:
        next_status = "failed" if claimed["summary_attempt_count"] >= MAX_SUMMARY_ATTEMPTS else "pending"
        LOGGER.warning("인물 AI 3줄 요약 실패: person_id=%s status=%s err=%s", person_id, next_status, exc)
        with db.transaction() as conn:
            conn.execute(
                """UPDATE final.person_profile
                      SET summary_status           = %s,
                          summary_lease_expires_at = NULL,
                          summary_last_error       = %s,
                          updated_at               = now()
                    WHERE person_id = %s AND summary_status = 'processing'""",
                (next_status, str(exc)[:500], person_id),
            )
        return True
