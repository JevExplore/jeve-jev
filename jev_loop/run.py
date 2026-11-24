"""여러 사람을 한 번에: 사람마다 이력을 과거순(row_id 순)으로 판정하고, 승인된 행을 참여로 묶는다.

    python3 -m jev_loop.run --sample --as-of 20261201          # 유형별 대표 행만 (먼저 시험)
    python3 -m jev_loop.run --as-of 20261201                   # 전체
    python3 -m jev_loop.run --people V0001 V0004 --dry-run     # Jev 없이 흐름만

결과: output/<이름>_rows.jsonl (행 판정, User2 카드 포함), output/<이름>_participations.jsonl (사람별 참여와 대기 행).
정답은 읽지 않는다. 채점은 python3 -m jev_loop.evaluate run output/<이름>_rows.jsonl
"""
import argparse
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from .data import OUTPUT_DIR, clean_text, find_profile, is_blank, load_env, lookup_key, parse_period, person_ids
from .field_pipeline import DEFAULT_THRESHOLD
from .jev_client import jev_client_from_env
from .participation import build_participations, is_approved
from .project_row import BRANCHES, as_of_date, load_resources, normalize_project_row
from .prompts import UNSURE

SAMPLE_PER_TYPE = 2


def quiet_dry_run(state, questions):
    """--dry-run: 요청을 보내지 않고 모든 질문에 판단 불가로 답한다."""
    return {question_id: {"choice": UNSURE, "probabilities": {UNSURE: 1.0}} for question_id in questions}


def row_types(row, profile, as_of, client_dictionary):
    """원천 칸만 보고 붙인 유형 (대표 행 고르기와 집계용, 정답 아님)."""
    period = parse_period(row.get("period"))
    types = []
    if period is None:
        types.append("기간 개월 수" if "개월" in (row.get("period") or "") else "기간 읽기 실패")
    elif period[0] < (profile.get("ax_start_year") or ""):
        types.append("입사 전")
    elif period[1] > as_of:
        types.append("예정 종료")
    client = row.get("client")
    types.append("고객사 빈칸" if is_blank(client) else "고객사 SK(주)" if "SK(주)" in client or "SK주식회사" in client
                 else "고객사 사전" if lookup_key(client) in client_dictionary else "고객사 사전 밖")
    tech, role = clean_text(row.get("tech") or ""), row.get("role") or ""
    if "&#" in (row.get("tech") or ""):
        types.append("기술 문자 참조")
    types.append("기술 루프" if re.search(r"\n|/(?! )|,(?! )", tech) else "기술 ;" if ";" in tech else "기술 조각")
    if ";" in role:
        types.append("역할 ;")
    if role.strip() in ("팀장", "Architect"):
        types.append("역할 정할 수 없음")
    return types


def split_pairs(profile):
    """프로젝트명이 같고 날짜가 이어지는 연속 두 행 (분할 의심, 원천만 보고)."""
    rows = profile["project"]
    for first, second in zip(rows, rows[1:]):
        a, b = parse_period(first.get("period")), parse_period(second.get("period"))
        if a and b and first.get("project_name") == second.get("project_name") and b[0] > a[1]:
            yield first["row_id"], second["row_id"]


def representative_rows(people, as_of, client_dictionary):
    """유형마다 앞에서 SAMPLE_PER_TYPE개 + 분할 의심 두 쌍. {person_id: [row_id, ...]}."""
    picked, count = {}, Counter()
    for person_id in people:
        profile = find_profile(person_id)
        for row in profile["project"]:
            for kind in row_types(row, profile, as_of, client_dictionary):
                if count[kind] < SAMPLE_PER_TYPE:
                    count[kind] += 1
                    picked.setdefault(person_id, set()).add(row["row_id"])
        for pair in split_pairs(profile):
            if count["분할 의심"] < SAMPLE_PER_TYPE:
                count["분할 의심"] += 1
                picked.setdefault(person_id, set()).update(pair)
    return {person_id: sorted(rows) for person_id, rows in picked.items()}, count


def run_person(person_id, row_ids, resources, ask_jev, threshold, as_of):
    profile = find_profile(person_id)
    rows = sorted((row for row in profile["project"] if row_ids is None or row["row_id"] in row_ids),
                  key=lambda row: row["row_id"])   # n_data는 row_id가 과거순
    results = []
    for row in rows:
        try:
            result = normalize_project_row(row, profile, resources, ask_jev, threshold=threshold, as_of=as_of)
        except Exception as error:   # 한 행이 실패해도 나머지 사람, 행은 계속 (오류는 행에 남김)
            result = {"row_id": row["row_id"], "error": "{}: {}".format(type(error).__name__, error)}
        results.append(result)
    finished = [result for result in results if "error" not in result]
    participations, pending = build_participations(finished)
    return results, {"person_id": person_id, "participations": participations, "pending_row_ids": pending}


