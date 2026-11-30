"""기술, 역할 칸 하나의 정규화. 두 칸은 같은 흐름이고 master와 사전만 다르다.

1. 빈칸이면 끝 (Jev 호출 없음)
2. 구분자가 ", ", "/ ", ";"뿐이면 조각으로 자른다
   - 조각이 사전과 완전히 같으면 확정
   - 아니면 J1: 조각 하나로 보기 고르기와 개수 질문을 한 요청으로. 개수가 "여러 개"면 그 조각만 루프로
3. 아니면 원문 전체를 루프로
   - J2 처음 모드: 남은 표현 중 맨 앞 하나
   - 판단 불가나 목록에 없음으로 막히면 J3 막힌 뒤 모드: 확실한 것 중 맨 앞, 끝내는 보기는 더는 없음 하나
   - J2와 J3 합쳐 최대 max_rounds 회차
4. 행 단위로 합친다. 자동 확정은 사전 완전일치 또는 보기 확률이 기준 이상일 때뿐이고 나머지는 User2 검토 항목이 된다
"""
import re
import time

from .data import is_blank, lookup_key
from .prompts import (COUNT_LABELS, COUNT_SEVERAL, NO_MORE, NOT_APPLICABLE, NOT_LISTED, TERMINAL_LABELS, UNSURE,
                      prompt_text)

DEFAULT_THRESHOLD = 0.85   # 팀 기준 (CLAUDE.md). 0.8 결과는 README 비교 절
DEFAULT_MAXIMUM_ROUNDS = 10
CANDIDATE_COUNT = 5

# 구분자로 보는 것은 ", ", "/ ", ";"(뒤 띄어쓰기와 관계없이)다. 붙은 "/"나 ","는 이름의 일부일 수 있어 자르지 않는다
# (CI/CD, UI/UX). ";"는 기술, 역할 이름에 들어가지 않아 붙어 있어도 자른다.
MESSY_SEPARATOR = re.compile(r"\n|/(?! )|,(?! )")
CLEAN_SEPARATOR = re.compile(r", |/ |;")


def split_clean_pieces(raw):
    """구분자가 ", ", "/ ", ";"뿐이면 조각 목록, 아니면 None."""
    if MESSY_SEPARATOR.search(raw):
        return None
    pieces = [piece.strip() for piece in CLEAN_SEPARATOR.split(raw)]
    return [piece for piece in pieces if piece] or None


def read_choice(answer, criteria):
    """응답의 선택과 그 확률. 보기에 없거나 확률 형식이 틀리면 (None, None)."""
    choice = answer.get("choice")
    probability = (answer.get("probabilities") or {}).get(choice)
    is_valid = choice in criteria and isinstance(probability, (int, float)) and 0 <= probability <= 1
    return (choice, probability) if is_valid else (None, None)


def candidates(answer, catalog, count=CANDIDATE_COUNT):
    """그 회차 응답에서 master 보기만 확률 상위 count개. 끝내는 보기는 signals로 따로 담는다."""
    ranked = sorted((answer.get("probabilities") or {}).items(), key=lambda pair: -pair[1])
    items = [{"id": catalog[label][0], "name": catalog[label][2], "prob": round(probability, 3)}
             for label, probability in ranked if label in catalog]
    return items[:count]


def signals(answer):
    """끝내는 보기(더는 없음, 목록에 없음, 판단 불가, 해당 없음)의 확률."""
    probabilities = answer.get("probabilities") or {}
    return {label: round(probabilities[label], 3) for label in TERMINAL_LABELS if label in probabilities}


def make_issue(reason, target, answer, catalog, picked=None):
    issue = {"reason": reason, "target": target, "candidates": candidates(answer or {}, catalog),
             "signals": signals(answer or {})}
    if picked:
        issue["picked"] = picked
    return issue


def master_criteria(catalog):
    return {label: description for label, (_, description, _) in catalog.items()}


