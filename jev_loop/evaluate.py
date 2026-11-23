"""평가용. 정답은 이 파일에서만 읽는다. 파이프라인 판단에는 쓰지 않는다.

    python3 -m jev_loop.evaluate tech                       # sample370.json을 한 칸 기준으로 돌리고 normalized와 대조
    python3 -m jev_loop.evaluate role en
    python3 -m jev_loop.evaluate run output/X_rows.jsonl     # jev_loop.run 결과를 n_data 정답(gold/)과 대조
"""
import json
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from . import prompts
from .data import OUTPUT_DIR, PACKAGE_DIR, data_dir, find_profile, find_row, load_env, read_json, subdir
from .jev_client import jev_client_from_env
from .project_row import load_resources, normalize_field_card

SAMPLE_PATH = PACKAGE_DIR / "sample370.json"
WORKER_COUNT = 8


def load_gold(field):
    gold = {}
    for path in sorted((data_dir() / "normalized").glob("V*.json")):
        for row in read_json(path)["project"]:
            gold[row["row_id"]] = set(row[field + "_ids"])
    return gold


def summarize(cards, gold):
    total, by_gold_count, reasons, wrong, lost = Counter(), defaultdict(Counter), Counter(), Counter(), Counter()
    for card in cards:
        answer = gold[card["row_id"]]
        confirmed = {item["id"] for item in card["confirmed"]}
        in_card = set()
        for issue in card["issues"]:
            reasons[issue["reason"]] += 1
            in_card |= {item["id"] for item in issue["candidates"]}
            if issue.get("picked"):
                in_card.add(issue["picked"]["id"])
        row_count = Counter(rows=1, gold=len(answer), correct=len(confirmed & answer),
                            wrong=len(confirmed - answer), in_card=len((answer - confirmed) & in_card),
                            lost=len(answer - confirmed - in_card), review=int(card["is_review_needed"]),
                            clean=int(confirmed == answer and not card["is_review_needed"]),
                            calls=card["trace"]["calls"])
        total.update(row_count)
        by_gold_count[len(answer)].update(row_count)
        for item in card["confirmed"]:
            if item["id"] not in answer:
                wrong[(card["raw"], item["name"], item.get("via"))] += 1
        for answer_id in answer - confirmed - in_card:
            lost[(card["raw"], answer_id)] += 1

    rows = max(total["rows"], 1)
    lines = [
        "정답 {}: 확정 {} ({:.1%}), 틀린 확정 {}, 카드 후보 안 {}, 카드에도 없음 {}".format(
            total["gold"], total["correct"], total["correct"] / max(total["gold"], 1), total["wrong"],
            total["in_card"], total["lost"]),
        "검토 없이 완전 {:.1%}, 카드 행 {:.1%}, 호출 {} (행당 {:.2f})".format(
            total["clean"] / rows, total["review"] / rows, total["calls"], total["calls"] / rows),
        "검토 이유 {}".format(dict(reasons)),
    ]
    for count in sorted(by_gold_count):
        part = by_gold_count[count]
        lines.append("  {}개: {}행, 확정 {:.1%}, 틀림 {}, 놓침 {}, 완전 {:.1%}, 카드 {:.1%}".format(
            count, part["rows"], part["correct"] / max(part["gold"], 1), part["wrong"], part["lost"],
            part["clean"] / part["rows"], part["review"] / part["rows"]))
    lines.append("틀린 확정 {}".format(wrong.most_common(15)))
    lines.append("카드에도 없음 {}".format(lost.most_common(15)))
    return "\n".join(lines)


def read_jsonl(path):
    with open(path, encoding="utf-8") as lines:
        return [json.loads(line) for line in lines if line.strip()]


