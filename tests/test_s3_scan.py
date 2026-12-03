"""S3 n_raw ETag 자동 감지·접수 스캐너 및 수동 스캔 API 통합 테스트 (#62)."""

import io
import json
import os
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from tests.test_fastapi_flow import (
    FIRST_ROW,
    PERSON_ID,
    PG_READY,
    PROFILE_PATH,
    SECOND_ROW,
    TEST_PERSONS,
    _reset_test_state,
    _seed_test_masters,
    profile,
)

if PG_READY:
    from fastapi.testclient import TestClient

    from app.db import Database, dsn_from_env
    from app.main import create_app
    from app.s3_source import scan_s3_prefix
    from tests.test_jev_loop_project_row import RESOURCES


def _is_local_pg():
    if not PG_READY:
        return False
    host = (urlsplit(dsn_from_env()).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1")


LOCAL_PG_READY = _is_local_pg()


class _FakePaginator:
    def __init__(self, s3):
        self.s3 = s3

    def paginate(self, Bucket, Prefix=""):
        items = []
        for key, entry in sorted(self.s3.objects.items()):
            if not key.startswith(Prefix):
                continue
            item = {"Key": key, "ETag": f'"{entry["etag"]}"'}
            if "size" in entry:
                item["Size"] = entry["size"]
            items.append(item)
        yield {"Contents": items}


class _FakeS3:
    def __init__(self, objects):
        self.objects = dict(objects)
        self.get_calls = []
        self.closed = False

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return _FakePaginator(self)

    def get_object(self, Bucket, Key):
        self.get_calls.append(Key)
        entry = self.objects[Key]
        raw = entry["body"]
        if not isinstance(raw, bytes):
            raw = json.dumps(raw, ensure_ascii=False).encode("utf-8")
        return {"Body": io.BytesIO(raw), "ETag": f'"{entry["etag"]}"', "ContentLength": len(raw)}

    def close(self):
        self.closed = True


@unittest.skipUnless(LOCAL_PG_READY, "로컬 PostgreSQL(localhost/127.0.0.1)과 API 의존성이 필요합니다.")
class S3ScanFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = Database(dsn_from_env(), min_size=1, max_size=4)
        cls.db.initialize()
        with cls.db.transaction() as conn:
            _seed_test_masters(conn)

    @classmethod
    def tearDownClass(cls):
        with cls.db.transaction() as conn:
            conn.execute("DELETE FROM final.person_tech WHERE person_id = ANY(%s)", (list(TEST_PERSONS),))
            _reset_test_state(conn)
        cls.db.close()

    def setUp(self):
        env_patch = patch.dict(os.environ, {"JEVE_API_MODE": "demo", "INTERNAL_API_TOKEN": ""})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM final.person_tech WHERE person_id = ANY(%s)", (list(TEST_PERSONS),))
            _reset_test_state(conn)
        client = TestClient(create_app(db=self.db, get_resources=lambda: RESOURCES))
        self.client = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)

    def test_scan_ingests_new_skips_unchanged_and_picks_up_etag_change(self):
        p9999 = profile(FIRST_ROW)
        p9998 = {"person_id": "V9998", "ax_start_year": "20200101", "project": [dict(FIRST_ROW, row_id="V9998-001")]}
        s3 = _FakeS3({
            "n_data/n_raw/V9999.json": {"etag": "etag-a1", "body": p9999},
            "n_data/n_raw/V9998.json": {"etag": "etag-b1", "body": p9998},
            "n_data/n_raw/README.txt": {"etag": "ignored", "body": b"ignore"},
        })

        # 1) 최초 스캔: 2건 모두 신규 접수
        first = scan_s3_prefix(self.db, s3, bucket="test-bucket", prefix="n_data/n_raw/")
        self.assertEqual(first["scanned"], 2)
        self.assertEqual(first["changed_profiles"], 2)
        self.assertEqual(first["skipped"], 0)
        self.assertEqual(first["queued_jobs"], 2)
        self.assertEqual(first["errors"], [])
        self.assertEqual(len(s3.get_calls), 2)

        # 2) 변경 없이 재스캔: get_object 0회, 전부 skipped
        s3.get_calls.clear()
        second = scan_s3_prefix(self.db, s3, bucket="test-bucket", prefix="n_data/n_raw/")
        self.assertEqual(second["scanned"], 2)
        self.assertEqual(second["skipped"], 2)
        self.assertEqual(second["changed_profiles"], 0)
        self.assertEqual(second["queued_jobs"], 0)
        self.assertEqual(s3.get_calls, [])

        # 3) V9999만 이력 1줄 추가 + ETag 변경: V9999만 1회 읽고 새 행 1건만 큐잉
        s3.objects["n_data/n_raw/V9999.json"] = {"etag": "etag-a2", "body": profile(FIRST_ROW, SECOND_ROW)}
        third = scan_s3_prefix(self.db, s3, bucket="test-bucket", prefix="n_data/n_raw/")
        self.assertEqual(third["scanned"], 2)
        self.assertEqual(third["skipped"], 1)
        self.assertEqual(third["changed_profiles"], 1)
        self.assertEqual(third["queued_jobs"], 1)
        self.assertEqual(s3.get_calls, ["n_data/n_raw/V9999.json"])

    def test_scan_binds_existing_null_source_key_profile_without_requeueing(self):
        """기존 초기 적재 프로필(source_key=NULL)과 내용이 같으면 큐잉 없이 source_key·etag만 바인딩한다."""
        self.assertEqual(self.client.put(PROFILE_PATH, json=profile(FIRST_ROW)).status_code, 202)
        s3 = _FakeS3({"n_data/n_raw/V9999.json": {"etag": "etag-same", "body": profile(FIRST_ROW)}})

        first = scan_s3_prefix(self.db, s3, bucket="test-bucket", prefix="n_data/n_raw/")
        self.assertEqual(first["unchanged_profiles"], 1)
        self.assertEqual(first["changed_profiles"], 0)
        self.assertEqual(first["queued_jobs"], 0)

        # 다음 스캔부터는 get_object 없이 skipped
        s3.get_calls.clear()
        second = scan_s3_prefix(self.db, s3, bucket="test-bucket", prefix="n_data/n_raw/")
        self.assertEqual(second["skipped"], 1)
        self.assertEqual(s3.get_calls, [])

    def test_corrupt_file_is_isolated_and_manual_scan_endpoint_works(self):
        s3 = _FakeS3({
            "n_data/n_raw/00_broken.json": {"etag": "bad-1", "body": b"{not-json"},
            "n_data/n_raw/V9999.json": {"etag": "good-1", "body": profile(FIRST_ROW)},
        })

        # 버킷 미설정 시 503
        with patch.dict(os.environ, {"S3_BUCKET": "", "JEVE_S3_SCAN_BUCKET": "", "JEVE_RAW_BUCKET": ""}):
            resp_503 = self.client.post("/normalization/s3/scan")
        self.assertEqual(resp_503.status_code, 503)

        # 수동 스캔 엔드포인트 호출: 손상 파일 1건은 errors에 격리되고 정상 파일은 접수됨
        with patch.dict(os.environ, {"S3_BUCKET": "test-bucket", "JEVE_S3_SCAN_PREFIX": "n_data/n_raw/"}):
            with patch("app.s3_source.make_s3_client", return_value=s3):
                resp = self.client.post("/normalization/s3/scan")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["scanned"], 2)
        self.assertEqual(body["changed_profiles"], 1)
        self.assertEqual(body["queued_jobs"], 1)
        self.assertEqual(len(body["errors"]), 1)
        self.assertEqual(body["errors"][0]["key"], "n_data/n_raw/00_broken.json")
        self.assertTrue(s3.closed)

    def test_failed_etag_suppressed_until_changed_and_oversized_skipped(self):
        s3 = _FakeS3({
            "n_data/n_raw/00_huge.json": {"etag": "huge-1", "size": 6 * 1024 * 1024, "body": b"{}"},
            "n_data/n_raw/V9999.json": {"etag": "bad-1", "body": b"{broken"},
        })
        failed = {}

        # 1) 최초 스캔: huge는 get_object 없이 FileTooLarge, V9999는 JSONDecodeError로 기록
        first = scan_s3_prefix(self.db, s3, bucket="test-bucket", prefix="n_data/n_raw/", failed_versions=failed)
        self.assertEqual(s3.get_calls, ["n_data/n_raw/V9999.json"])
        self.assertEqual({(e["key"], e["error"]) for e in first["errors"]}, {
            ("n_data/n_raw/00_huge.json", "FileTooLarge"),
            ("n_data/n_raw/V9999.json", "JSONDecodeError"),
        })

        # 2) 같은 ETag로 재스캔: 둘 다 get_object 없이 skipped
        s3.get_calls.clear()
        second = scan_s3_prefix(self.db, s3, bucket="test-bucket", prefix="n_data/n_raw/", failed_versions=failed)
        self.assertEqual(second["skipped"], 2)
        self.assertEqual(second["errors"], [])
        self.assertEqual(s3.get_calls, [])

        # 3) V9999가 정상 JSON + 새 ETag로 수정되면 즉시 접수되고 failed 캐시에서 제거됨
        s3.objects["n_data/n_raw/V9999.json"] = {"etag": "fixed-2", "body": profile(FIRST_ROW)}
        third = scan_s3_prefix(self.db, s3, bucket="test-bucket", prefix="n_data/n_raw/", failed_versions=failed)
        self.assertEqual(third["changed_profiles"], 1)
        self.assertEqual(third["skipped"], 1)
        self.assertNotIn("s3://test-bucket/n_data/n_raw/V9999.json", failed)
