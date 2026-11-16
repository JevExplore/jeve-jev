"""경로와 .env 설정."""
import os
import shlex
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
REPOSITORY_DIR = PACKAGE_DIR.parent
OUTPUT_DIR = REPOSITORY_DIR / "output"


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

    JEVE_DATA_DIR이 있으면 그 경로, 없으면 저장소 바로 위 폴더를 쓴다.
    """
    configured = os.getenv("JEVE_DATA_DIR", "").strip()
    return Path(configured).expanduser() if configured else REPOSITORY_DIR.parent