def evaluate_run(rows_path, as_of="20261201"):
    """jev_loop.run 결과(행, 참여)를 n_data 정답(gold_rows, gold_participation)과 대조한 글."""
    from .run import row_types   # 유형은 원천 칸만 보고 붙인다
    results = [result for result in read_jsonl(rows_path) if "error" not in result]
    gold_rows = {row["row_id"]: row for row in read_jsonl(subdir("gold") / "gold_rows.jsonl")}
    profiles = {}
    contract, by_type, wrong = Counter(), defaultdict(Counter), Counter()
    period = Counter()
    for result in results:
        gold, branch = gold_rows[result["row_id"]], result["branches"]["client_project"]
        person_id = result["row_id"].split("-")[0]
        profile = profiles.setdefault(person_id, find_profile(person_id))
        row = next(item for item in profile["project"] if item["row_id"] == result["row_id"])
        if branch["issues"]:
            outcome = "카드"
            candidates = {item["id"] for issue in branch["issues"] for item in issue.get("candidates", [])}
            candidates |= {issue["picked"]["id"] for issue in branch["issues"] if issue.get("picked")}
            if gold["project_id"] in candidates:
                contract["카드 후보 안에 정답"] += 1
        else:
            right = all(branch[key] == gold[key] for key in ("project_id", "client_id", "pre_hire"))
            outcome = "자동 맞음" if right else "자동 틀림"
            if not right:
                wrong[(row["client"], row["project_name"][:30], branch["project_id"], gold["project_id"])] += 1
        contract[outcome] += 1
        for kind in row_types(row, profile, as_of, {}):
            if not kind.startswith("고객사 사전") and not kind.startswith("기술") and not kind.startswith("역할"):
                by_type[kind][outcome] += 1
        common = result["common"]
        period["맞음" if (common["period_start"], common["period_end"], common["duration_months"],
                         common["period_end_type"]) == (gold["period_start"], gold["period_end"],
                                                        gold["duration_months"], gold["period_end_type"]) else "다름"] += 1
    lines = ["[기간 파싱] {}".format(dict(period)),
             "[계약 갈래] 행 {}: {}".format(len(results), dict(contract))]
    lines += ["  {}: {}".format(kind, dict(count)) for kind, count in sorted(by_type.items())]
    lines.append("  틀린 자동 확정 {}".format(wrong.most_common(8)))
    for field in ("tech", "role"):
        cards = [result["branches"][field] for result in results]
        lines.append("[{} 갈래]".format(field))
        lines.append(summarize(cards, {row_id: set(row[field + "_ids"]) for row_id, row in gold_rows.items()}))

    participations_path = str(rows_path).replace("_rows.jsonl", "_participations.jsonl")
    gold_groups = defaultdict(list)
    for group in read_jsonl(subdir("gold") / "gold_participation.jsonl"):
        gold_groups[group["person_id"]].append(group)
    merge = Counter()
    for person in read_jsonl(participations_path):
        done = {result["row_id"] for result in results if result["row_id"].startswith(person["person_id"] + "-")}
        made = {tuple(group["source_row_ids"]): group for group in person["participations"]}
        for group in gold_groups[person["person_id"]]:
            rows = tuple(group["source_row_ids"])
            if not set(rows) <= done or set(rows) & set(person["pending_row_ids"]):
                continue
            merge["정답 참여 (행이 모두 승인)"] += 1
            if rows in made:
                merge["묶음 같음"] += 1
                if made[rows]["project_id"] == group["project_id"]:
                    merge["묶음과 프로젝트 같음"] += 1
    lines.append("[참여 묶음] {}".format(dict(merge)))
    return "\n".join(lines)


def main(arguments=None):
    arguments = arguments if arguments is not None else sys.argv[1:]
    if len(arguments) >= 2 and arguments[0] == "run":
        print(evaluate_run(arguments[1], arguments[2] if len(arguments) > 2 else "20261201"))
        return
    if not arguments or arguments[0] not in ("tech", "role"):
        sys.exit("사용법: python3 -m jev_loop.evaluate tech|role [ko|en] 또는 run output/X_rows.jsonl [기준일]")
    field = arguments[0]
    prompts.set_language(arguments[1] if len(arguments) > 1 else "ko")
    load_env()
    resources = load_resources((field,))
    ask_jev = jev_client_from_env()
    sample = read_json(SAMPLE_PATH)

    def work(row_id):
        row, profile = find_row(row_id)
        started = time.perf_counter()
        try:
            card = normalize_field_card(field, row, profile, resources, ask_jev)
        except ValueError as error:
            return {"row_id": row_id, "error": str(error)}
        card["seconds"] = round(time.perf_counter() - started, 2)
        card["tag"] = sample["tags"][row_id]
        return card

    started = time.perf_counter()
    with ThreadPoolExecutor(WORKER_COUNT) as pool:
        cards = list(pool.map(work, sample["row_ids"]))
    OUTPUT_DIR.mkdir(exist_ok=True)
    output_path = OUTPUT_DIR / "sample_{}_{}.jsonl".format(field, prompts.language)
    output_path.write_text("".join(json.dumps(card, ensure_ascii=False) + "\n" for card in cards),
                           encoding="utf-8")

    errors = [card for card in cards if "error" in card]
    finished = [card for card in cards if "error" not in card]
    print("{} {} | {}행, 오류 {}, {:.0f}초, 모델 {} → {}".format(
        field, prompts.language, len(finished), len(errors), time.perf_counter() - started,
        ask_jev.served_model, output_path))
    print(summarize(finished, load_gold(field)))
    if errors:
        print("오류 {}".format(Counter(card["error"] for card in errors)))


if __name__ == "__main__":
    main()
