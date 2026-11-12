"""설정: 기본값 < .env < 환경 변수 순으로 덮어쓴다. 키(JEV_API_KEY)는 .env에만 둔다."""
import os
import re
from pathlib import Path
from typing import Dict

ROOT = Path(__file__).resolve().parent.parent

# .env로 바꿀 수 있는 설정의 기본값
DEFAULTS = {
    "JEV_BASE_URL": "https://api.typesafe.ai",
    # jev-latest는 새 버전이 나오면 따라간다. 결과를 재현하려면 .env에서 버전을 고정한다 (예: jev-1.14)
    "JEV_MODEL": "jev-latest",
}


def _parse_value(raw: str) -> str:
    """따옴표로 감싼 값은 따옴표 안을 그대로 쓰고(# 포함), 아니면 값 뒤의 ' #' 주석을 지운다."""
    value = raw.strip()
    if value[:1] in ("'", '"'):
        end = value.find(value[0], 1)
        return value[1:end] if end != -1 else value[1:]
    return re.sub(r"(^|\s+)#.*$", "", value).strip()      # 'KEY=   # 설명'은 빈 값


def load_env(path: Path = ROOT / ".env") -> Dict[str, str]:
    values: Dict[str, str] = dict(DEFAULTS)
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                value = _parse_value(value)
                if value:
                    values[key.strip()] = value
    values.update({k: v for k, v in os.environ.items() if k.startswith("JEV") and v})
    return values
