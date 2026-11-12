"""2단계 사전·규칙: 판정 모델 없이 확정할 수 있는 조각을 마스터에 연결한다.

못 푼 조각은 '없음'이 아니라 '미정'이다. '없음'은 판정 모델만 결론 낸다.
"""
import re
from typing import Optional, Tuple

from .. import textnorm
from ..constants import Method
from ..master import Master

Resolution = Tuple[Optional[str], Optional[Method]]  # (엔티티 ID, 방법). 못 풀면 (None, None)
UNRESOLVED: Resolution = (None, None)


def _hit(found) -> Resolution:
    return (found[0], Method(found[1])) if found else UNRESOLVED


def resolve_domain(master: Master, raw: str) -> Resolution:
    return _hit(master.domain_index.get(textnorm.basic_key(raw)))


def resolve_client(master: Master, raw: str) -> Resolution:
    """법인 표기를 지우고 공시명·표시명·약어와 일치하면 확정. 없으면 별칭 사전에서 찾는다."""
    key = textnorm.client_key(raw)
    return _hit(master.client_index.get(key) or master.client_alias.get(key))


def resolve_tech(master: Master, raw: str) -> Resolution:
    found = master.tech_index.get(textnorm.basic_key(raw))
    if found:
        return found[0], Method.NAME
    found = master.tech_alias.get(textnorm.basic_key(raw))
    if found:
        return found[0], Method.DICTIONARY
    found = master.tech_loose_index.get(textnorm.loose_key(raw))
    if found:
        return found[0], Method.LOOSE
    head = textnorm.strip_version(raw)
    if head:
        found = (master.tech_index.get(textnorm.basic_key(head))
                 or master.tech_loose_index.get(textnorm.loose_key(head)))
        if found:
            return found[0], Method.VERSION
    return UNRESOLVED


def _start_of_last(text: str, n: int) -> int:
    """공백을 빼고 센 마지막 n글자 중 첫 글자의 위치."""
    count = 0
    for i in range(len(text) - 1, -1, -1):
        if not text[i].isspace():
            count += 1
            if count == n:
                return i
    return 0


def resolve_role(master: Master, raw: str) -> Resolution:
    key = textnorm.basic_key(raw)
    found = master.role_index.get(key) or master.role_alias.get(key)
    if found:
        return _hit(found)
    if key in master.role_no_answer:            # 팀장, Architect 등: 이 표기만으로는 역할을 정할 수 없다
        return None, Method.NO_ANSWER
    # 분야 접두어는 역할을 바꾸지 않는다: "개발 PL", "개발PL", "개발 P L" -> PL.
    # 약어 안의 공백은 무시하고, 약어 바로 앞 글자는 원문에서 본다.
    # 그 글자가 영문·숫자면 적용하지 않는다 (DBA를 BA로 읽지 않게. 'ABC BA'는 앞이 공백이라 BA).
    text = textnorm.nfkc(raw).upper()
    compact = re.sub(r"\s+", "", text)
    for abbr, role_id in master.role_abbrs:
        if len(compact) > len(abbr) and compact.endswith(abbr):
            before = text[_start_of_last(text, len(abbr)) - 1]
            if not (before.isascii() and before.isalnum()):
                return role_id, Method.SUFFIX
    return UNRESOLVED
