"""사전이 쌓이면 Jev 호출과 User2 카드가 얼마나 줄어드는지 보는 실험 (발표용).

    python3 -m jev_loop.growth --cutoff 2022 --as-of 20261201 --name growth

1. 초기 적재 (cutoff년까지 시작한 행, 개월 수 행 포함): 사람마다 row_id 순으로 팀 사전만 가지고 판정한다.
2. 초기 사전 = 팀 사전 + 초기 적재에서 나온 표기
   - Jev가 0.95 이상으로 고른 조각과 고객사 표기
   - User2가 카드에 답한 표기 (조각, 칸 전체, 고객사)
   - 3번 이상 나온 표기를 사람이 미리 정리한 것 (비슷한 표기, 대소문자와 줄임말 등)
3. 운영 (cutoff 다음 해부터 시작한 행): 행을 종료일 순으로 하나씩 처리한다
   - growth: 초기 사전 + 운영 중 등록(Jev 0.95 이상, User2 답). 채택한 파이프라인이라 기본은 이것만 돌린다
   - --baselines: 비교용 team(팀 사전만), initial(초기 사전 고정)도 돌린다
   - team_growth (--learn-only): 초기 구축 없이 팀 사전에서 시작해 운영 중 등록만 한다

확정 기준은 그대로 0.85다. 사전 표기 하나는 코드 하나에만 간다. 서로 다른 코드로 등록되려는 표기는 빼고 다시 넣지 않는다.
User2 답은 같은 표기에 같은 답이 두 번 나와야 등록한다 (팀장, 사업관리처럼 행마다 답이 다른 표기는 한 번 답으로 넣지 않는다).
정답(gold)은 User2와 사람 정리를 흉내 낼 때, 그리고 틀린 확정을 셀 때만 읽는다. 판정은 정답을 보지 않는다.
"""
import argparse
import json
import os
import re
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from . import prompts
from .data import OUTPUT_DIR, find_profile, load_env, lookup_key, parse_period, person_ids, subdir
from .jev_client import jev_client_from_env
from .project_row import BRANCHES, as_of_date, load_resources, normalize_project_row

THRESHOLD = 0.85          # 확정
REGISTER = 0.95           # 사전 등록
CURATE_MIN = 3            # 사람이 미리 정리하는 표기: 초기 구간에 이만큼 나온 것
WINDOWS = 12
CODE = re.compile(r"^[SRC]\d{4}\b")
# 팀이 정한 "하나로 정할 수 없는 표기": 역할을 정할 수 없는 표기(n_data README)와 두 코드로 읽혀 팀 사전에서 뺀 표기(사전 v0.3.1).
# 문맥 없이 한 코드로 등록하면 다른 행에서 틀린 확정이 생긴다 (팀장을 PM으로 등록 → PL 행 8건 틀림)
NEVER_REGISTER = {("role", "팀장"), ("role", "architect"), ("tech", "사업관리"), ("role", "사업관리"),
                  ("tech", "품질관리"), ("tech", "이슈관리")}


def read_gold():
    return {row["row_id"]: row for row in map(json.loads, open(subdir("gold") / "gold_rows.jsonl", encoding="utf-8"))}


def label_id(choice):
    return choice.split()[0] if isinstance(choice, str) and CODE.match(choice) else None


class Dictionaries:
    """갈래별 사전 (resources 안의 dict를 그대로 고친다). 등록 기록과 충돌한 표기를 같이 둔다."""

    def __init__(self, resources):
        self.maps = {"tech": resources["tech"]["dictionary"], "role": resources["role"]["dictionary"],
                     "client": resources["client_project"]["dictionary"]}
        self.base = {kind: set(values) for kind, values in self.maps.items()}
        self.blocked = set(NEVER_REGISTER)
        self.log = []
        self.answers = defaultdict(Counter)    # User2 답: (kind, key) → {id: 횟수}

    def add(self, kind, text, item_id, source, row_id):
        key = lookup_key(text or "")
        if not key or not item_id or key in self.base[kind] or (kind, key) in self.blocked:
            return
        current = self.maps[kind].get(key)
        if current == item_id:
            return
        if current is not None:                      # 다른 코드로 또 등록하려 함 → 모호한 표기라 뺀다
            del self.maps[kind][key]
            self.blocked.add((kind, key))
            self.log.append({"kind": kind, "key": key, "id": None, "source": "충돌로 뺌", "row_id": row_id})
            return
        self.maps[kind][key] = item_id
        self.log.append({"kind": kind, "key": key, "id": item_id, "source": source, "row_id": row_id})

    def add_answer(self, kind, text, item_id, source, row_id):
        """User2 답: 같은 답 두 번이면 등록, 다른 답이 나오면 막는다."""
        key = lookup_key(text or "")
        if not key or not item_id or key in self.base[kind] or (kind, key) in self.blocked:
            return
        seen = self.answers[(kind, key)]
        seen[item_id] += 1
        if len(seen) > 1:
            self.maps[kind].pop(key, None)
            self.blocked.add((kind, key))
            self.log.append({"kind": kind, "key": key, "id": None, "source": "User2 답이 갈려 막음", "row_id": row_id})
        elif seen[item_id] >= 2:
            self.add(kind, key, item_id, source, row_id)

    def size(self):
        return sum(len(values) - len(self.base[kind]) for kind, values in self.maps.items())


