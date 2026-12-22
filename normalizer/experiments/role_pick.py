"""실험: 역할을 여럿 적은 줄(`PM, PL` 등)에서 판정 모델이 후보 역할 중 하나를 고르게 한다.

파이프라인 출력은 바꾸지 않는다. 마지막 실행 결과(output/)를 읽고, 답은 output/experiments/role_pick.json에 남긴다.

실행: python3 -m normalizer.experiments.role_pick   (먼저 python3 -m normalizer.run --judge)
채점: python3 -m normalizer.score --role-pick
"""
import json
from collections import Counter

from ..constants import UNSURE_LABEL
from ..decision import apply_answer, needs_recheck
from ..master import Master
from ..models.jev import JevJudge, JudgeError
from ..paths import DICT_DIR, MASTER_DIR, OUTPUT_DIR, RAW_DIR

RESULT_PATH = OUTPUT_DIR / "experiments" / "role_pick.json"

_RULE = (
    "이 사람이 이 프로젝트에서 주로 맡은 역할은 후보 중 무엇인가? 역할 칸에 여러 역할을 함께 적었다. "
    "주요성과에 적힌 실제 업무와 쓴 기술을 단서로, 이 프로젝트에서 가장 중심이 된 역할을 고른다."
)


def _load(path):
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def _period(text: str) -> str:
    start, end = [part.strip() for part in text.split("-")]
    return "{}.{}~{}.{}".format(start[:4], start[4:6], end[:4], end[4:6])


def _ask(judge, roles, master, raw, out, row_id, candidate_ids) -> dict:
    rows = raw["project"]
    index = next(i for i, r in enumerate(rows) if r["row_id"] == row_id)
    row = rows[index]
    out_row = next(r for r in out["project"] if r["row_id"] == row_id)
    usual = Counter(roles[r["role_id"]]["name"] for r in out["project"]
                    if r["role_status"] == "auto" and r["role_id"])

    state = {
        "프로젝트명": row["project_name"],
        "고객사": row["client"],
        "참여 기간": _period(row["period"]),
        "역할 칸 원문": row["role"],
        "기술": row["tech"],
        "주요성과": row["achievement"],
        "같은 사람이 다른 이력에 적은 역할 (횟수)": dict(usual.most_common()),
    }
    project = master.project_by_id.get(out_row["project_id"])
    if project:
        state["프로젝트 기간"] = _period("{} - {}".format(project["start_date"], project["end_date"]))

    criteria = {"{} {}".format(rid, roles[rid]["name"]): "{}, {}".format(roles[rid]["full_name"], roles[rid]["ko_name"])
                for rid in candidate_ids}
    criteria[UNSURE_LABEL] = "단서로 어느 역할인지 정할 수 없음"
    question = {"role": {"type": "choice", "instructions": _RULE, "criteria": criteria}}

    entry = {"row_id": row_id, "raw": row["role"], "candidates": candidate_ids}
    apply_answer(entry, judge.ask(state, question)["role"], judge.name)
    if needs_recheck(entry):
        state["같은 사람의 앞뒤 이력"] = [
            {"프로젝트명": n["project_name"], "참여 기간": _period(n["period"]), "역할": n["role"]}
            for n in rows[max(0, index - 2):index + 3] if n is not row]
        apply_answer(entry, judge.ask(state, question)["role"], judge.name + "_recheck")
    return entry


def main() -> None:
    review_path = OUTPUT_DIR / "review" / "rows.json"
    if not review_path.exists():
        raise SystemExit("사람 확인 목록이 없습니다. 먼저 python3 -m normalizer.run --judge")
    targets = [r for r in _load(review_path) if r["kind"] == "role_multiple"]
    master = Master(MASTER_DIR, DICT_DIR)
    roles = {r["id"]: r for r in master.roles}
    judge = JevJudge.from_env()

    people, results = {}, []
    try:
        for target in targets:
            pid = target["row_id"].split("-")[0]
            if pid not in people:
                people[pid] = (_load(RAW_DIR / "{}.json".format(pid)), _load(OUTPUT_DIR / "{}.json".format(pid)))
            raw, out = people[pid]
            results.append(_ask(judge, roles, master, raw, out, target["row_id"], [c["id"] for c in target["candidates"]]))
    except JudgeError as error:
        raise SystemExit("실패: {}".format(error)) from error

    RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with RESULT_PATH.open("w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)
        f.write("\n")
    stages = Counter(r["stage"] for r in results)
    print("역할 여럿 {}줄: 자동 확정 {}, 사람 확인 {} (재검토 {})".format(
        len(results), stages["model"], stages["review"], sum(1 for r in results if "first" in r)))
    print("판정 모델: " + judge.summary())
    print("결과: {}".format(RESULT_PATH))


if __name__ == "__main__":
    main()
