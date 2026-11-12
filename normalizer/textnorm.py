"""표기를 비교용 키로 바꾼다."""
import re
import unicodedata
from typing import Optional

from .constants import LEGAL_FORMS

_VERSION = re.compile(r"^(?P<head>.*?\D)\s*v?\d+(?:\.\d+)*[a-z]?$", re.IGNORECASE)


def nfkc(text: Optional[str]) -> str:
    return unicodedata.normalize("NFKC", text or "").strip()


def basic_key(text: Optional[str]) -> str:
    """대소문자와 공백 차이를 없앤다."""
    return re.sub(r"\s+", "", nfkc(text).casefold())


def loose_key(text: Optional[str]) -> str:
    """하이픈, 점, 밑줄 차이도 없앤다."""
    return re.sub(r"[-._]", "", basic_key(text))


def client_key(text: Optional[str]) -> str:
    """법인 표기를 지운 키. 공백을 먼저 지워 'Acme ( 주 )'와 'Acme (주)'가 같은 키가 되게 한다."""
    s = basic_key(text)
    for form in LEGAL_FORMS:
        s = s.replace(form, "")
    return s


def strip_version(text: Optional[str]) -> Optional[str]:
    """뒤에 붙은 버전을 뗀 이름. 버전이 없으면 None."""
    m = _VERSION.match(nfkc(text))
    return (m.group("head").strip() or None) if m else None
