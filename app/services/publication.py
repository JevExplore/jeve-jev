"""확정 참여와 GraphDB 전달 이벤트를 같은 트랜잭션에 기록한다."""

from jev_loop.participation import build_participations, is_approved

from app.db import decode, encode


def rebuild_participations(connection, person_id):
    """원천이 살아 있는 행의 최신 승인본으로 참여 목록을 다시 계산한다."""
    candidates = connection.execute(
        """SELECT result.row_id, result.revision, result.result
           FROM row_results AS result
           WHERE result.person_id = ?
             AND EXISTS (
                 SELECT 1 FROM source_rows AS source
                 WHERE source.row_id = result.row_id AND source.active = 1
             )
             AND NOT EXISTS (
                 SELECT 1 FROM source_rows AS source
                 WHERE source.row_id = result.row_id
                   AND source.removed = 1 AND source.revision > result.revision
             )
           ORDER BY result.row_id, result.revision DESC""",
        (person_id,),
    )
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
            "SELECT participation_id, payload FROM participations WHERE person_id = ?", (person_id,)
        )
    }
    desired = {item["participation_id"]: encode(item) for item in participations}
    batch_id = None
    for participation_id in sorted(existing.keys() - desired.keys()):
        connection.execute("DELETE FROM participations WHERE participation_id = ?", (participation_id,))
        batch_id = record_event(connection, person_id, participation_id, "DELETE", None, batch_id)

    for participation_id, payload in desired.items():
        if existing.get(participation_id) == payload:
            continue
        connection.execute(
            """INSERT INTO participations (participation_id, person_id, payload) VALUES (?, ?, ?)
               ON CONFLICT (participation_id) DO UPDATE SET payload = excluded.payload""",
            (participation_id, person_id, payload),
        )
        batch_id = record_event(connection, person_id, participation_id, "UPSERT", payload, batch_id)


def record_event(connection, person_id, participation_id, event_type, payload, batch_id):
    event = connection.execute(
        """INSERT INTO outbox (batch_id, person_id, participation_id, event_type, payload)
           VALUES (?, ?, ?, ?, ?)""",
        (batch_id, person_id, participation_id, event_type, payload),
    )
    if batch_id is None:
        batch_id = event.lastrowid
        connection.execute("UPDATE outbox SET batch_id = ? WHERE event_id = ?", (batch_id, batch_id))
    return batch_id


def list_participations(db, person_id):
    with db.transaction(write=False) as connection:
        rows = connection.execute(
            "SELECT payload FROM participations WHERE person_id = ? ORDER BY participation_id", (person_id,)
        )
        return [decode(row["payload"]) for row in rows]


def get_evidence(db, row_id, revision):
    """Return the exact raw version used by an approved result."""
    with db.transaction(write=False) as connection:
        record = connection.execute(
            """SELECT source.raw, result.result
               FROM source_rows AS source JOIN row_results AS result USING (row_id, revision)
               WHERE source.row_id = ? AND source.revision = ?""",
            (row_id, revision),
        ).fetchone()
        if record is None or not is_approved(decode(record["result"])):
            return None
        return {"row_id": row_id, "source_revision": revision, "raw": decode(record["raw"])}


def list_events(db, after, limit):
    with db.transaction(write=False) as connection:
        rows = connection.execute(
            """SELECT event_id, batch_id, person_id, participation_id, event_type, payload, created_at
               FROM outbox WHERE event_id > ? ORDER BY event_id LIMIT ?""",
            (after, limit),
        )
        return [dict(row, payload=decode(row["payload"])) for row in rows]


def list_batches(db, after, limit):
    """Return whole reconciliations. A cursor inside a batch replays that batch in full."""
    batches = {}
    next_after = after
    with db.transaction(write=False) as connection:
        rows = connection.execute(
            """WITH selected_batches AS (
                   SELECT DISTINCT batch_id FROM outbox WHERE event_id > ? ORDER BY batch_id LIMIT ?
               )
               SELECT event_id, batch_id, person_id, participation_id, event_type, payload, created_at
               FROM outbox JOIN selected_batches USING (batch_id) ORDER BY event_id""",
            (after, limit),
        )
        for row in rows:
            batch_id = row["batch_id"]
            batch = batches.setdefault(batch_id, {"batch_id": batch_id, "person_id": row["person_id"], "events": []})
            batch["events"].append(dict(row, payload=decode(row["payload"])))
            next_after = row["event_id"]
    return {"batches": list(batches.values()), "next_after": next_after}