def piece_steps(branch):
    return (branch.get("trace") or {}).get("steps") or []


def jev_entries(result):
    """Jev가 0.95 이상으로 고른 조각(개수 '하나')과 고객사 표기."""
    out = []
    for field in ("tech", "role"):
        for step in piece_steps(result["branches"][field]):
            if step.get("path") == "piece" and step.get("count") in ("하나", None) and (step.get("prob") or 0) >= REGISTER:
                out.append((field, step["text"], label_id(step.get("choice"))))
    for step in result["branches"]["client_project"].get("steps") or []:
        if step.get("field") == "client" and step.get("path") == "jev" and (step.get("prob") or 0) >= REGISTER:
            out.append(("client", step["text"], label_id(step.get("choice"))))
    return [entry for entry in out if entry[2]]


def user2_entries(result, gold):
    """User2가 카드에 답하며 등록하는 표기 (정답으로 흉내). 하나로 정해지는 것만."""
    out = []
    for field in ("tech", "role"):
        branch = result["branches"][field]
        answer = set(gold[field + "_ids"])
        confirmed = {item["id"] for item in branch["confirmed"]}
        steps = piece_steps(branch)
        pieces = {step["text"] for step in steps if step.get("path") == "piece" and step.get("then") != "loop"}
        loops = {step["text"] for step in steps if step.get("path") == "loop"}
        for issue in branch["issues"]:
            target = issue.get("target")
            if issue["reason"] == "END_LOW" or not target:
                continue
            if target in pieces:
                picked = (issue.get("picked") or {}).get("id")
                missing = answer - confirmed
                item_id = picked if picked in answer else next(iter(missing)) if len(missing) == 1 else None
                if item_id:
                    out.append((field, target, item_id))
            elif target in loops and len(answer) == 1:   # 칸 전체를 한 역할, 한 기술로 적은 경우
                out.append((field, target, next(iter(answer))))
    for issue in result["branches"]["client_project"]["issues"]:
        if issue.get("field") == "client" and issue.get("target"):
            out.append(("client", issue["target"], gold["client_id"]))
    return out


def curated_entries(results, gold):
    """초기 구간에 CURATE_MIN번 이상 나온 표기를 사람이 미리 정리한다 (코드 하나로 정해지는 것만)."""
    seen = defaultdict(Counter)
    for result in results:
        g = gold[result["row_id"]]
        for field in ("tech", "role"):
            answer = set(g[field + "_ids"])
            branch = result["branches"][field]
            steps = piece_steps(branch)
            ids_by_piece = {}
            for step in steps:
                if step.get("path") == "dict":
                    ids_by_piece[step["text"]] = step["id"]
                elif step.get("path") == "piece" and step.get("then") != "loop":
                    ids_by_piece[step["text"]] = label_id(step.get("choice"))
            for step in steps:
                text = step.get("text")
                if step.get("path") == "piece" and step.get("then") != "loop":
                    item_id = ids_by_piece.get(text)
                    if item_id not in answer:
                        others = {value for key, value in ids_by_piece.items() if key != text and value in answer}
                        rest = answer - others
                        item_id = next(iter(rest)) if len(rest) == 1 else None
                    if item_id:
                        seen[(field, lookup_key(text))][item_id] += 1
                elif step.get("path") == "loop" and len(answer) == 1:
                    seen[(field, lookup_key(text))][next(iter(answer))] += 1
        for step in result["branches"]["client_project"].get("steps") or []:
            if step.get("field") == "client" and step.get("path") == "jev":
                seen[("client", lookup_key(step["text"]))][g["client_id"]] += 1
    out = []
    for (field, key), counts in seen.items():
        if len(counts) == 1 and sum(counts.values()) >= CURATE_MIN:
            out.append((field, key, next(iter(counts))))
    return out