def ask_piece(piece, catalog, ask_jev, noun):
    """J1: 조각 하나. 보기 고르기와 개수 질문을 한 요청으로 보낸다."""
    criteria = master_criteria(catalog)
    criteria[NOT_APPLICABLE] = prompt_text("piece_not_applicable", noun)
    criteria[NOT_LISTED] = prompt_text("piece_not_listed", noun)
    criteria[UNSURE] = prompt_text("piece_unsure", noun)
    count_criteria = {label: None for label in COUNT_LABELS}
    answers = ask_jev({"조각": piece}, {
        "pick": {"type": "choice", "instructions": prompt_text("piece", noun), "criteria": criteria},
        "count": {"type": "choice", "instructions": prompt_text("count", noun), "criteria": count_criteria},
    })
    pick_answer = answers.get("pick") or {}
    choice, probability = read_choice(pick_answer, criteria)
    count, count_probability = read_choice(answers.get("count") or {}, count_criteria)
    return {"choice": choice, "prob": probability, "count": count, "count_prob": count_probability,
            "answer": pick_answer}


def run_loop(raw, catalog, ask_jev, noun, threshold=DEFAULT_THRESHOLD, maximum_rounds=DEFAULT_MAXIMUM_ROUNDS):
    """J2 처음 모드로 시작하고, 판단 불가나 목록에 없음으로 막히면 이유를 남긴 뒤 J3 막힌 뒤 모드로 바꾼다.

    보기를 고르면 확률과 관계없이 그 이름을 state에 넣고 보기에서 뺀다. 판단 불가에는 넣을 이름이 없어서
    J2로 계속 물으면 같은 표현에서 또 막히므로 J3로 바꾼다.
    """
    result = {"picked": [], "picked_probability": [], "issues": [], "rounds": [], "status": "round_limit"}
    remaining = dict(catalog)
    mode = "first"
    for number in range(1, maximum_rounds + 1):
        criteria = master_criteria(remaining)
        if mode == "first":
            instructions = prompt_text("first", noun)
            criteria[NO_MORE] = prompt_text("first_no_more", noun)
            criteria[NOT_LISTED] = prompt_text("first_not_listed", noun)
            criteria[UNSURE] = prompt_text("first_unsure", noun)
        else:
            instructions = prompt_text("skip", noun)
            criteria[NO_MORE] = prompt_text("skip_no_more", noun)
        state = {"자유기술": raw, "이미_고른_" + noun: [item["name"] for item in result["picked"]]}
        started = time.perf_counter()
        question = {"type": "choice", "instructions": instructions, "criteria": criteria}
        answer = ask_jev(state, {"next": question})["next"]
        choice, probability = read_choice(answer, criteria)
        result["rounds"].append({"round": number, "mode": mode, "choice": choice, "prob": probability,
                                 "options": len(criteria), "seconds": round(time.perf_counter() - started, 3)})
        if choice is None:
            result["issues"].append(make_issue("LIMIT", raw, answer, catalog))
            result["status"] = "invalid"
            break
        if choice == NO_MORE:
            if probability < threshold:
                result["issues"].append(make_issue("END_LOW", raw, answer, catalog))
            result["status"] = "complete"
            break
        if choice in (NOT_LISTED, UNSURE):
            reason = "NOT_LISTED" if choice == NOT_LISTED else "UNSURE"
            result["issues"].append(make_issue(reason, raw, answer, catalog))
            if mode == "skip":
                result["status"] = "stuck"
                break
            mode = "skip"
            continue
        item_id, _, name = remaining.pop(choice)
        entry = {"id": item_id, "name": name, "prob": round(probability, 3), "via": "jev"}
        result["picked"].append(entry)
        result["picked_probability"].append(probability)   # 확정 판단은 반올림 전 값으로 (0.8499는 0.85가 아님)
        if probability < threshold:
            result["issues"].append(make_issue("LOW_PROB", raw, answer, catalog, entry))
    else:
        result["issues"].append({"reason": "LIMIT", "target": raw, "candidates": [], "signals": {}})
    return result


