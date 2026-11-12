"""마스터(회사가 관리하는 목록)와 비교용 색인."""
import json
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from . import textnorm

Index = Dict[str, Tuple[str, str]]  # 키 -> (엔티티 ID, 일치한 칸 이름)


def _load(path: Path) -> List[dict]:
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def build_index(entries: Iterable[dict], fields: Iterable[str], keyfn: Callable[[str], str]) -> Index:
    """칸 값을 키로 바꿔 색인한다. 한 키가 여러 엔티티를 가리키면 그 키는 뺀다."""
    index: Index = {}
    ambiguous = set()
    for entry in entries:
        for field in fields:
            key = keyfn(entry.get(field))
            if not key:
                continue
            if key in index and index[key][0] != entry["id"]:
                ambiguous.add(key)
            index.setdefault(key, (entry["id"], field))
    for key in ambiguous:
        del index[key]
    return index


def build_alias_index(entries: Iterable[dict], keyfn: Callable[[str], str]) -> Index:
    """별칭 사전 색인. 여러 코드로 가는 키와 문맥 확인(context_required) 표기는 빼서 확정에 쓰지 않는다."""
    index: Index = {}
    excluded: Set[str] = set()
    for entry in entries:
        excluded |= {keyfn(c) for c in entry.get("context_required") or []}
        for alias in entry.get("aliases") or []:
            key = keyfn(alias)
            if not key:
                continue
            if key in index and index[key][0] != entry["id"]:
                excluded.add(key)
            index.setdefault(key, (entry["id"], "dictionary"))
    for key in excluded:
        index.pop(key, None)
    return index


def _load_dictionary(dictionary_dir: Optional[Path], kind: str) -> dict:
    path = dictionary_dir / "{}.json".format(kind) if dictionary_dir else None
    if path is None or not path.exists():
        return {"entries": [], "lookup": {}}
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def _names_with_delimiters(entries: Iterable[dict], fields: Iterable[str]) -> List[str]:
    """이름에 구분자가 들어 있어 쪼개면 안 되는 표기 (예: CI/CD 운영)."""
    return [e[f] for e in entries for f in fields if e.get(f) and any(ch in e[f] for ch in "/,;")]


class Master:
    def __init__(self, master_dir: Path, dictionary_dir: Optional[Path] = None):
        self.domains = _load(master_dir / "domain.json")
        self.clients = _load(master_dir / "client.json")
        self.techs = _load(master_dir / "tech.json")
        self.roles = _load(master_dir / "role.json")
        self.projects = _load(master_dir / "project_master.json")
        self.programs = _load(master_dir / "program.json")

        self.project_by_id = {p["id"]: p for p in self.projects}
        self.program_of = {pid: b["id"] for b in self.programs for pid in b["project_ids"]}

        self.domain_index = build_index(self.domains, ["name"], textnorm.basic_key)
        self.client_index = build_index(self.clients, ["name", "display_name", "abbr"], textnorm.client_key)
        self.tech_index = build_index(self.techs, ["name"], textnorm.basic_key)
        self.tech_loose_index = build_index(self.techs, ["name"], textnorm.loose_key)
        self.role_index = build_index(self.roles, ["name", "full_name", "ko_name"], textnorm.basic_key)

        # 영문 대문자 약어 역할(PM, PL ...). 긴 것부터 비교한다.
        self.role_abbrs = sorted(
            ((r["name"], r["id"]) for r in self.roles if r["name"].isascii() and r["name"].isupper()),
            key=lambda pair: -len(pair[0]),
        )
        self.tech_protect = _names_with_delimiters(self.techs, ["name"])
        self.role_protect = _names_with_delimiters(self.roles, ["name", "full_name"])

        # 별칭 사전: 마스터 이름으로 못 찾은 표기를 사전 별칭으로 찾는다 (dictionary/README.md)
        dicts = {kind: _load_dictionary(dictionary_dir, kind) for kind in ("client", "tech", "role")}
        self.dictionary_version = dicts["client"].get("dictionary_version")
        self.client_alias = build_alias_index(dicts["client"]["entries"], textnorm.client_key)
        self.tech_alias = build_alias_index(dicts["tech"]["entries"], textnorm.basic_key)
        self.role_alias = build_alias_index(dicts["role"]["entries"], textnorm.basic_key)
        self.role_no_answer = {textnorm.basic_key(x) for x in dicts["role"].get("lookup", {}).get("no_answer") or []}
        # 구분자가 든 별칭(UI/UX 화면설계, 업무 분석, 설계자)도 쪼개지 않는다
        self.tech_protect += _names_with_delimiters(
            ({"a": a} for e in dicts["tech"]["entries"] for a in e.get("aliases") or []), ["a"])
        self.role_protect += _names_with_delimiters(
            ({"a": a} for e in dicts["role"]["entries"] for a in e.get("aliases") or []), ["a"])

    def projects_in(self, start: str, end: str, client_id: str = None) -> List[dict]:
        """참여 기간을 품는 프로젝트. client_id가 있으면 그 고객사 것만."""
        return [p for p in self.projects
                if p["start_date"] <= start and end <= p["end_date"]
                and (client_id is None or p["client_id"] == client_id)]