def row_metrics(result, gold):
    """행 하나: Jev 호출, 갈래별 카드, 사전으로 끝난 조각, 틀린 확정."""
    calls, cards, wrong = {}, {}, 0
    for name in BRANCHES:
        branch = result["branches"][name]
        calls[name] = branch["calls"] if "calls" in branch else branch["trace"]["calls"]
        cards[name] = int(bool(branch["issues"]))
    cp = result["branches"]["client_project"]
    if not cp["issues"] and any(cp[key] != gold[key] for key in ("project_id", "client_id", "pre_hire")):
        wrong += 1
    for field in ("tech", "role"):
        wrong += sum(1 for item in result["branches"][field]["confirmed"] if item["id"] not in gold[field + "_ids"])
    dict_hits = sum(1 for field in ("tech", "role") for step in piece_steps(result["branches"][field])
                    if step.get("path") == "dict")
    dict_hits += sum(1 for step in cp.get("steps") or [] if step.get("field") == "client" and step.get("path") == "dict")
    return {"row_id": result["row_id"], "calls": sum(calls.values()), "calls_by_branch": calls, "cards": cards,
            "card_total": sum(cards.values()), "auto": int(not any(cards.values())), "wrong": wrong, "dict_hits": dict_hits}


def normalize(row, profile, resources, ask_jev, as_of):
    try:
        return normalize_project_row(row, profile, resources, ask_jev, threshold=THRESHOLD, as_of=as_of)
    except Exception as error:      # 한 행이 실패해도 나머지는 계속
        return {"row_id": row["row_id"], "error": "{}: {}".format(type(error).__name__, error)}


def split_rows(cutoff):
    """(초기 구간 행, 운영 구간 행). 운영 구간은 종료일, 시작일, row_id 순."""
    early, late = [], []
    for person_id in person_ids():
        profile = find_profile(person_id)
        for row in profile["project"]:
            period = parse_period(row.get("period"))
            (late if period and int(period[0][:4]) > cutoff else early).append((row, profile, period))
    late.sort(key=lambda item: (item[2][1], item[2][0], item[0]["row_id"]))
    return early, late


def run_static(items, resources, ask_jev, as_of, workers):
    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(lambda item: normalize(item[0], item[1], resources, ask_jev, as_of), items))


def run_by_person(items, resources, ask_jev, as_of, workers):
    by_person = defaultdict(list)
    for item in items:
        by_person[item[0]["row_id"][:5]].append(item)
    jobs = [sorted(group, key=lambda item: item[0]["row_id"]) for _, group in sorted(by_person.items())]
    with ThreadPoolExecutor(workers) as pool:
        groups = pool.map(lambda group: [normalize(row, profile, resources, ask_jev, as_of) for row, profile, _ in group], jobs)
        return [result for group in groups for result in group]


