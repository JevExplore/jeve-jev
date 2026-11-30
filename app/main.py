"""JevE 정규화 FastAPI 서버."""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from jev_loop.data import load_env
from jev_loop.project_row import load_resources

from app.routers.normalization import router as normalization_router
from app.routers.reviews import admin_router, router as reviews_router
from app.workers import database_from_env


def create_app(db=None, get_resources=load_resources):
    @asynccontextmanager
    async def lifespan(application):
        if db is None:
            load_env()
        database = db if db is not None else database_from_env()
        database.initialize()
        application.state.db = database
        application.state.get_resources = get_resources
        yield

    application = FastAPI(title="JevE 정규화 API", lifespan=lifespan)
    application.include_router(normalization_router)
    application.include_router(reviews_router)
    application.include_router(admin_router)

    @application.get("/health")
    def health():
        return {"status": "ok"}

    return application


app = create_app()
