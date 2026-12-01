"""JevE 정규화 FastAPI 서버."""

import hmac
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from jev_loop.data import load_env

from app.rds_resources import load_resources_from_rds
from app.routers.normalization import router as normalization_router
from app.routers.reviews import admin_router, router as reviews_router
from app.workers import database_from_env

LOGGER = logging.getLogger(__name__)
INTERNAL_TOKEN_HEADER = "X-Internal-Token"
OPEN_PATHS = {"/health"}   # 쿠버네티스 probe


def create_app(db=None, get_resources=None, internal_token=None):
    """internal_token이 없으면 환경변수 INTERNAL_API_TOKEN(Spring과 같은 값)을 쓴다.

    값이 있으면 /health 말고는 X-Internal-Token이 같아야 받는다. 검토 결정의 actor는 이 토큰을 가진
    Spring이 로그인한 계정으로 넣은 값만 믿는다. 값이 없으면(로컬 개발) 확인하지 않고 경고만 남긴다.
    """
    @asynccontextmanager
    async def lifespan(application):
        owned_db = db is None
        if owned_db:
            load_env()
        database = db if db is not None else database_from_env()
        database.initialize()
        application.state.db = database
        application.state.get_resources = (
            get_resources if get_resources is not None else (lambda: load_resources_from_rds(database))
        )
        application.state.internal_token = internal_token or os.getenv("INTERNAL_API_TOKEN", "").strip() or None
        if application.state.internal_token is None:
            LOGGER.warning("INTERNAL_API_TOKEN이 없어 내부 토큰 확인 없이 받음 (로컬 개발용)")
        try:
            yield
        finally:
            if owned_db:
                database.close()

    application = FastAPI(title="JevE 정규화 API", lifespan=lifespan)

    @application.middleware("http")
    async def require_internal_token(request: Request, call_next):
        expected = getattr(request.app.state, "internal_token", None)
        if expected and request.url.path not in OPEN_PATHS:
            given = request.headers.get(INTERNAL_TOKEN_HEADER, "")
            if not hmac.compare_digest(given.encode(), expected.encode()):
                return JSONResponse(status_code=401, content={"detail": "내부 호출 토큰이 없거나 다릅니다."})
        return await call_next(request)

    application.include_router(normalization_router)
    application.include_router(reviews_router)
    application.include_router(admin_router)

    @application.get("/health")
    def health():
        return {"status": "ok"}

    return application


app = create_app()
