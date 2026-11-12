"""실행: person_id·row_id 검사와 예전 결과 정리. 데이터 없이 돈다."""
import json
import tempfile
import unittest
from pathlib import Path

from normalizer.run import DICTIONARY_FILES, check_dictionary, check_ids, remove_stale


def _dump(directory: Path, pid: str, data: dict) -> None:
    with (directory / "{}.json".format(pid)).open("w", encoding="utf-8") as f:
        json.dump(data, f)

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

    def test_missing_dictionary_stops_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            with self.assertRaises(SystemExit):                      # 폴더는 있는데 파일이 없음
                check_dictionary(d)
            for name in DICTIONARY_FILES[:2]:
                (d / name).write_text("{}", encoding="utf-8")
            with self.assertRaises(SystemExit):                      # 하나 빠짐
                check_dictionary(d)
            (d / DICTIONARY_FILES[2]).write_text("{}", encoding="utf-8")
            check_dictionary(d)                                       # 다 있으면 통과
            with self.assertRaises(SystemExit):
                check_dictionary(d / "없는폴더")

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

    def test_row_id_must_be_unique_across_people(self):
        check_ids([{"person_id": "V0001", "project": [{"row_id": "V0001-001"}]},
                   {"person_id": "V0002", "project": [{"row_id": "V0002-001"}]}])
        with self.assertRaises(SystemExit):
            check_ids([{"person_id": "V0001", "project": [{"row_id": "R-001"}]},
                       {"person_id": "V0002", "project": [{"row_id": "R-001"}]}])


if __name__ == "__main__":
    unittest.main()
