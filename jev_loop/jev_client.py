"""Jev(TypeSafe System One) 호출. 질문 여러 개를 한 요청으로 보낸다."""
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

DEFAULT_MODEL = "jev-latest"
DEFAULT_BASE_URL = "https://api.typesafe.ai/v1"
API_KEY_NAMES = ("TYPESAFE_API_KEY", "JEV_API_KEY")
RETRY_STATUS_CODES = (429, 529)
MAXIMUM_ATTEMPTS = 4


class NoRedirect(HTTPRedirectHandler):
    """키가 다른 주소로 넘어가지 않게 리다이렉트를 따라가지 않는다."""

    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


def api_key():
    for name in API_KEY_NAMES:
        value = os.getenv(name, "").strip()
        if value and value != "your-api-key":
            return value
    raise ValueError(".env에 TYPESAFE_API_KEY가 없습니다.")


def endpoint(base_url):
    """https://api.typesafe.ai 와 https://api.typesafe.ai/v1 둘 다 받는다."""
    url = urlparse(base_url)
    if url.scheme != "https" or not url.hostname or url.username or url.query:
        raise ValueError("JEV_BASE_URL은 https 주소여야 합니다.")
    base_url = base_url.rstrip("/")
    return base_url + ("/systemone" if base_url.endswith("/v1") else "/v1/systemone")


def make_jev_client(model, base_url, key, timeout=60):
    """ask_jev(state, {question_id: question}) -> {question_id: answer}.

    ask_jev.served_model에는 응답이 알려 준 실제 모델 버전이 남는다 (jev-latest가 가리킨 버전).
    """
    url = endpoint(base_url)
    opener = build_opener(NoRedirect())

    def ask_jev(state, questions):
        body = {"model": model, "state": state, "questions": questions}
        request = Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                          headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        for attempt in range(MAXIMUM_ATTEMPTS):
            try:
                with opener.open(request, timeout=timeout) as response:
                    data = json.load(response)
                    if data.get("model"):
                        ask_jev.served_model = data["model"]
                    return data["answers"]
            except HTTPError as error:
                if error.code in RETRY_STATUS_CODES and attempt < MAXIMUM_ATTEMPTS - 1:
                    time.sleep(2 ** attempt)
                    continue
                raise ValueError("Jev 요청 실패 (HTTP {}).".format(error.code)) from None
            except (URLError, TimeoutError):
                raise ValueError("Jev에 연결하지 못했습니다.") from None

    ask_jev.served_model = None
    return ask_jev


def jev_client_from_env():
    """JEV_MODEL, JEV_BASE_URL, TYPESAFE_API_KEY 환경변수로 만든다. load_env()를 먼저 부른다."""
    return make_jev_client(os.getenv("JEV_MODEL") or DEFAULT_MODEL,
                           os.getenv("JEV_BASE_URL") or DEFAULT_BASE_URL, api_key())
