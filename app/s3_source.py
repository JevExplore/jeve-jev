"""Read versioned S3 profile snapshots from direct S3-to-SQS notifications."""
import json
import logging
import os
from contextlib import closing
from urllib.parse import unquote_plus

from botocore.exceptions import ClientError

from app.services.normalization import ingest_profile, stale_source_summary


logger = logging.getLogger(__name__)
MISSING_OBJECT_CODES = {"NoSuchKey", "NoSuchVersion", "404"}
DEFAULT_S3_SCAN_PREFIX = "n_data/n_raw/"
DEFAULT_S3_SCAN_INTERVAL_SECONDS = 30
MAX_S3_PROFILE_BYTES = 5 * 1024 * 1024  # 5MB 상한 (512Mi Pod OOM 방지)


def s3_scan_config():
    """환경변수에서 S3 원천 폴링 스캔 설정을 읽는다."""
    enabled = os.getenv("JEVE_S3_SCAN_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    bucket = (
        os.getenv("JEVE_S3_SCAN_BUCKET", "").strip()
        or os.getenv("S3_BUCKET", "").strip()
        or os.getenv("JEVE_RAW_BUCKET", "").strip()
    )
    prefix = os.getenv("JEVE_S3_SCAN_PREFIX", DEFAULT_S3_SCAN_PREFIX).strip()
    raw_interval = os.getenv("JEVE_S3_SCAN_INTERVAL_SECONDS", str(DEFAULT_S3_SCAN_INTERVAL_SECONDS)).strip()
    try:
        interval = max(5, int(raw_interval))
    except ValueError:
        interval = DEFAULT_S3_SCAN_INTERVAL_SECONDS
    return {"enabled": enabled, "bucket": bucket, "prefix": prefix, "interval_seconds": interval}


def make_s3_client():
    import boto3

    return boto3.client("s3")


def _etag_version(raw_etag):
    if not isinstance(raw_etag, str):
        return None
    cleaned = raw_etag.strip().strip('"')
    return f"etag:{cleaned}" if cleaned else None


def scan_s3_prefix(
    db,
    s3,
    *,
    bucket,
    prefix=DEFAULT_S3_SCAN_PREFIX,
    limit=None,
    max_bytes=MAX_S3_PROFILE_BYTES,
    failed_versions=None,
):
    """S3 prefix 아래의 *.json 원천 프로필을 스캔해 신규·ETag 변경 파일만 접수한다.

    - 이미 jev_api.profiles에 같은 source_key·source_version(etag)이 기록된 파일은 get_object 없이 건너뛴다.
    - max_bytes(기본 5MB) 초과 파일은 읽지 않고 errors에 기록한다.
    - failed_versions 딕셔너리를 넘기면 JSON/검증/크기 오류 파일은 ETag가 바뀔 때까지 재시도를 생략한다.
    - S3에서 삭제된 파일은 감지하지 않으며, 프로필 내 개별 이력 삭제는 수정된 JSON 재업로드로 반영한다.
    """
    with db.transaction(write=False) as conn:
        seen = {
            row["source_key"]: row["source_version"]
            for row in conn.execute(
                "SELECT source_key, source_version FROM jev_api.profiles WHERE source_key IS NOT NULL"
            ).fetchall()
        }

    scanned = 0
    skipped = 0
    changed_profiles = 0
    unchanged_profiles = 0
    queued_jobs = 0
    errors = []
    fetched = 0

    paginator = s3.get_paginator("list_objects_v2")
    stop = False
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item.get("Key", "")
            if not key.endswith(".json"):
                continue
            scanned += 1
            source_key = f"s3://{bucket}/{key}"
            list_version = _etag_version(item.get("ETag"))
            if list_version is not None and seen.get(source_key) == list_version:
                skipped += 1
                continue
            if failed_versions is not None and list_version is not None and failed_versions.get(source_key) == list_version:
                skipped += 1
                continue
            if limit is not None and fetched >= limit:
                stop = True
                break
            listed_size = item.get("Size")
            if isinstance(listed_size, int) and listed_size > max_bytes:
                logger.warning("S3 원천 크기 상한 초과로 건너뜀 (key=%s, size=%d, max=%d)", key, listed_size, max_bytes)
                if failed_versions is not None and list_version is not None:
                    failed_versions[source_key] = list_version
                errors.append({"key": key, "error": "FileTooLarge"})
                continue
            fetched += 1
            version = list_version
            try:
                response = s3.get_object(Bucket=bucket, Key=key)
                with closing(response["Body"]) as body:
                    version = _etag_version(response.get("ETag")) or list_version
                    if version is not None and seen.get(source_key) == version:
                        skipped += 1
                        continue
                    content_length = response.get("ContentLength")
                    if isinstance(content_length, int) and content_length > max_bytes:
                        raise OverflowError("FileTooLarge")
                    raw_bytes = body.read(max_bytes + 1)
                    if len(raw_bytes) > max_bytes:
                        raise OverflowError("FileTooLarge")
                    profile = json.loads(raw_bytes)
                summary = ingest_profile(db, profile, source_key=source_key, source_version=version)
                seen[source_key] = version
                if failed_versions is not None:
                    failed_versions.pop(source_key, None)
                if summary.get("ignored_stale"):
                    skipped += 1
                elif summary.get("changed_row_ids") or summary.get("removed_row_ids"):
                    changed_profiles += 1
                    queued_jobs += len(summary.get("job_ids") or [])
                else:
                    unchanged_profiles += 1
            except OverflowError:
                logger.warning("S3 원천 크기 상한 초과로 건너뜀 (key=%s, max=%d)", key, max_bytes)
                if failed_versions is not None and version is not None:
                    failed_versions[source_key] = version
                errors.append({"key": key, "error": "FileTooLarge"})
            except ValueError as error:
                # JSONDecodeError, SourceConflict, 스키마 ValueError 등 같은 ETag에서는 반복 실패하는 영구 오류
                logger.warning("S3 원천 스캔 건너뜀 (key=%s, error=%s)", key, type(error).__name__)
                if failed_versions is not None and version is not None:
                    failed_versions[source_key] = version
                errors.append({"key": key, "error": type(error).__name__})
            except ClientError as error:
                code = error.response.get("Error", {}).get("Code", "ClientError")
                logger.warning("S3 원천 읽기 실패 (key=%s, code=%s)", key, code)
                errors.append({"key": key, "error": code})
            except Exception as error:
                logger.exception("S3 원천 스캔 접수 실패 (key=%s)", key)
                errors.append({"key": key, "error": type(error).__name__})
        if stop:
            break

    return {
        "bucket": bucket,
        "prefix": prefix,
        "scanned": scanned,
        "skipped": skipped,
        "changed_profiles": changed_profiles,
        "unchanged_profiles": unchanged_profiles,
        "queued_jobs": queued_jobs,
        "errors": errors,
    }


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
