"""채점: 파이프라인 출력을 정답(skeleton/normalized)과 비교한다. 정답 경로는 이 파일에만 있다.

python3 -m normalizer.score                    출력 채점
python3 -m normalizer.score --output-dir GOLD  채점기 검증 (정답끼리 비교하면 100%)
python3 -m normalizer.score --role-pick        역할 고르기 실험 채점

정답률 = 확정한 것 중 맞은 비율 / 처리율 = 전체 중 확정한 비율 (나머지는 사람 확인)
"""
import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, List, Optional

from .paths import DATA_DIR, OUTPUT_DIR, ROOT

GOLD_DIR = DATA_DIR / "normalized"

SINGLE = {"project": "프로젝트", "program": "사업 묶음", "domain": "도메인", "client": "고객사", "role": "역할"}
STATUS_OF = {"project": "project_status", "program": "project_status", "client": "client_status", "role": "role_status"}
EXACT = {"pre_hire": "입사 전 여부", "period_start": "참여 시작일", "period_end": "참여 종료일"}


def _load(path: Path):
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def _ratio(num: int, den: int) -> str:
    return "{:>5}/{:<5} {}".format(num, den, "{:5.1f}%".format(100.0 * num / den) if den else "   -  ")


def _by_row(rows: List[dict]) -> Dict[str, List[dict]]:
    grouped: Dict[str, List[dict]] = defaultdict(list)
    for row in rows:
        grouped[row["row_id"]].append(row)
    return grouped


