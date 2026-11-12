"""1단계 전처리: 원문 행을 판정할 조각으로 나눈다.

원천은 한 행이 한 프로젝트다. 프로젝트명 칸에 줄바꿈으로 프로젝트가 여럿 적힌
병합 행은 데이터 규칙상 없으므로, 들어오면 조용히 나누지 않고 멈춘다.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, List, Optional, Tuple

from .. import textnorm
from ..constants import PLACEHOLDERS
from ..master import Master

_TECH_DELIMS = re.compile(r"[/,;\n]")
_ROLE_DELIMS = re.compile(r"[/,\n]|\s및\s")
_PERIOD = re.compile(r"^\s*(\d{8})\s*-\s*(\d{8})\s*$")


@dataclass
class RowPieces:
    row_id: str
    project_name: str
    domain: str
    client: str
    achievement: str
    role_pieces: List[str] = field(default_factory=list)
    tech_pieces: List[str] = field(default_factory=list)
    period_start: Optional[str] = None
    period_end: Optional[str] = None
    pre_hire: Optional[bool] = None


def is_placeholder(text: Optional[str]) -> bool:
    key = textnorm.basic_key(text)
    return not key or key in PLACEHOLDERS


def _split(text: str, delims: "re.Pattern", protect: Iterable[str]) -> List[str]:
    """구분자로 쪼갠다. protect의 표기(예: CI/CD 운영)는 쪼개지 않는다."""
    held = {}
    for i, term in enumerate(sorted(protect, key=len, reverse=True)):
        token = "\x00{}\x00".format(i)

        def hold(match, token=token):
            held[token] = match.group(0)
            return token

        # 공백 차이는 무시한다: 'CI / CD 운영'도 'CI/CD 운영'으로 지킨다
        pattern = r"\s*".join(re.escape(ch) for ch in term if not ch.isspace())
        text = re.sub(pattern, hold, text, flags=re.IGNORECASE)

    pieces = []
    for part in delims.split(text):
        for token, original in held.items():
            part = part.replace(token, original)
        if part.strip():
            pieces.append(part.strip())
    return pieces


def split_tech(cell: Optional[str], protect: Iterable[str] = ()) -> List[str]:
    if is_placeholder(cell):
        return []
    return _split(textnorm.nfkc(cell), _TECH_DELIMS, protect)


def split_role(cell: Optional[str], protect: Iterable[str] = ()) -> List[str]:
    """줄마다 ';' 뒤는 역할 상세라 버린다."""
    if is_placeholder(cell):
        return []
    pieces: List[str] = []
    for line in textnorm.nfkc(cell).split("\n"):
        pieces.extend(_split(line.split(";")[0], _ROLE_DELIMS, protect))
    return pieces


def parse_period(text: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """'YYYYMMDD - YYYYMMDD' -> (시작일, 종료일). 형식이 다르면 (None, None)."""
    m = _PERIOD.match(text or "")
    if not m:
        return None, None
    start, end = m.groups()
    try:
        datetime.strptime(start, "%Y%m%d")
        datetime.strptime(end, "%Y%m%d")
    except ValueError:
        return None, None
    return (start, end) if start <= end else (None, None)


def is_pre_hire(period_start: Optional[str], ax_start: Optional[str]) -> Optional[bool]:
    """참여 시작일이 입사일보다 앞이면 입사 전. 날짜를 모르면 None."""
    if not period_start or not ax_start:
        return None
    return period_start < ax_start


def preprocess_person(raw: dict, master: Master) -> List[RowPieces]:
    rows = []
    for row in raw.get("project") or []:
        names = [n.strip() for n in (row.get("project_name") or "").split("\n") if n.strip()] or [""]
        count = len(names)
        if count > 1:
            raise ValueError("병합 행: {}의 프로젝트명 칸에 프로젝트가 {}개 있습니다. "
                             "원천은 한 행에 한 프로젝트여야 합니다.".format(row.get("row_id"), count))
        start, end = parse_period(row.get("period"))
        rows.append(RowPieces(
            row_id=row["row_id"],
            project_name=textnorm.nfkc(names[0]),
            domain=textnorm.nfkc(row.get("domain")),
            client=textnorm.nfkc(row.get("client")),
            achievement=row.get("achievement") or "",
            role_pieces=split_role(row.get("role"), master.role_protect),
            tech_pieces=split_tech(row.get("tech"), master.tech_protect),
            period_start=start,
            period_end=end,
            pre_hire=is_pre_hire(start, raw.get("ax_start_year")),
        ))
    return rows