def normalize_field(raw, catalog, ask_jev, dictionary=None, noun="기술",
                    threshold=DEFAULT_THRESHOLD, maximum_rounds=DEFAULT_MAXIMUM_ROUNDS):
    """칸 원문 하나 → confirmed, issues(User2), dropped, steps, calls."""
    output = {"confirmed": [], "issues": [], "dropped": [], "steps": [], "calls": 0}
    if is_blank(raw):
        output["steps"].append({"path": "blank"})
        return merge_field_result(output)
    name_by_id = {item_id: name for _, (item_id, _, name) in catalog.items()}

    def loop_into_output(text, path):
        loop_result = run_loop(text, catalog, ask_jev, noun, threshold, maximum_rounds)
        output["calls"] += len(loop_result["rounds"])
        output["confirmed"] += [item for item, probability in zip(loop_result["picked"], loop_result["picked_probability"])
                                if probability >= threshold]
        output["issues"] += loop_result["issues"]
        output["steps"].append({"path": path, "text": text, "status": loop_result["status"],
                                "rounds": loop_result["rounds"]})

    whole_id = (dictionary or {}).get(lookup_key(raw))   # 칸 전체가 사전 표기면 자르지 않고 확정 (단위업무 분석/설계자)
    if whole_id and whole_id in name_by_id:
        output["confirmed"].append({"id": whole_id, "name": name_by_id[whole_id], "prob": None, "via": "dict"})
        output["steps"].append({"path": "dict", "text": raw, "id": whole_id})
        return merge_field_result(output)

    pieces = split_clean_pieces(raw)
    if pieces is None:
        loop_into_output(raw, "loop")
        return merge_field_result(output)

    for piece in pieces:
        dictionary_id = (dictionary or {}).get(lookup_key(piece))
        if dictionary_id and dictionary_id in name_by_id:
            output["confirmed"].append({"id": dictionary_id, "name": name_by_id[dictionary_id], "prob": None,
                                        "via": "dict"})
            output["steps"].append({"path": "dict", "text": piece, "id": dictionary_id})
            continue
        piece_result = ask_piece(piece, catalog, ask_jev, noun)
        output["calls"] += 1
        step = {"path": "piece", "text": piece, **{key: value for key, value in piece_result.items()
                                                   if key != "answer"}}
        output["steps"].append(step)
        if piece_result["count"] == COUNT_SEVERAL:
            step["then"] = "loop"
            loop_into_output(piece, "piece_loop")
            continue
        choice, probability, answer = piece_result["choice"], piece_result["prob"], piece_result["answer"]
        if choice is None:
            output["issues"].append(make_issue("LIMIT", piece, answer, catalog))
        elif choice == NOT_APPLICABLE:
            if probability >= threshold:
                output["dropped"].append(piece)
            else:
                output["issues"].append(make_issue("UNSURE", piece, answer, catalog))
        elif choice in (NOT_LISTED, UNSURE):
            reason = "NOT_LISTED" if choice == NOT_LISTED else "UNSURE"
            output["issues"].append(make_issue(reason, piece, answer, catalog))
        else:
            item_id, _, name = catalog[choice]
            entry = {"id": item_id, "name": name, "prob": round(probability, 3), "via": "jev"}
            if probability >= threshold:
                output["confirmed"].append(entry)
            else:
                output["issues"].append(make_issue("LOW_PROB", piece, answer, catalog, entry))
    return merge_field_result(output)


def merge_field_result(output):
    """같은 ID는 한 번만 남기고, 다른 곳에서 확정된 ID의 LOW_PROB 검토는 뺀다."""
    seen_ids, confirmed = set(), []
    for item in output["confirmed"]:
        if item["id"] not in seen_ids:
            seen_ids.add(item["id"])
            confirmed.append(item)
    output["confirmed"] = confirmed
    output["issues"] = [issue for issue in output["issues"]
                        if not (issue["reason"] == "LOW_PROB" and issue["picked"]["id"] in seen_ids)]
    return output
