"""정규화 실행.

python3 -m normalizer.run            규칙 단계까지
python3 -m normalizer.run --judge    규칙으로 못 푼 것을 판정 모델(Jev)에 묻는다
python3 -m normalizer.run --ping     판정 모델 연결과 키 확인

입력 skeleton/raw, skeleton/master
출력 output/{id}.json (정규화 결과), output/trace/{id}.json (판정 근거),
     output/review/surfaces.json, rows.json (사람 확인 목록. 표기는 나온 횟수 순)
"""
import argparse
import json
import re
from collections import Counter
from pathlib import Path
from typing import Iterable, List

from .master import Master
from .models.jev import JevJudge, JudgeError, ping
from .paths import DICT_DIR, MASTER_DIR, OUTPUT_DIR, RAW_DIR, TRACE_DIR
from .pipeline import normalize_all
from .review import build_review

# person_id는 파일 이름이 된다. 경로 문자('/', '..')가 섞이면 출력 폴더 밖에 쓸 수 있어 이 모양만 받는다.
SAFE_ID = re.compile(r"[A-Za-z0-9_-]+")


def check_ids(outputs: List[dict]) -> None:
    """쓰기 전에 person_id(파일 이름 모양, 중복)와 row_id(전체에서 중복)를 확인한다. 하나라도 어긋나면 멈춘다."""
    seen = set()
    for person in outputs:
        pid = person.get("person_id")
        if not isinstance(pid, str) or not SAFE_ID.fullmatch(pid):
            raise SystemExit("person_id를 파일 이름으로 쓸 수 없습니다: {!r}".format(pid))
        # 맥·윈도는 파일 이름의 대소문자를 구분하지 않아 V0001과 v0001이 같은 파일이 된다
        if pid.casefold() in seen:
            raise SystemExit("person_id가 겹칩니다 (대소문자 무시, 한 사람의 결과가 다른 사람 것을 덮어씀): {}".format(pid))
        seen.add(pid.casefold())

    # 판정 단계와 사람 확인 목록은 전체 사람의 줄을 row_id 하나로 찾는다. 겹치면 다른 사람의 문맥이 섞인다
    rows = set()
    for person in outputs:
        for row in person.get("project") or []:
            if row.get("row_id") in rows:
                raise SystemExit("row_id가 겹칩니다 (전체에서 유일해야 함): {}".format(row.get("row_id")))
            rows.add(row.get("row_id"))


DICTIONARY_FILES = ("client.json", "tech.json", "role.json")


def check_dictionary(directory: Path) -> None:
    """별칭 사전은 정식 입력이다. 빠지면 처리율만 조용히 떨어지므로 실행 전에 멈춘다."""
    missing = [name for name in DICTIONARY_FILES if not (directory / name).exists()]
    if missing:
        raise SystemExit("별칭 사전이 없습니다: {} ({})".format(directory, ", ".join(missing)))


def remove_stale(directory: Path, keep: Iterable[str]) -> int:
    """이번 원천에 없는 사람의 결과 파일을 지운다. 원천에서 빠진 사람의 예전 결과가 남지 않게 한다."""
    keep = set(keep)
    removed = 0
    for path in directory.glob("*.json"):
        if path.stem not in keep:
            path.unlink()
            removed += 1
    return removed


def _write(path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")


def _run(use_judge: bool) -> None:
    check_dictionary(DICT_DIR)
    judge = JevJudge.from_env() if use_judge else None
    master = Master(MASTER_DIR, DICT_DIR)
    raws = []
    for path in sorted(RAW_DIR.glob("*.json")):
        with path.open(encoding="utf-8") as f:
            raws.append(json.load(f))
    if not raws:
        raise SystemExit("원문이 없습니다: {}".format(RAW_DIR))
    check_ids(raws)                 # 판정 모델을 부르기 전에 확인한다

    outputs, traces, summary = normalize_all(raws, master, judge)
    stages = Counter()
    for person, trace in zip(outputs, traces):
        _write(OUTPUT_DIR / "{}.json".format(person["person_id"]), person)
        _write(TRACE_DIR / "{}.json".format(person["person_id"]), trace)
        stages.update((t["field"], t["stage"]) for t in trace)

    surfaces, review_rows = build_review(outputs, traces, master)
    _write(OUTPUT_DIR / "review" / "surfaces.json", surfaces)
    _write(OUTPUT_DIR / "review" / "rows.json", review_rows)
    keep = {p["person_id"] for p in outputs}
    stale = remove_stale(OUTPUT_DIR, keep) + remove_stale(TRACE_DIR, keep)

    rows = [r for p in outputs for r in p["project"]]
    print("{}명, {}줄 (원천 {}행)".format(len(outputs), len(rows), sum(len(r["project"]) for r in raws)))
    print("{:<8} {:>6} {:>6} {:>8} {:>6}".format("칸", "규칙", "모델", "사람확인", "미판정"))
    for field in ("domain", "client", "role", "tech", "project"):
        print("{:<8} {:>6} {:>6} {:>8} {:>6}".format(
            field, stages[(field, "rule")], stages[(field, "model")], stages[(field, "review")], stages[(field, "pending")]))
    for key, value in summary.items():
        print("{}: {}".format(key, value))
    kinds = Counter(r["kind"] for r in review_rows)
    print("사람 확인: 표기 {}개 ({}조각), 프로젝트 {}줄, 역할 여럿 {}줄".format(
        len(surfaces), sum(s["count"] for s in surfaces), kinds["project"], kinds["role_multiple"]))
    if judge:
        print("판정 모델: " + judge.summary())
    if stale:
        print("원천에 없는 사람의 예전 결과 {}개를 지움".format(stale))
    print("별칭 사전: {} (버전 {})".format(DICT_DIR, master.dictionary_version))
    print("출력 위치: {}".format(OUTPUT_DIR))


def main() -> None:
    parser = argparse.ArgumentParser(description="정규화 파이프라인")
    parser.add_argument("--judge", action="store_true", help="못 푼 것을 판정 모델에 묻는다")
    parser.add_argument("--ping", action="store_true", help="판정 모델 연결과 키를 확인한다")
    args = parser.parse_args()
    try:
        if args.ping:
            answers = ping()
            print("연결 성공")
            print(json.dumps(answers, ensure_ascii=False, indent=2))
        else:
            _run(args.judge)
    except JudgeError as error:
        raise SystemExit("실패: {}".format(error)) from error


if __name__ == "__main__":
    main()
