"""읽고 쓰는 경로. 정답(normalized) 경로는 score.py에만 둔다.

데이터는 팀 공용 폴더의 skeleton을 읽는다. 기본값은 이 저장소 옆의
'JevE 공용폴더/팀 공유 데이터/skeleton'이고, .env의 JEVE_DATA_DIR로 바꿀 수 있다.
"""
import unicodedata
from pathlib import Path

from .config import ROOT, load_env


def _resolve(path: Path) -> Path:
    """한글 이름의 유니코드 정규화(NFC/NFD) 차이 때문에 못 찾으면 이름을 맞춰 다시 찾는다."""
    if path.exists():
        return path
    current = Path(path.anchor)
    # 절대경로는 parts[0]이 anchor('/')라 건너뛰고, 상대경로는 첫 폴더부터 맞춘다
    for part in (path.parts[1:] if path.anchor else path.parts):
        candidate = current / part
        if not candidate.exists() and current.is_dir():
            want = unicodedata.normalize("NFC", part)
            candidate = next((c for c in current.iterdir() if unicodedata.normalize("NFC", c.name) == want), candidate)
        current = candidate
    return current


DATA_DIR = _resolve(Path(load_env().get("JEVE_DATA_DIR") or ROOT.parent / "JevE 공용폴더" / "팀 공유 데이터" / "skeleton"))
RAW_DIR = DATA_DIR / "raw"
MASTER_DIR = DATA_DIR / "master"
DICT_DIR = DATA_DIR / "dictionary"        # 고객사·기술·역할 별칭 사전 (팀 공통, master 기준으로 만듦)
OUTPUT_DIR = ROOT / "output"
TRACE_DIR = OUTPUT_DIR / "trace"
CACHE_PATH = ROOT / "cache" / "judgments.jsonl"