def summarize_run(results, people_output, seconds):
    finished = [result for result in results if "error" not in result]
    cards, reasons, calls = Counter(), {branch: Counter() for branch in BRANCHES}, Counter()
    for result in finished:
        for branch, value in result["branches"].items():
            calls[branch] += value["calls"] if "calls" in value else value["trace"]["calls"]
            if value["issues"]:
                cards[branch] += 1
                reasons[branch].update(issue["reason"] for issue in value["issues"])
    approved = sum(is_approved(result) for result in finished)
    lines = ["행 {} (오류 {}), {:.0f}초, Jev 호출 {} {}".format(len(finished), len(results) - len(finished), seconds,
                                                         sum(calls.values()), dict(calls)),
             "자동 승인 행 {} ({:.1%}), User2 대기 행 {}".format(approved, approved / max(len(finished), 1),
                                                         len(finished) - approved),
             "User2 카드 (갈래별, 행 하나에 한 장) {} = 합계 {}".format(dict(cards), sum(cards.values()))]
    lines += ["  {} 이유 {}".format(branch, dict(reasons[branch])) for branch in BRANCHES if reasons[branch]]
    participations = sum(len(person["participations"]) for person in people_output)
    merged = sum(len(p["source_row_ids"]) > 1 for person in people_output for p in person["participations"])
    lines.append("승인 행으로 만든 참여 {}, 그중 여러 행을 묶은 참여 {}".format(participations, merged))
    return "\n".join(lines)


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="python3 -m jev_loop.run", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--people", nargs="+", help="사람 ID (기본: 전체)")
    parser.add_argument("--sample", action="store_true", help="유형별 대표 행만")
    parser.add_argument("--as-of", help="예정 종료를 가르는 기준일 YYYYMMDD (기본: JEVE_AS_OF 또는 오늘)")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    parser.add_argument("--workers", type=int, default=6, help="동시에 처리할 사람 수")
    parser.add_argument("--name", help="출력 파일 이름 (기본: run_날짜시각)")
    parser.add_argument("--dry-run", action="store_true", help="Jev를 부르지 않는다 (모든 질문에 판단 불가)")
    parsed = parser.parse_args(arguments)

    load_env()
    try:
        as_of = as_of_date(parsed.as_of)
    except ValueError as error:
        parser.error(str(error))
    resources = load_resources()
    ask_jev = quiet_dry_run if parsed.dry_run else jev_client_from_env()
    people = parsed.people or person_ids()
    selected = {person_id: None for person_id in people}
    if parsed.sample:
        selected, counts = representative_rows(people, as_of, resources["client_project"]["dictionary"] or {})
        print("대표 행 {}개 {}".format(sum(map(len, selected.values())), dict(counts)))
    name = parsed.name or time.strftime("run_%Y%m%d_%H%M")

    OUTPUT_DIR.mkdir(exist_ok=True)
    results, people_output, started = [], [], time.perf_counter()
    with ThreadPoolExecutor(parsed.workers) as pool, \
            (OUTPUT_DIR / "{}_rows.jsonl".format(name)).open("w", encoding="utf-8") as rows_file, \
            (OUTPUT_DIR / "{}_participations.jsonl".format(name)).open("w", encoding="utf-8") as people_file:
        jobs = pool.map(lambda item: run_person(item[0], item[1], resources, ask_jev, parsed.threshold, as_of),
                        selected.items())
        for person_results, person in jobs:   # 사람이 끝나는 대로 이어 쓴다 (중간에 멈춰도 앞사람 결과는 남는다)
            rows_file.writelines(json.dumps(item, ensure_ascii=False) + "\n" for item in person_results)
            people_file.write(json.dumps(person, ensure_ascii=False) + "\n")
            rows_file.flush(), people_file.flush()
            results += person_results
            people_output.append(person)
    print("기준일 {}, 기준 확률 {}, 모델 {} → output/{}_rows.jsonl".format(
        as_of, parsed.threshold, getattr(ask_jev, "served_model", None), name))
    print(summarize_run(results, people_output, time.perf_counter() - started))


if __name__ == "__main__":
    main()
