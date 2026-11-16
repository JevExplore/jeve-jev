"""평가용: sample370.json의 이력을 한 칸 기준으로 돌리고 정답(normalized)과 대조한다.

정답은 이 파일에서만 읽는다. 파이프라인 판단에는 쓰지 않는다.

    python3 -m jev_loop.evaluation.run_sample tech
    python3 -m jev_loop.evaluation.run_sample role en
"""
import json
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import prompts
from ..data import find_row, read_json
from ..jev_client import jev_client_from_env
from ..project_row import load_field_resources, normalize_field_card
from ..settings import OUTPUT_DIR, data_dir, load_env

SAMPLE_PATH = Path(__file__).resolve().parent / "sample370.json"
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


def main(arguments=None):
    arguments = arguments if arguments is not None else sys.argv[1:]
    if not arguments or arguments[0] not in ("tech", "role"):
        sys.exit("사용법: python3 -m jev_loop.evaluation.run_sample tech|role [ko|en]")
    field = arguments[0]
    prompts.set_language(arguments[1] if len(arguments) > 1 else "ko")
    load_env()
    resources = load_field_resources((field,))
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