def windows(metrics, count=WINDOWS):
    size = -(-len(metrics) // count)
    out = []
    for start in range(0, len(metrics), size):
        part = metrics[start:start + size]
        out.append({"rows": "{}-{}".format(start + 1, start + len(part)), "n": len(part),
                    "calls": sum(m["calls"] for m in part), "calls_per_row": round(sum(m["calls"] for m in part) / len(part), 3),
                    "auto_rate": round(sum(m["auto"] for m in part) / len(part), 4),
                    "cards": sum(m["card_total"] for m in part), "wrong": sum(m["wrong"] for m in part),
                    "dict_hits": sum(m["dict_hits"] for m in part),
                    "dict_size": part[-1].get("dict_size")})
    return out


def run_growth(late, resources, dictionaries, gold, ask_jev, as_of, label):
    """운영 구간을 종료일 순으로 하나씩: 판정하고 바로 사전에 등록한다. (결과, 행마다 사전에 더한 표기 수)."""
    started = time.perf_counter()
    results, sizes = [], []
    for index, (row, profile, _) in enumerate(late, 1):
        result = normalize(row, profile, resources, ask_jev, as_of)
        results.append(result)
        if "error" not in result:
            for kind, text, item_id in jev_entries(result):
                dictionaries.add(kind, text, item_id, "운영: Jev 0.95 이상", row["row_id"])
            for kind, text, item_id in user2_entries(result, gold[row["row_id"]]):
                dictionaries.add_answer(kind, text, item_id, "운영: User2 답 (두 번)", row["row_id"])
        sizes.append(dictionaries.size())
        if index % 100 == 0:
            print("  {} {}/{} 사전 +{} ({:.0f}초)".format(label, index, len(late), dictionaries.size(), time.perf_counter() - started), flush=True)
    return results, sizes


def learn_only(late, gold, ask_jev, as_of, out_dir):
    """초기 구축 없이 팀 사전에서 시작해 운영 중 등록만 한 경우 (team_growth)를 기존 결과에 더한다."""
    resources = load_resources()
    dictionaries = Dictionaries(resources)
    rows, sizes = run_growth(late, resources, dictionaries, gold, ask_jev, as_of, "team_growth")
    metrics = []
    for position, result in enumerate(rows):
        if "error" in result:
            continue
        metric = row_metrics(result, gold[result["row_id"]])
        metric["dict_size"] = sizes[position]
        metrics.append(metric)
    write_jsonl(out_dir / "phase2_team_growth_rows.jsonl", rows)
    write_jsonl(out_dir / "phase2_team_growth_metrics.jsonl", metrics)
    (out_dir / "dictionary_log_team_growth.json").write_text(json.dumps(dictionaries.log, ensure_ascii=False, indent=1), encoding="utf-8")
    path = out_dir / "summary.json"
    summary = json.loads(path.read_text(encoding="utf-8"))
    summary["scenarios"]["team_growth"] = {"rows": len(metrics), "errors": len(rows) - len(metrics),
                                           "calls": sum(m["calls"] for m in metrics), "auto": sum(m["auto"] for m in metrics),
                                           "cards": sum(m["card_total"] for m in metrics), "wrong": sum(m["wrong"] for m in metrics),
                                           "windows": windows(metrics), "dictionary_added": dictionaries.size()}
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print("team_growth", {k: v for k, v in summary["scenarios"]["team_growth"].items() if k != "windows"})


def write_jsonl(path, items):
    path.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items), encoding="utf-8")


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="python3 -m jev_loop.growth", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cutoff", type=int, default=2022, help="초기 적재 마지막 해")
    parser.add_argument("--as-of", help="기준일 YYYYMMDD")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--name", default="growth")
    parser.add_argument("--limit", type=int, help="시험용: 각 구간 앞에서 이만큼만")
    parser.add_argument("--learn-only", action="store_true", help="이미 돌린 --name 결과에 team_growth만 더한다")
    parser.add_argument("--lang", choices=("en", "ko"), default="en", help="지시문 언어 (en: v2.2와 cp4, ko: 이전 v2.1과 cp3)")
    parser.add_argument("--baselines", action="store_true", help="비교용 기준선(팀 사전만, 초기 사전 고정)도 돌린다")
    parser.add_argument("--base-dict", help="시작 사전 폴더 (기본: 데이터의 dictionary). 실험 재현은 팀 사전 0.3.1: ../before/dictionary")
    parser.add_argument("--workers-early", type=int, default=12, help="초기 적재 병렬 수 (사람 단위)")
    parsed = parser.parse_args(arguments)
    load_env()
    if parsed.base_dict:
        os.environ["JEVE_DICTIONARY_DIR"] = parsed.base_dict
    prompts.set_language(parsed.lang)
    as_of = as_of_date(parsed.as_of)
    ask_jev = jev_client_from_env()
    gold = read_gold()
    out_dir = OUTPUT_DIR / parsed.name
    out_dir.mkdir(parents=True, exist_ok=True)
    early, late = split_rows(parsed.cutoff)
    if parsed.limit:
        early, late = early[:parsed.limit], late[:parsed.limit]
    if parsed.learn_only:
        return learn_only(late, gold, ask_jev, as_of, out_dir)
    print("초기 구간 {}행, 운영 구간 {}행".format(len(early), len(late)), flush=True)

    # 1. 초기 적재: 사람마다, 팀 사전만
    started = time.perf_counter()
    team = load_resources()
    phase1 = run_by_person(early, team, ask_jev, as_of, parsed.workers_early)
    phase1_ok = [result for result in phase1 if "error" not in result]
    write_jsonl(out_dir / "phase1_rows.jsonl", phase1)
    phase1_metrics = [row_metrics(result, gold[result["row_id"]]) for result in phase1_ok]
    print("초기 적재 {:.0f}초, 오류 {}".format(time.perf_counter() - started, len(phase1) - len(phase1_ok)), flush=True)

    # 2. 초기 사전
    initial = load_resources()
    dictionaries = Dictionaries(initial)
    for result in sorted(phase1_ok, key=lambda result: result["row_id"]):
        for kind, text, item_id in jev_entries(result):
            dictionaries.add(kind, text, item_id, "초기: Jev 0.95 이상", result["row_id"])
        for kind, text, item_id in user2_entries(result, gold[result["row_id"]]):
            dictionaries.add_answer(kind, text, item_id, "초기: User2 답 (두 번)", result["row_id"])
    for kind, key, item_id in curated_entries(phase1_ok, gold):
        dictionaries.add(kind, key, item_id, "초기: 자주 나온 표기 정리", None)
    initial_size = dictionaries.size()
    snapshot = {kind: dict(values) for kind, values in dictionaries.maps.items()}
    print("초기 사전에 더한 표기 {} {}".format(initial_size, Counter(entry["source"] for entry in dictionaries.log)), flush=True)

    # 3. 운영: 종료일 순
    results = {}
    if parsed.baselines:      # 비교용 기준선 (팀 사전만, 초기 사전 고정). 채택 파이프라인만 볼 때는 돌리지 않는다
        started = time.perf_counter()
        results["team"] = run_static(late, load_resources(), ask_jev, as_of, parsed.workers)
        print("운영 team {:.0f}초".format(time.perf_counter() - started), flush=True)
        fixed = load_resources()
        for kind, values in snapshot.items():
            target = fixed["client_project" if kind == "client" else kind]["dictionary"]
            target.clear()
            target.update(values)
        started = time.perf_counter()
        results["initial"] = run_static(late, fixed, ask_jev, as_of, parsed.workers)
        print("운영 initial {:.0f}초".format(time.perf_counter() - started), flush=True)

    growth, sizes = run_growth(late, initial, dictionaries, gold, ask_jev, as_of, "growth")
    results["growth"] = growth

    summary = {"cutoff": parsed.cutoff, "as_of": as_of, "prompts": [prompts.field_version(), prompts.client_project_version()], "threshold": THRESHOLD, "register": REGISTER, "curate_min": CURATE_MIN,
               "model": getattr(ask_jev, "served_model", None), "early_rows": len(early), "late_rows": len(late),
               "phase1": {"rows": len(phase1_metrics), "calls": sum(m["calls"] for m in phase1_metrics),
                          "auto": sum(m["auto"] for m in phase1_metrics), "cards": sum(m["card_total"] for m in phase1_metrics),
                          "wrong": sum(m["wrong"] for m in phase1_metrics)},
               "initial_dictionary": {"added": initial_size, "by_source": Counter(e["source"] for e in dictionaries.log
                                                                                  if e["source"].startswith("초기"))},
               "final_dictionary_added": dictionaries.size(), "scenarios": {}}
    for scenario, rows in results.items():
        metrics = []
        for position, result in enumerate(rows):
            if "error" in result:
                continue
            metric = row_metrics(result, gold[result["row_id"]])
            if scenario == "growth":
                metric["dict_size"] = sizes[position]
            metrics.append(metric)
        write_jsonl(out_dir / "phase2_{}_rows.jsonl".format(scenario), rows)
        write_jsonl(out_dir / "phase2_{}_metrics.jsonl".format(scenario), metrics)
        summary["scenarios"][scenario] = {"rows": len(metrics), "errors": len(rows) - len(metrics),
                                          "calls": sum(m["calls"] for m in metrics), "auto": sum(m["auto"] for m in metrics),
                                          "cards": sum(m["card_total"] for m in metrics), "wrong": sum(m["wrong"] for m in metrics),
                                          "windows": windows(metrics)}
    (out_dir / "dictionary_log.json").write_text(json.dumps(dictionaries.log, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "scenarios"}, ensure_ascii=False))
    for scenario, value in summary["scenarios"].items():
        print(scenario, {k: v for k, v in value.items() if k != "windows"})


if __name__ == "__main__":
    main()
