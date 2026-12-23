"""Jev(TypeSafe System One API) 호출과 판정 기록.

다른 모델을 쓰려면 name 속성과 ask(state, questions) -> answers 를 가진 클래스를 만들면 된다.
키는 .env의 JEV_API_KEY. 주소와 모델 이름의 기본값은 config.py, 재시도 기준은 constants.py에 있다.
"""
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import urlparse

from ..config import load_env
from ..constants import JEV_MAX_RETRIES, JEV_RETRY_STATUS, JEV_TIMEOUT_SEC
from ..paths import CACHE_PATH


class JudgeError(RuntimeError):
    pass


class TokenLimitError(JudgeError):
    """요청이 모델 입력 한도를 넘음. 질문을 나눠 보내야 한다."""


# 키를 실어 보내므로 https만 받는다. 내 컴퓨터에 띄운 가짜 서버로 시험할 때만 http를 허용한다.
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def check_base_url(base_url: str) -> None:
    parsed = urlparse(base_url)
    if parsed.scheme == "https" and parsed.hostname:
        return
    if parsed.scheme == "http" and parsed.hostname in LOCAL_HOSTS:
        return
    raise JudgeError("JEV_BASE_URL은 https 주소여야 합니다: {}".format(base_url))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """리다이렉트를 따라가지 않는다. 따라가면 Authorization 헤더가 다른 호스트로 갈 수 있다."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise JudgeError("Jev API가 다른 주소로 보냈습니다 ({} → {}). JEV_BASE_URL을 확인하세요.".format(code, newurl))


_OPENER = urllib.request.build_opener(_NoRedirect)


class DecisionCache:
    """판정 기록. 같은 입력(모델, state, 질문)은 다시 묻지 않는다."""

    def __init__(self, path: Path = CACHE_PATH):
        self.path = path
        self.records: Dict[str, dict] = {}
        self.broken = 0
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    self.records[record["key"]] = record
                except (ValueError, KeyError, TypeError):
                    # 쓰는 도중 끊긴 줄 등. 건너뛰고, 그 질문은 다음에 다시 묻는다
                    self.broken += 1
            if self.broken:
                print("판정 기록에서 깨진 줄 {}개를 건너뜀: {}".format(self.broken, path), file=sys.stderr)

    @staticmethod
    def key(model: str, state, question: dict) -> str:
        blob = json.dumps([model, state, question], ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def get(self, key: str) -> Optional[dict]:
        return self.records.get(key)

    def put(self, record: dict) -> None:
        self.records[record["key"]] = record
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")


class JevJudge:
    name = "jev"

    def __init__(self, api_key: str, base_url: str, model: str,
                 cache: Optional[DecisionCache] = None, timeout: int = JEV_TIMEOUT_SEC):
        check_base_url(base_url)
        self.api_key = api_key
        self.url = base_url.rstrip("/") + "/v1/systemone"
        self.model = model
        self.cache = cache
        self.timeout = timeout
        self.requests = self.cache_hits = self.input_tokens = 0
        self.served = set()                     # 응답에 적힌 실제 모델 버전 (jev-latest가 가리킨 것)

    @classmethod
    def from_env(cls, use_cache: bool = True) -> "JevJudge":
        env = load_env()
        if not env.get("JEV_API_KEY"):
            raise JudgeError(".env에 JEV_API_KEY가 없습니다.")
        return cls(env["JEV_API_KEY"], env["JEV_BASE_URL"], env["JEV_MODEL"],
                   DecisionCache() if use_cache else None)

    def ask(self, state, questions: Dict[str, dict]) -> Dict[str, dict]:
        """state 하나에 대한 질문 여러 개를 한 요청으로 보낸다. 질문 ID별 답을 돌려준다."""
        answers, todo = {}, {}
        for qid, question in questions.items():
            key = DecisionCache.key(self.model, state, question)
            record = self.cache.get(key) if self.cache else None
            if record:
                answers[qid] = record["answer"]
                self.cache_hits += 1
            else:
                todo[qid] = key
        if not todo:
            return answers

        response = self._post({"model": self.model, "state": state,
                               "questions": {qid: questions[qid] for qid in todo}})
        self.input_tokens += (response.get("usage") or {}).get("input_tokens") or 0
        if response.get("model"):
            self.served.add(response["model"])
        for qid, key in todo.items():
            answer = (response.get("answers") or {}).get(qid)
            if answer is None:
                raise JudgeError("응답에 질문 {}의 답이 없습니다.".format(qid))
            answers[qid] = answer
            if self.cache:
                self.cache.put({"key": key, "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                "model_alias": self.model, "model": response.get("model"),
                                "state": state, "question": questions[qid], "answer": answer})
        return answers

    def _post(self, body: dict) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Authorization": "Bearer " + self.api_key, "Content-Type": "application/json"}
        for attempt in range(JEV_MAX_RETRIES + 1):
            request = urllib.request.Request(self.url, data=data, headers=headers, method="POST")
            try:
                with _OPENER.open(request, timeout=self.timeout) as response:
                    self.requests += 1
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as error:
                if error.code in JEV_RETRY_STATUS and attempt < JEV_MAX_RETRIES:
                    time.sleep(2 ** attempt)
                    continue
                detail = error.read().decode("utf-8", "replace")[:1000]
                if error.code == 401:
                    raise JudgeError("인증 실패(401). .env의 JEV_API_KEY를 확인하세요.") from error
                if error.code == 400 and "max_tokens_exceeded" in detail:
                    raise TokenLimitError("입력 한도 초과: 질문 {}개".format(len(body["questions"]))) from error
                raise JudgeError("Jev API 오류 {}: {}".format(error.code, detail)) from error
            except urllib.error.URLError as error:
                raise JudgeError("Jev API에 연결하지 못했습니다 ({}).".format(error.reason)) from error
        raise JudgeError("재시도 횟수를 넘겼습니다.")

    def summary(self) -> str:
        served = ", ".join(sorted(self.served)) or "-"
        return "{} (응답 모델 {}), 요청 {}회, 판정 기록 재사용 {}건, 입력 토큰 {}".format(
            self.model, served, self.requests, self.cache_hits, self.input_tokens)


def ping() -> dict:
    """작은 질문 하나로 연결과 키를 확인한다."""
    return JevJudge.from_env(use_cache=False).ask(
        {"고객사 칸": "에스케이텔레콤(주)"},
        {"client": {"type": "choice", "instructions": "고객사 칸의 표기가 가리키는 회사는 어디인가?",
                    "criteria": {"SK텔레콤": None, "케이티": None, "LG유플러스": None}}},
    )
