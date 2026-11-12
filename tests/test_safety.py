"""데이터 없이 도는 테스트: 채점의 분모, 출력 파일 정리, person_id 검증, Jev 주소 검증."""
import json
import os
import tempfile
import threading
import unicodedata
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from normalizer.config import load_env
from normalizer.models.jev import JevJudge, JudgeError, check_base_url
from normalizer.paths import _resolve
from normalizer.run import check_ids, remove_stale
from normalizer.score import score_dirs


def _row(row_id, tech="S0001"):
    return {"row_id": row_id, "pre_hire": False, "project_id": "P0001", "program_id": None,
            "domain_id": "D0001", "client_id": "C0001", "role_id": "R0001", "tech_ids": [tech],
            "period_start": "20250101", "period_end": "20251231"}


def _person(pid, rows):
    return {"person_id": pid, "project": rows, "held_tech": []}


def _dump(directory: Path, pid: str, data: dict) -> None:
    with (directory / "{}.json".format(pid)).open("w", encoding="utf-8") as f:
        json.dump(data, f)


class ScoreDenominatorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.gold = Path(self.tmp.name) / "gold"
        self.out = Path(self.tmp.name) / "out"
        self.gold.mkdir()
        self.out.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_row_lowers_processing_rate(self):
        """정답 2줄 중 1줄만 출력되면 처리율은 50%다 (100%가 아니다)."""
        _dump(self.gold, "V0001", _person("V0001", [_row("V0001-001"), _row("V0001-002", "S0002")]))
        _dump(self.out, "V0001", _person("V0001", [_row("V0001-001")]))
        score = score_dirs(self.out, self.gold)
        self.assertEqual((score.lines, score.missing, score.clean), (2, 1, 1))
        for key in ("project", "client", "role", "domain"):
            c = score.s[key]
            self.assertEqual((c["correct"], c["total"]), (1, 2), key)
        tech = score.s["tech"]
        self.assertEqual((tech["tp"], tech["gold"], tech["decided"] + tech["pending"] + tech["missing"]), (1, 2, 2))
        self.assertEqual(score.s["period_start"]["total"], 2)
        self.assertIn("V0001-002: 출력 없음", score.errors)

    def test_surplus_rows_are_counted(self):
        """중복 줄, 정답에 없는 row_id, 정답에 없는 사람은 남는 줄로 센다."""
        _dump(self.gold, "V0001", _person("V0001", [_row("V0001-001")]))
        _dump(self.out, "V0001", _person("V0001", [_row("V0001-001"), _row("V0001-001"), _row("V0001-009")]))
        _dump(self.out, "V0999", _person("V0999", [_row("V0999-001")]))
        score = score_dirs(self.out, self.gold)
        self.assertEqual((score.lines, score.clean), (1, 1))
        self.assertEqual(score.surplus, 3)
        self.assertLess(score.clean, score.lines + score.surplus)    # 만점이 아니다

    def test_extra_person_held_tech_lowers_precision(self):
        _dump(self.gold, "V0001", _person("V0001", [_row("V0001-001")]))
        _dump(self.out, "V0001", _person("V0001", [_row("V0001-001")]))
        extra = _person("V0999", [])
        extra["held_tech"] = [{"tech_id": "S0001", "proficiency": "하", "project_count": 0, "declared": True}]
        _dump(self.out, "V0999", extra)
        c = score_dirs(self.out, self.gold).s["held_tech"]
        self.assertEqual((c["tp"], c["out"]), (0, 1))                # 정밀도 0/1

    def test_identical_dirs_have_no_surplus(self):
        _dump(self.gold, "V0001", _person("V0001", [_row("V0001-001"), _row("V0001-002")]))
        score = score_dirs(self.gold, self.gold)
        self.assertEqual((score.missing, score.surplus, score.clean, score.lines), (0, 0, 2, 2))
        self.assertEqual(score.errors, [])


class OutputFileTest(unittest.TestCase):
    def test_remove_stale_keeps_current_people_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for pid in ("V0001", "V0002", "V0003"):
                _dump(out, pid, {})
            (out / "review").mkdir()                        # 하위 폴더는 건드리지 않는다
            removed = remove_stale(out, {"V0001", "V0002"})
            self.assertEqual(removed, 1)
            self.assertEqual(sorted(p.name for p in out.iterdir()), ["V0001.json", "V0002.json", "review"])

    def test_check_ids(self):
        check_ids([{"person_id": "V0001"}, {"person_id": "EMP_12-3"}])
        for bad in ("../V0001", "/tmp/x", "a/b", "a\\b", "..", "", None, 1):
            with self.assertRaises(SystemExit, msg=repr(bad)):
                check_ids([{"person_id": "V0001"}, {"person_id": bad}])

    def test_duplicate_ids_are_rejected(self):
        with self.assertRaises(SystemExit):
            check_ids([{"person_id": "V0001"}, {"person_id": "V0002"}, {"person_id": "V0001"}])
        with self.assertRaises(SystemExit):                          # 대소문자만 달라도 같은 파일
            check_ids([{"person_id": "V0001"}, {"person_id": "v0001"}])


class EnvTest(unittest.TestCase):
    def test_trailing_comment_is_not_part_of_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("JEV_API_KEY=abc  # 키\nJEV_MODEL=jev-1.14          # 고정\n"
                            "JEVE_DATA_DIR=              # 기본값 사용\n# JEV_BASE_URL=http://x\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=True):
                env = load_env(path)
        self.assertEqual(env["JEV_API_KEY"], "abc")
        self.assertEqual(env["JEV_MODEL"], "jev-1.14")
        self.assertNotIn("JEVE_DATA_DIR", env)                     # 빈 값은 기본값으로
        self.assertEqual(env["JEV_BASE_URL"], "https://api.typesafe.ai")

    def test_hash_inside_quotes_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text('JEVE_DATA_DIR="/data/team #1"  # 설명\nJEV_MODEL=\'jev-1.14\'\n', encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=True):
                env = load_env(path)
        self.assertEqual(env["JEVE_DATA_DIR"], "/data/team #1")
        self.assertEqual(env["JEV_MODEL"], "jev-1.14")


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


class ResolvePathTest(unittest.TestCase):
    """맥의 한글 폴더 이름(NFD)을 NFC로 적은 경로로 찾는다. 상대경로의 첫 폴더도 맞춘다."""

    def test_relative_and_absolute(self):
        with tempfile.TemporaryDirectory() as tmp:
            nfd = Path(tmp) / unicodedata.normalize("NFD", "데이터") / "skeleton"
            nfd.mkdir(parents=True)
            want = unicodedata.normalize("NFC", "데이터")
            # 맥(APFS)은 NFC로 적어도 같은 폴더라 그대로 돌려준다. 글자 대신 같은 폴더인지 본다
            self.assertTrue(os.path.samefile(_resolve(Path(tmp) / want / "skeleton"), nfd))   # 절대경로
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                self.assertTrue(os.path.samefile(_resolve(Path(want) / "skeleton"), nfd))     # 상대경로
            finally:
                os.chdir(cwd)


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
