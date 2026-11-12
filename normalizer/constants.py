"""파이프라인 전체에서 쓰는 이름과 기준값."""
from enum import Enum


class Field(str, Enum):
    """판정 근거(trace)의 칸 이름."""
    DOMAIN = "domain"
    CLIENT = "client"
    PROJECT = "project"
    ROLE = "role"
    TECH = "tech"


class Stage(str, Enum):
    """조각이 어느 단계에서 어떻게 처리됐는지."""
    RULE = "rule"        # 사전·규칙으로 확정
    MODEL = "model"      # 판정 모델이 확정
    REVIEW = "review"    # 판정 모델이 답했지만 확신이 낮거나 '해당 없음'이라 사람 확인
    PENDING = "pending"  # 아직 판정하지 않음


class Status(str, Enum):
    """출력의 *_status 값."""
    AUTO = "auto"
    PENDING = "pending"
    APPROVED = "approved"
    CORRECTED = "corrected"


class Method(str, Enum):
    """확정 방법. 앞의 다섯 개는 일치한 마스터 칸 이름이다."""
    NAME = "name"
    DISPLAY_NAME = "display_name"
    ABBR = "abbr"
    FULL_NAME = "full_name"
    KO_NAME = "ko_name"
    LOOSE = "loose"        # 하이픈·점 차이 무시 (mssql = MS-SQL)
    VERSION = "version"    # 뒤에 붙은 버전 제거 (Oracle 19c)
    SUFFIX = "suffix"      # 역할 약어로 끝남 (개발 PL)
    PRE_HIRE = "pre_hire"  # 입사 전 행이라 사내 프로젝트 없음
    PERIOD = "period"      # 고객사와 기간에 맞는 프로젝트가 하나뿐
    MASTER = "master"      # 확정된 프로젝트의 마스터 값을 가져옴
    DICTIONARY = "dictionary"  # 별칭 사전(dictionary/)의 표기와 일치
    NO_ANSWER = "no_answer"    # 사전이 '이 표기만으로 정할 수 없다'고 한 역할 표기 (팀장 등). 판정 모델 없이 사람 확인


# 판정 모델에 주는 공통 보기
NONE_LABEL = "해당 없음"
UNSURE_LABEL = "판단 불가"

# 선택한 보기의 확률이 AUTO_THRESHOLD 이상이면 자동 확정,
# RECHECK_FLOOR 이상이면 문맥을 붙여 한 번 더 묻고(재검토), 그 아래는 사람 확인
AUTO_THRESHOLD = 0.85
RECHECK_FLOOR = 0.7

# 한 요청에 묶는 질문의 JSON 크기 합 상한 (바이트). Jev 입력 한도(64k 토큰)를 넘지 않게 여유를 둔다.
# 넘으면 API가 max_tokens_exceeded를 돌려주고, 그때는 묶음을 반으로 나눠 다시 보낸다.
BATCH_BYTES = 40_000

# Jev 호출: 이 상태 코드면 기다렸다 다시 보낸다 (1, 2, 4, 8초)
JEV_RETRY_STATUS = (429, 529)
JEV_MAX_RETRIES = 4
JEV_TIMEOUT_SEC = 60

# 보유기술 숙련도: 그 기술을 쓴 서로 다른 프로젝트 수 기준 (높은 것부터 비교)
PROFICIENCY_LEVELS = ((7, "상"), (3, "중"), (0, "하"))

# 칸 전체가 이 값이면 내용 없음으로 본다 (공백 제거·소문자 기준)
PLACEHOLDERS = frozenset({"n/a", "해당없음", "해당사항없음", "없음", "-", ".", "비대상"})

# 고객사 비교 전에 지우는 법인 표기 (㈜는 NFKC 변환으로 (주)가 된다)
LEGAL_FORMS = ("주식회사", "유한회사", "(주)", "(유)", "(사)", "(학)")
