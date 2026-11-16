"""원천 이력, master, 사전 읽기. 정답(normalized)은 여기서 읽지 않는다."""
import json
import re
import unicodedata
from pathlib import Path

from .settings import data_dir

# 칸마다 원천 키, master 파일, 지시문에 쓸 이름, 보기 설명 만드는 법
FIELDS = {
    "tech": {
        "raw_key": "tech",
        "master": "tech.json",
        "noun": "기술",
        "describe": lambda item: item.get("category"),
    },
    "role": {
        "raw_key": "role",
        "master": "role.json",
        "noun": "수행역할",
        "describe": lambda item: ", ".join(
            value for value in (item.get("full_name"), item.get("ko_name")) if value) or None,
    },
}

BLANK_VALUES = ("", "-", "없음", "N/A")
PERIOD_PATTERN = re.compile(r"\s*(\d{8})\s*-\s*(\d{8})\s*")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def find_profile(person_id, raw_dir=None):
    """V0001 → raw/V0001.json 프로필 전체."""
    return read_json(Path(raw_dir or data_dir() / "raw") / (person_id + ".json"))


def find_row(row_id, raw_dir=None):
    """V0001-002 → (이력 한 건, 그 사람의 프로필)."""
    person_id = row_id.split("-")[0]
    profile = find_profile(person_id, raw_dir)
    rows = [row for row in profile["project"] if row["row_id"] == row_id]
    if len(rows) != 1:
        raise KeyError("{}에서 이력 {}을 찾지 못했습니다.".format(person_id, row_id))
    return rows[0], profile


def load_catalog(field, master_dir=None):
    """보기 라벨('S0041 Java') → (id, 설명, 이름)."""
    specification = FIELDS[field]
    catalog = {}
    for item in read_json(Path(master_dir or data_dir() / "master") / specification["master"]):
        label = "{} {}".format(item["id"], item["name"])
        catalog[label] = (item["id"], specification["describe"](item), item["name"])
    return catalog


def lookup_key(text):
    """사전 조회 키: NFC, 앞뒤 공백 제거, 반복 공백 축소, 소문자."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", text).strip()).lower()


def dictionary_path(field, dictionary_dir=None):
    return Path(dictionary_dir or data_dir() / "dictionary") / (field + ".json")


def load_dictionary(path):
    """확실한 별칭만 남긴다: 한 코드에만 걸리고 context_required가 아닌 표기 → id."""
    data = read_json(path)
    codes_by_key, context_required = {}, set()
    for entry in data["entries"]:
        context_required.update(lookup_key(alias) for alias in entry.get("context_required", []))
        for alias in entry["aliases"]:
            codes_by_key.setdefault(lookup_key(alias), set()).add(entry["id"])
    return {key: next(iter(codes)) for key, codes in codes_by_key.items()
            if len(codes) == 1 and key not in context_required}


def is_blank(raw):
    return not isinstance(raw, str) or raw.strip() in BLANK_VALUES


def parse_period(text):
    """'20250901 - 20260225' → ('20250901', '20260225'). 형식이 다르거나 시작이 끝보다 늦으면 None."""
    match = PERIOD_PATTERN.fullmatch(text) if isinstance(text, str) else None
    if not match or match.group(1) > match.group(2):
        return None
    return match.group(1), match.group(2)
