"""확정 참여와 GraphDB 전달 이벤트(ops.outbox)를 같은 PostgreSQL 트랜잭션에 기록한다."""

from jev_loop.participation import build_participations, is_approved

from app.db import decode, encode
from app.services.rds_sync import sync_final_participations


def rebuild_participations(connection, person_id):
    """원천이 살아 있는 행의 최신 승인본으로 참여 목록을 다시 계산하고 jev_api·final.*·ops.outbox에 반영한다.

    GraphDB 전달 대기열은 ops.outbox 하나다(#66). 옛 jev_api.outbox와 /normalization/outbox* API는 지웠다.
    """
    # API(검토 결정)와 워커·롤링업데이트 파드가 같은 사람을 동시에 재계산하지 못하도록 행 잠금
    connection.execute("SELECT 1 FROM jev_api.profiles WHERE person_id = %s FOR UPDATE", (person_id,))
    candidates = connection.execute(
        """SELECT result.row_id, result.revision, result.result
           FROM jev_api.row_results AS result
           WHERE result.person_id = %s
             AND EXISTS (
                 SELECT 1 FROM jev_api.source_rows AS source
                 WHERE source.row_id = result.row_id AND source.active = TRUE
             )
             AND NOT EXISTS (
                 SELECT 1 FROM jev_api.source_rows AS source
                 WHERE source.row_id = result.row_id
                   AND source.removed = TRUE AND source.revision > result.revision
             )
           ORDER BY result.row_id, result.revision DESC""",
        (person_id,),
    ).fetchall()
    approved = {}
    for row in candidates:
        if row["row_id"] in approved:
            continue
        result = decode(row["result"])
        if is_approved(result):
            approved[row["row_id"]] = dict(result, source_revision=row["revision"])

    participations, _ = build_participations(approved.values())
    for participation in participations:
        for segment in participation["segments"]:
            segment["source_revision"] = approved[segment["row_id"]]["source_revision"]
    existing = {
        row["participation_id"]: row["payload"]
        for row in connection.execute(
            "SELECT participation_id, payload FROM jev_api.participations WHERE person_id = %s",
            (person_id,),
        ).fetchall()
    }
    desired = {item["participation_id"]: encode(item) for item in participations}
    deleted_ids = sorted(existing.keys() - desired.keys())
    for participation_id in deleted_ids:
        connection.execute("DELETE FROM jev_api.participations WHERE participation_id = %s", (participation_id,))

    upserted_payloads = {}
    for participation_id, payload in desired.items():
        if existing.get(participation_id) == payload:
            continue
        connection.execute(
            """INSERT INTO jev_api.participations (participation_id, person_id, payload) VALUES (%s, %s, %s)
               ON CONFLICT (participation_id) DO UPDATE SET payload = EXCLUDED.payload""",
            (participation_id, person_id, payload),
        )
        upserted_payloads[participation_id] = payload

    sync_final_participations(
        connection,
        person_id,
        participations,
        approved,
        deleted_ids=deleted_ids,
        upserted_payloads=upserted_payloads,
    )



def list_participations(db, person_id):
    with db.transaction(write=False) as connection:
        rows = connection.execute(
            "SELECT payload FROM jev_api.participations WHERE person_id = %s ORDER BY participation_id",
            (person_id,),
        ).fetchall()
        return [decode(row["payload"]) for row in rows]


def get_evidence(db, row_id, revision):
    """Return the exact raw version used by an approved result."""
    with db.transaction(write=False) as connection:
        record = connection.execute(
            """SELECT source.raw, result.result
               FROM jev_api.source_rows AS source
               JOIN jev_api.row_results AS result USING (row_id, revision)
               WHERE source.row_id = %s AND source.revision = %s""",
            (row_id, revision),
        ).fetchone()
        if record is None or not is_approved(decode(record["result"])):
            return None
        return {"row_id": row_id, "source_revision": revision, "raw": decode(record["raw"])}
