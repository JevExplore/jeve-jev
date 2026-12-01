"""Read versioned S3 profile snapshots from direct S3-to-SQS notifications."""
import json
import logging
from contextlib import closing
from urllib.parse import unquote_plus

from botocore.exceptions import ClientError

from app.services.normalization import ingest_profile, stale_source_summary


logger = logging.getLogger(__name__)
MISSING_OBJECT_CODES = {"NoSuchKey", "NoSuchVersion", "404"}


def process_event(db, s3, event, *, bucket, prefix=""):
    if not isinstance(event, dict):
        raise ValueError("S3 이벤트는 JSON 객체여야 합니다.")
    if event.get("Event") == "s3:TestEvent":
        return []
    records = event.get("Records")
    if not isinstance(records, list):
        raise ValueError("S3 이벤트에 Records 배열이 필요합니다.")

    summaries = []
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("잘못된 S3 이벤트 레코드입니다.")
        if not record.get("eventName", "").startswith("ObjectCreated:"):
            continue
        source = record["s3"]
        event_bucket = source["bucket"]["name"]
        obj = source["object"]
        key = unquote_plus(obj["key"])
        if event_bucket != bucket or not key.startswith(prefix) or not key.endswith(".json"):
            continue

        version = obj.get("versionId")
        source_revision = {"source_key": f"s3://{bucket}/{key}", "source_version": version,
                           "source_sequencer": obj["sequencer"]}
        stale = stale_source_summary(db, **source_revision)
        if stale is not None:
            summaries.append(stale)
            continue

        args = {"Bucket": bucket, "Key": key}
        if version is not None:
            args["VersionId"] = version
        try:
            response = s3.get_object(**args)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in MISSING_OBJECT_CODES:
                # Another worker may advance this object while GetObject is in flight.
                stale = stale_source_summary(db, **source_revision)
                if stale is not None:
                    summaries.append(stale)
                    continue
            raise

        with closing(response["Body"]) as body:
            expected_etag = obj.get("eTag")
            returned_etag = response.get("ETag")
            if expected_etag and returned_etag and expected_etag.strip('"') != returned_etag.strip('"'):
                stale = stale_source_summary(db, **source_revision)
                if stale is not None:
                    summaries.append(stale)
                    continue
                raise ValueError("S3 응답의 ETag가 원천 이벤트와 일치하지 않습니다.")
            profile = json.loads(body.read())
        summaries.append(ingest_profile(db, profile, **source_revision))
    return summaries


def poll_sqs(db, s3, sqs, queue_url, *, bucket, prefix="", wait_seconds=20):
    """Acknowledge a message only after every profile snapshot in the message is durable."""
    response = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=wait_seconds)
    summaries = []
    for message in response.get("Messages", []):
        try:
            event = json.loads(message["Body"])
            summaries.extend(process_event(db, s3, event, bucket=bucket, prefix=prefix))
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"])
        except Exception:
            logger.exception("S3 원천 적재 실패 (SQS message_id=%s)", message.get("MessageId"))
    return summaries
