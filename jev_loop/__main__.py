"""이력 한 건을 세 갈래로 정규화해 출력한다.

사용 예
    python3 -m jev_loop V0001-002
    python3 -m jev_loop V0001-002 V0098-009 --field tech
    python3 -m jev_loop V0001-002 --json
"""
import argparse
import json
import sys

from . import prompts
from .data import FIELDS, find_row
from .field_pipeline import DEFAULT_MAXIMUM_ROUNDS, DEFAULT_THRESHOLD
from .jev_client import jev_client_from_env
from .project_row import load_field_resources, normalize_project_row
from .settings import load_env

PATH_NAMES = {"loop": "루프", "piece_loop": "조각루프"}


def format_card(card):
    """기술 또는 역할 카드 하나를 사람이 읽는 줄로."""
    lines = ["  [{}] 원문: {}  (Jev {}회)".format(card["field"], card["raw"], card["trace"]["calls"])]
    for step in card["trace"]["steps"]:
        if step["path"] == "dict":
            lines.append("    사전   {} → {}".format(step["text"], step["id"]))
        elif step["path"] == "piece":
            lines.append("    조각   {} → {} (p={}), 개수 {} (p={}){}".format(
                step["text"], step["choice"], step["prob"], step["count"], step["count_prob"],
                " → 루프" if step.get("then") else ""))
        elif step["path"] in PATH_NAMES:
            lines.append("    {}  {} → {}".format(PATH_NAMES[step["path"]], step["text"], step["status"]))
            for round_record in step["rounds"]:
                lines.append("       {round:>2}회차 [{mode}] → {choice} (p={prob})".format(**round_record))
        else:
            lines.append("    {}".format(step["path"]))
    lines.append("    확정: {}".format([item["id"] + " " + item["name"] for item in card["confirmed"]]))
    for issue in card["issues"]:
        candidate_text = ", ".join("{} {}".format(item["name"], item["prob"]) for item in issue["candidates"])
        signal_text = ", ".join("{} {}".format(label, value) for label, value in issue.get("signals", {}).items())
        lines.append("    검토 {} [{}] 후보: {} | 신호: {}".format(
            issue["reason"], issue["target"], candidate_text, signal_text))
    if card["dropped"]:
        lines.append("    버림: {}".format(card["dropped"]))
    return "\n".join(lines)


def format_project_row(result):
    common = result["common"]
    lines = ["{}  기간 {} ~ {}{}".format(result["row_id"], common["period_start"], common["period_end"],
                                       "  (입사 전)" if common["is_before_joining"] else "")]
    client_project = result["branches"]["client_project"]
    lines.append("  [client_project] {} / {} → {}".format(
        client_project["client"], client_project["project_name"], client_project["status"]))
    for name, branch in result["branches"].items():
        if name != "client_project":
            lines.append(format_card(branch))
    return "\n".join(lines)


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="python3 -m jev_loop", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("row_ids", nargs="+", help="예: V0001-002")
    parser.add_argument("--field", choices=sorted(FIELDS), help="한 갈래만 돌린다 (기본: 기술과 역할 모두)")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    parser.add_argument("--max-rounds", type=int, default=DEFAULT_MAXIMUM_ROUNDS)
    parser.add_argument("--no-dictionary", action="store_true", help="사전을 쓰지 않는다")
    parser.add_argument("--lang", choices=prompts.LANGUAGES, default="ko", help="지시문 언어")
    parser.add_argument("--json", action="store_true", help="결과를 JSON으로 출력")
    parsed = parser.parse_args(arguments)

    prompts.set_language(parsed.lang)
    load_env()
    fields = (parsed.field,) if parsed.field else ("tech", "role")
    resources = load_field_resources(fields, use_dictionary=not parsed.no_dictionary)
    ask_jev = jev_client_from_env()
    for row_id in parsed.row_ids:
        row, profile = find_row(row_id)
        result = normalize_project_row(row, profile, resources, ask_jev, fields,
                                       parsed.threshold, parsed.max_rounds)
        if parsed.json:
            print(json.dumps(result, ensure_ascii=False, indent=1))
        else:
            print(format_project_row(result))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError) as error:
        sys.exit("실패: {}".format(error))
