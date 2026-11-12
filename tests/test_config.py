"""설정과 경로: .env 읽기, 한글 경로(NFC/NFD) 찾기. 데이터 없이 돈다."""
import os
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from normalizer.config import load_env
from normalizer.paths import _resolve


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


if __name__ == "__main__":
    unittest.main()
