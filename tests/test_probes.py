"""배포 안전장치: live 모드 내부 토큰 필수, /ready DB 확인, 워커 heartbeat (#66). DB 없이 돈다."""
import os
import tempfile
import time
import unittest
from contextlib import contextmanager
from importlib.util import find_spec
from unittest.mock import patch

if find_spec("fastapi") and find_spec("psycopg") and (find_spec("httpx") or find_spec("httpx2")):
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.workers import touch_heartbeat
else:
    TestClient = None


class FakeDb:
    def __init__(self, *, reachable=True):
        self.reachable = reachable

    def initialize(self):
        pass

    def close(self):
        pass

    @contextmanager
    def transaction(self, *, write=True):
        if not self.reachable:
            raise OSError("DB에 못 붙음")

        class Connection:
            def execute(self, _sql):
                class Cursor:
                    def fetchone(self):
                        return (1,)
                return Cursor()

        yield Connection()


@unittest.skipUnless(TestClient, "fastapi, psycopg, httpx가 필요함")
class ProbeTest(unittest.TestCase):
    def test_live_mode_refuses_to_start_without_internal_token(self):
        with patch.dict(os.environ, {"JEVE_API_MODE": "live", "INTERNAL_API_TOKEN": ""}):
            with self.assertRaises(RuntimeError):
                with TestClient(create_app(db=FakeDb(), get_resources=lambda: {})):
                    pass

    def test_unset_mode_defaults_to_live_and_refuses_without_token(self):
        with patch.dict(os.environ, {"INTERNAL_API_TOKEN": ""}):
            os.environ.pop("JEVE_API_MODE", None)
            with self.assertRaises(RuntimeError):
                with TestClient(create_app(db=FakeDb(), get_resources=lambda: {})):
                    pass

    def test_live_mode_starts_with_internal_token(self):
        with patch.dict(os.environ, {"JEVE_API_MODE": "live", "INTERNAL_API_TOKEN": "secret"}):
            with TestClient(create_app(db=FakeDb(), get_resources=lambda: {})) as client:
                self.assertEqual(client.get("/reviews").status_code, 401)

    def test_demo_mode_without_token_only_warns(self):
        with patch.dict(os.environ, {"JEVE_API_MODE": "demo", "INTERNAL_API_TOKEN": ""}):
            with TestClient(create_app(db=FakeDb(), get_resources=lambda: {})) as client:
                self.assertEqual(client.get("/health").status_code, 200)

    def test_ready_checks_db_and_skips_token(self):
        with TestClient(create_app(db=FakeDb(), get_resources=lambda: {}, internal_token="secret")) as client:
            self.assertEqual(client.get("/ready").status_code, 200)
        with TestClient(create_app(db=FakeDb(reachable=False), get_resources=lambda: {}, internal_token="secret")) as client:
            self.assertEqual(client.get("/ready").status_code, 503)
            self.assertEqual(client.get("/health").status_code, 200)   # liveness는 DB와 상관없음

    def test_heartbeat_refreshes_file_time(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "heartbeat")
            touch_heartbeat(path)
            os.utime(path, (time.time() - 3600, time.time() - 3600))
            touch_heartbeat(path)
            self.assertLess(time.time() - os.path.getmtime(path), 60)


if __name__ == "__main__":
    unittest.main()
