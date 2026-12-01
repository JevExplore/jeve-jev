"""경로, .env, 원천 이력, master, 사전 읽기. 정답(normalized)은 여기서 읽지 않는다."""
import datetime
import html
import json
import os
import re
import shlex
import unicodedata
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
REPOSITORY_DIR = PACKAGE_DIR.parent
OUTPUT_DIR = REPOSITORY_DIR / "output"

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

BLANK_VALUES = ("", "-", "없음", "N/A", "해당없음", "해당 없음", "해당사항 없음")
PERIOD_PATTERN = re.compile(r"\s*(\d{8})\s*-\s*(\d{8})\s*")
DURATION_PATTERN = re.compile(r"\s*(\d+)\s*년\s*(\d+)\s*개월\s*")
# 데이터 폴더 안의 하위 폴더 이름. skeleton은 raw/master, n_data는 n_raw/n_master/n_nor, 채점 정답은 after/gold
SUBDIRS = {"raw": ("raw", "n_raw"), "master": ("master", "n_master"), "dictionary": ("dictionary",),
           "normalized": ("normalized", "n_nor"), "gold": ("gold", "after/gold")}


def load_env(*paths):
    """.env의 KEY=VALUE를 환경변수로 읽는다. 이미 있는 값은 덮지 않는다.

    경로를 주지 않으면 저장소의 .env, 그다음 저장소 바로 위 폴더의 .env 순서로 읽는다.
    """
    for path in paths or (REPOSITORY_DIR / ".env", REPOSITORY_DIR.parent / ".env"):
        path = Path(path)
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, separator, value = line.removeprefix("export ").partition("=")
            if separator and key.strip().isidentifier():
                os.environ.setdefault(key.strip(), " ".join(shlex.split(value, comments=True)))


def data_dir():
    """raw, master, dictionary, normalized가 들어 있는 폴더.

    JEVE_DATA_DIR이 없으면 저장소 옆 n_data(고도화 데이터), 그것도 없으면 저장소 바로 위 폴더.
    고도화 이전 skeleton으로 돌리려면 JEVE_DATA_DIR을 그 폴더(JevE/before 등)로 준다.
    """
    configured = os.getenv("JEVE_DATA_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    n_data = REPOSITORY_DIR.parent / "n_data"
    return n_data if n_data.exists() else REPOSITORY_DIR.parent


def subdir(kind):
    """raw, master, dictionary, normalized, gold 폴더. skeleton 이름이 없으면 n_data 이름(n_raw 등).

    사전은 JEVE_DICTIONARY_DIR로 바꿀 수 있다 (사전 누적 실험을 팀 사전 0.3.1로 다시 돌릴 때: ../before/dictionary).
    """
    if kind == "dictionary" and os.getenv("JEVE_DICTIONARY_DIR", "").strip():
        return Path(os.getenv("JEVE_DICTIONARY_DIR").strip()).expanduser()
    names = SUBDIRS[kind]
    return next((data_dir() / name for name in names if (data_dir() / name).exists()), data_dir() / names[0])


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def person_ids(raw_dir=None):
    return sorted(path.stem for path in Path(raw_dir or subdir("raw")).glob("V*.json"))


def find_profile(person_id, raw_dir=None):
    """V0001 → raw/V0001.json 프로필 전체."""
    return read_json(Path(raw_dir or subdir("raw")) / (person_id + ".json"))


def find_row(row_id, raw_dir=None):
    """V0001-002 → (이력 한 건, 그 사람의 프로필)."""
    person_id = row_id.split("-")[0]
    profile = find_profile(person_id, raw_dir)
    rows = [row for row in profile["project"] if row["row_id"] == row_id]
    if len(rows) != 1:
        raise KeyError("{}에서 이력 {}을 찾지 못했습니다.".format(person_id, row_id))
    return rows[0], profile


def master_path(name, master_dir=None):
    return Path(master_dir or subdir("master")) / name


def load_catalog(field, master_dir=None):
    """보기 라벨('S0041 Java') → (id, 설명, 이름)."""
    specification = FIELDS[field]
    catalog = {}
    for item in read_json(master_path(specification["master"], master_dir)):
        label = "{} {}".format(item["id"], item["name"])
        catalog[label] = (item["id"], specification["describe"](item), item["name"])
    return catalog


def lookup_key(text):
    """사전 조회 키: NFC, 앞뒤 공백 제거, 반복 공백 축소, 소문자."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", text).strip()).lower()


def dictionary_path(name, dictionary_dir=None):
    return Path(dictionary_dir or subdir("dictionary")) / (name + ".json")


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


def load_dictionary_excluded(path):
    """사전에 있지만 확정에 쓰지 않는 표기: 문맥이 있어야 정하는 것(context_required)과 두 코드 이상에 걸린 것.

    운영 중 사전 등록이 이 표기를 처음 보는 표기로 여겨 다시 넣지 않게 따로 돌려준다.
    """
    data = read_json(path)
    codes_by_key, excluded = {}, set()
    for entry in data["entries"]:
        excluded.update(lookup_key(alias) for alias in entry.get("context_required", []))
        for alias in entry["aliases"]:
            codes_by_key.setdefault(lookup_key(alias), set()).add(entry["id"])
    return excluded | {key for key, codes in codes_by_key.items() if len(codes) > 1}


def is_blank(raw):
    return not isinstance(raw, str) or raw.strip() in BLANK_VALUES


def to_date(text):
    """YYYYMMDD 문자열 → date. 8자리 숫자가 아니거나 달력에 없는 날짜(20260231)면 None."""
    if not isinstance(text, str) or not re.fullmatch(r"\d{8}", text):
        return None
    try:
        return datetime.date(int(text[:4]), int(text[4:6]), int(text[6:]))
    except ValueError:
        return None


def parse_period(text):
    """'20250901 - 20260225' → ('20250901', '20260225'). 형식이 다르거나, 달력에 없는 날짜거나, 시작이 끝보다 늦으면 None."""
    match = PERIOD_PATTERN.fullmatch(text) if isinstance(text, str) else None
    if not match or match.group(1) > match.group(2) or not (to_date(match.group(1)) and to_date(match.group(2))):
        return None
    return match.group(1), match.group(2)


def parse_duration(text):
    """'1년 2개월' → 14. 날짜 없이 참여 길이만 적은 기간. 다른 꼴이거나 0개월이면 None."""
    match = DURATION_PATTERN.fullmatch(text) if isinstance(text, str) else None
    return (int(match.group(1)) * 12 + int(match.group(2)) if match else 0) or None


def months_between(start, end):
    """시작일부터 종료일까지 다 채운 개월 수 (YYYYMMDD 문자열). 개월 수로 적은 기간과 같은 셈법."""
    first, last = to_date(start), to_date(end) + datetime.timedelta(days=1)
    return (last.year - first.year) * 12 + last.month - first.month - (last.day < first.day)


def clean_text(raw):
    """옛 시스템에서 깨진 HTML 문자 참조를 푼다 (C&#35 → C#)."""
    return html.unescape(raw) if isinstance(raw, str) else raw
