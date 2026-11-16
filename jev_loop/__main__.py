"""이력 한 건을 세 갈래(고객사→프로젝트, 기술, 역할)로 정규화해 출력한다.

사용 예
    python3 -m jev_loop V0001-002
    python3 -m jev_loop V0001-002 V0098-009 --branch tech
    python3 -m jev_loop V0001-002 --json
    python3 -m jev_loop V0001-002 --dry-run          # Jev를 부르지 않고 보낼 요청만 출력
"""
import argparse
import json
import sys
import threading

from . import prompts
from .data import find_row
from .field_pipeline import DEFAULT_MAXIMUM_ROUNDS, DEFAULT_THRESHOLD
from .jev_client import jev_client_from_env
from .project_row import BRANCHES, CLIENT_PROJECT, load_resources, normalize_project_row
from .prompts import UNSURE
from .settings import load_env

PATH_NAMES = {"loop": "루프", "piece_loop": "조각루프"}
PRINT_LOCK = threading.Lock()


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
    lines.extend(format_issues(card["issues"]))
    if card["dropped"]:
        lines.append("    버림: {}".format(card["dropped"]))
    return "\n".join(lines)


def format_issues(issues):
    lines = []
    for issue in issues:
        candidate_text = ", ".join("{} {}".format(item["name"], item["prob"]) for item in issue["candidates"])
        signal_text = ", ".join("{} {}".format(label, value) for label, value in issue.get("signals", {}).items())
        field = issue.get("field")
        lines.append("    검토 {}{} [{}] 후보: {} | 신호: {}".format(
            field + " " if field else "", issue["reason"], issue["target"], candidate_text, signal_text))
    return lines


def format_client_project(result):
    lines = ["  [client_project] 고객사 {} ({}), 프로젝트 {} ({}), 프로그램 {}, 도메인 {}  (Jev {}회)".format(
        result["client_id"], result["via"].get("client", "-"), result["project_id"],
        result["via"].get("project", "-"), result["program_id"], result["domain_id"], result["calls"])]
    for step in result["steps"]:
        if step["field"] == "client":
            lines.append("    고객사 {} → {} {}".format(step["text"], step.get("path"),
                                                   step.get("choice", "") or ""))
        else:
            lines.append("    프로젝트 후보 {}개 ({}) → {} (p={})".format(
                step.get("candidates"), step.get("scope"), step.get("choice"), step.get("prob")))
    lines.extend(format_issues(result["issues"]))
    return "\n".join(lines)


def format_project_row(result):
    common = result["common"]
    lines = ["{}  기간 {} ~ {}{}".format(result["row_id"], common["period_start"], common["period_end"],
                                       "  (입사 전)" if common["is_before_joining"] else "")]
    for name, branch in result["branches"].items():
        lines.append(format_client_project(branch) if name == CLIENT_PROJECT else format_card(branch))
    return "\n".join(lines)


def dry_run_jev(state, questions):
    """요청 본문을 출력하고 모든 질문에 판단 불가로 답한다. 보기는 개수와 앞 3개만 보여 준다."""
    shown = {}
    for question_id, question in questions.items():
        criteria = question.get("criteria") or {}
        shown[question_id] = dict(question, criteria="{}개: {} ...".format(len(criteria), list(criteria)[:3]))
    with PRINT_LOCK:
        print(json.dumps({"state": state, "questions": shown}, ensure_ascii=False, indent=1))
    return {question_id: {"choice": UNSURE, "probabilities": {UNSURE: 1.0}} for question_id in questions}


dry_run_jev.served_model = None


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="python3 -m jev_loop", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("row_ids", nargs="+", help="예: V0001-002")
    parser.add_argument("--branch", choices=BRANCHES, help="한 갈래만 돌린다 (기본: 세 갈래 모두)")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    parser.add_argument("--max-rounds", type=int, default=DEFAULT_MAXIMUM_ROUNDS)
    parser.add_argument("--no-dictionary", action="store_true", help="사전을 쓰지 않는다")
    parser.add_argument("--no-achievement", action="store_true", help="프로젝트 판단 state에서 주요성과를 뺀다")
    parser.add_argument("--lang", choices=prompts.LANGUAGES, default="ko", help="기술, 역할 지시문 언어")
    parser.add_argument("--dry-run", action="store_true", help="Jev를 부르지 않고 보낼 요청만 출력 (답은 판단 불가)")
    parser.add_argument("--json", action="store_true", help="결과를 JSON으로 출력")
    parsed = parser.parse_args(arguments)

    prompts.set_language(parsed.lang)
    load_env()
    branches = (parsed.branch,) if parsed.branch else BRANCHES
    resources = load_resources(branches, use_dictionary=not parsed.no_dictionary)
    ask_jev = dry_run_jev if parsed.dry_run else jev_client_from_env()
    for row_id in parsed.row_ids:
        row, profile = find_row(row_id)
        result = normalize_project_row(row, profile, resources, ask_jev, branches, parsed.threshold,
                                       parsed.max_rounds, use_achievement=not parsed.no_achievement)
        if parsed.json:
            print(json.dumps(result, ensure_ascii=False, indent=1))
        else:
            print(format_project_row(result))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError) as error:
        sys.exit("실패: {}".format(error))