class Score:
    def __init__(self) -> None:
        self.lines = self.missing = self.clean = self.surplus = 0
        self.s: Dict[str, Counter] = defaultdict(Counter)
        self.methods: Dict[tuple, Counter] = defaultdict(Counter)
        self.errors: List[str] = []

    def _error(self, text: str) -> None:
        self.errors.append(text)

    def add_line(self, gold: dict, out: Optional[dict]) -> None:
        self.lines += 1
        if out is None:
            self.missing += 1
            self._count_missing(gold)
            return
        ok = True
        for key, label in SINGLE.items():
            c, want, got = self.s[key], gold.get(key + "_id"), out.get(key + "_id")
            c["total"] += 1
            if out.get(STATUS_OF.get(key, ""), "auto") == "pending" or (key == "domain" and got is None):
                c["pending"] += 1
                ok = False
                if key == "role" and want in (out.get("role_candidates") or []):
                    c["candidate_hit"] += 1
            elif got == want:
                c["correct"] += 1
            else:
                c["wrong"] += 1
                ok = False
                self._error("{} {}: 출력 {} / 정답 {}".format(gold["row_id"], label, got, want))

        c = self.s["tech"]
        want, got = set(gold.get("tech_ids") or []), set(out.get("tech_ids") or [])
        c["gold"] += len(want)
        c["decided"] += len(got)
        c["tp"] += len(got & want)
        c["pending"] += len(out.get("tech_pending") or [])
        if got - want:
            self._error("{} 기술: 정답에 없는 ID {}".format(gold["row_id"], sorted(got - want)))
        ok = ok and got == want

        for key, label in EXACT.items():
            self.s[key]["total"] += 1
            if out.get(key, False) == gold.get(key, False):
                self.s[key]["correct"] += 1
            else:
                ok = False
                self._error("{} {}: 출력 {} / 정답 {}".format(gold["row_id"], label, out.get(key), gold.get(key)))
        self.clean += ok

    def _count_missing(self, gold: dict) -> None:
        """출력이 없는 줄도 분모에 넣는다. 처리하지 못한 것으로 세서 처리율이 부풀지 않게 한다."""
        for key in SINGLE:
            self.s[key]["total"] += 1
            self.s[key]["missing"] += 1
        want = len(gold.get("tech_ids") or [])
        self.s["tech"]["gold"] += want
        self.s["tech"]["missing"] += want         # 출력 조각 수를 모르므로 정답 기술 수로 센다
        for key in EXACT:
            self.s[key]["total"] += 1
        self._error("{}: 출력 없음".format(gold["row_id"]))

    def add_surplus(self, row_id: str, count: int) -> None:
        """정답에 없는 출력 줄 (중복 줄, 정답에 없는 row_id, 정답에 없는 사람)."""
        self.surplus += count
        self._error("{}: 정답에 없는 출력 줄 {}개".format(row_id, count))

    def add_held_tech(self, gold: List[dict], out: List[dict]) -> None:
        want, got = {x["tech_id"]: x for x in gold}, {x["tech_id"]: x for x in out}
        c = self.s["held_tech"]
        c["gold"] += len(want)
        c["out"] += len(got)
        both = set(want) & set(got)
        c["tp"] += len(both)
        c["same"] += sum(1 for t in both if want[t] == got[t])

    def add_trace(self, trace: List[dict], gold_rows: Dict[str, List[dict]]) -> None:
        """판정 근거를 (칸, 단계, 방법)별로 세고 정답과 대조한다."""
        for t in trace:
            golds = gold_rows.get(t["row_id"])
            if not golds:
                continue
            gold = golds[0]
            bucket = self.methods[(t["field"], t["stage"], t.get("method") or "-")]
            bucket["count"] += 1
            if t["field"] == "project" and t.get("method") == "pre_hire":
                bucket["correct" if gold["project_id"] is None else "wrong"] += 1
            elif t.get("id") is None:
                continue
            elif t["field"] == "tech":
                bucket["correct" if t["id"] in gold["tech_ids"] else "wrong"] += 1
            elif t["field"] == "role":
                # 조합 표기의 조각은 정답 하나와 다를 수 있어 따로 센다
                bucket["correct" if t["id"] == gold["role_id"] else "other"] += 1
            else:
                bucket["correct" if t["id"] == gold[t["field"] + "_id"] else "wrong"] += 1

    def report(self) -> None:
        print("채점 대상: {}줄 (출력 없는 줄 {}개, 정답에 없는 출력 줄 {}개)".format(self.lines, self.missing, self.surplus))
        # 정답에 없는 출력 줄도 분모에 넣는다. 남는 줄이 있으면 100%가 나오지 않는다.
        print("모든 칸이 정답과 같은 줄: {}".format(_ratio(self.clean, self.lines + self.surplus)))
        print("\n{:<10} {:<20} {:<20} {}".format("칸", "정답률", "처리율", "비고"))
        for key, label in SINGLE.items():
            c = self.s[key]
            decided = c["correct"] + c["wrong"]
            note = "사람 확인 {}줄 중 후보에 정답 있음 {}".format(c["pending"], c["candidate_hit"]) if key == "role" else ""
            print("{:<10} {:<20} {:<20} {}".format(label, _ratio(c["correct"], decided), _ratio(decided, c["total"]), note))
        c = self.s["tech"]
        print("{:<10} {:<20} {:<20} 재현율 {} | 사람 확인 조각 {}".format(
            "기술", _ratio(c["tp"], c["decided"]), _ratio(c["decided"], c["decided"] + c["pending"] + c["missing"]),
            _ratio(c["tp"], c["gold"]).strip(), c["pending"]))
        for key, label in EXACT.items():
            print("{:<10} {:<20}".format(label, _ratio(self.s[key]["correct"], self.s[key]["total"])))
        c = self.s["held_tech"]
        print("{:<10} 기술 재현율 {} | 정밀도 {} | 숙련도·프로젝트 수·신고 여부까지 같음 {}".format(
            "보유기술", _ratio(c["tp"], c["gold"]).strip(), _ratio(c["tp"], c["out"]).strip(), _ratio(c["same"], c["gold"]).strip()))

        if self.methods:
            print("\n방법별 건수 (판정 근거 기준)")
            print("{:<8} {:<8} {:<12} {:>6} {:>6} {:>6} {:>6}".format("칸", "단계", "방법", "건수", "맞음", "틀림", "기타"))
            for (field, stage, method), b in sorted(self.methods.items()):
                print("{:<8} {:<8} {:<12} {:>6} {:>6} {:>6} {:>6}".format(
                    field, stage, method, b["count"], b["correct"], b["wrong"], b["other"]))
        if self.errors:
            print("\n틀린 판정 {}건 (앞 30건)".format(len(self.errors)))
            for line in self.errors[:30]:
                print("  - " + line)


