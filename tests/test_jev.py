"""Jev 호출: 주소 검사, 리다이렉트 차단, 판정 기록. 실제 API 대신 로컬 서버를 쓴다."""
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from normalizer.models.jev import DecisionCache, JevJudge, JudgeError, check_base_url


class JevUrlTest(unittest.TestCase):
    def test_https_and_local_http_are_allowed(self):
        for url in ("https://api.typesafe.ai", "http://localhost:8000", "http://127.0.0.1:9000/"):
            check_base_url(url)

    def test_remote_http_is_rejected(self):
        for url in ("http://api.typesafe.ai", "ftp://api.typesafe.ai", "api.typesafe.ai", "https://"):
            with self.assertRaises(JudgeError, msg=url):
                check_base_url(url)
        with self.assertRaises(JudgeError):
            JevJudge("key", "http://api.typesafe.ai", "jev-latest")

class DecisionCacheTest(unittest.TestCase):
    def test_broken_line_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "judgments.jsonl"
            path.write_text('{"key": "a", "answer": 1}\n{"key": "b", "answ\n{"key": "c", "answer": 3}\n',
                            encoding="utf-8")
            cache = DecisionCache(path)
        self.assertEqual(sorted(cache.records), ["a", "c"])
        self.assertEqual(cache.broken, 1)

class _Redirect(BaseHTTPRequestHandler):
    def do_POST(self):
        self.send_response(302)
        self.send_header("Location", "http://127.0.0.2:1/steal")
        self.end_headers()

    def log_message(self, *args):
        pass

class JevRedirectTest(unittest.TestCase):
    def test_redirect_is_not_followed(self):
        server = HTTPServer(("127.0.0.1", 0), _Redirect)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            judge = JevJudge("secret", "http://127.0.0.1:{}".format(server.server_port), "jev-latest")
            with self.assertRaises(JudgeError) as ctx:
                judge.ask({}, {"q": {"type": "choice", "criteria": {"a": None}}})
            self.assertIn("302", str(ctx.exception))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