def score_dirs(output_dir: Path, gold_dir: Path = GOLD_DIR) -> Score:
    score = Score()
    gold_paths = sorted(gold_dir.glob("*.json"))
    for gold_path in gold_paths:
        gold = _load(gold_path)
        out_path = output_dir / gold_path.name
        out = _load(out_path) if out_path.exists() else {"project": [], "held_tech": []}
        gold_rows, out_rows = _by_row(gold["project"]), _by_row(out.get("project") or [])
        for row_id, golds in gold_rows.items():
            outs = out_rows.get(row_id, [])
            for i, gold_line in enumerate(golds):
                score.add_line(gold_line, outs[i] if i < len(outs) else None)
        for row_id, outs in out_rows.items():
            extra = len(outs) - len(gold_rows.get(row_id, []))
            if extra > 0:
                score.add_surplus(row_id, extra)
        score.add_held_tech(gold.get("held_tech") or [], out.get("held_tech") or [])
        trace_path = output_dir / "trace" / gold_path.name
        if trace_path.exists():
            score.add_trace(_load(trace_path), gold_rows)
    gold_names = {p.name for p in gold_paths}
    for out_path in sorted(output_dir.glob("*.json")):
        if out_path.name not in gold_names:          # 정답에 없는 사람
            out = _load(out_path)
            for row_id, outs in _by_row(out.get("project") or []).items():
                score.add_surplus(row_id, len(outs))
            score.add_held_tech([], out.get("held_tech") or [])
    return score


def score_role_pick(path: Path = OUTPUT_DIR / "experiments" / "role_pick.json", gold_dir: Path = GOLD_DIR) -> None:
    """역할 고르기 실험(normalizer.experiments.role_pick)을 확률 구간별로 채점한다."""
    gold = {row["row_id"]: row["role_id"] for p in sorted(gold_dir.glob("*.json")) for row in _load(p)["project"]}
    results = _load(path)
    bands = [("0.85 이상 (자동 확정)", lambda p: p >= 0.85), ("0.7~0.85", lambda p: 0.7 <= p < 0.85),
             ("0.7 미만", lambda p: p < 0.7)]
    print("역할 고르기 실험: {}줄".format(len(results)))
    print("{:<22} {:>6} {:>6} {:>8}".format("구간", "줄", "맞음", "정답률"))
    for name, test in bands:
        rows = [r for r in results if r["id"] and r["prob"] is not None and test(r["prob"])]
        right = sum(1 for r in rows if r["id"] == gold[r["row_id"]])
        print("{:<22} {:>6} {:>6} {:>8}".format(name, len(rows), right, _ratio(right, len(rows))))
    unsure = sum(1 for r in results if not r["id"])
    print("{:<22} {:>6}".format("판단 불가", unsure))
    first = sum(1 for r in results if r["candidates"][0] == gold[r["row_id"]])
    print("비교: 칸에 먼저 적은 역할을 고르면 {}".format(_ratio(first, len(results))))
    wrong = [r for r in results if r["stage"] == "model" and r["id"] != gold[r["row_id"]]]
    for r in wrong[:20]:
        print("  - {} '{}': 출력 {} ({:.2f}) / 정답 {}".format(r["row_id"], r["raw"], r["id"], r["prob"], gold[r["row_id"]]))


def main() -> None:
    parser = argparse.ArgumentParser(description="정규화 출력을 정답과 비교한다")
    parser.add_argument("--output-dir", default=str(OUTPUT_DIR), help="GOLD를 주면 정답 폴더와 비교한다")
    parser.add_argument("--role-pick", action="store_true", help="역할 고르기 실험 결과를 채점한다")
    args = parser.parse_args()
    if args.role_pick:
        score_role_pick()
        return
    output_dir = GOLD_DIR if args.output_dir == "GOLD" else (ROOT / args.output_dir).resolve()
    score_dirs(output_dir).report()


if __name__ == "__main__":
    main()
