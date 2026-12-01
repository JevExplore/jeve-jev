"""List User2 review cards and record their decisions."""

from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.services import reviews


router = APIRouter(prefix="/reviews", tags=["reviews"])


class ReviewOpening(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    row_id: str = Field(min_length=1)
    source_revision: int = Field(ge=1)
    branch: Literal["client_project", "tech", "role"]


class AliasRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=200)
    item_id: str = Field(min_length=1)


class ReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: Literal["approve", "changes_requested"]
    decision_revision: int = Field(ge=1)
    actor: str = Field(min_length=1, max_length=100)
    note: Optional[str] = Field(default=None, max_length=2000)
    item_ids: Optional[list[str]] = None
    project_id: Optional[str] = Field(default=None, min_length=1)
    client_id: Optional[str] = Field(default=None, min_length=1)
    pre_hire: Optional[bool] = None
    # "승인 + 사전 추가": 이 표기를 사전에 넣어 다음부터 사전에서 확정. 승인(approve)일 때만.
    # aliases를 비우면 카드의 걸린 표기가 하나이고 새로 고른 코드가 하나일 때 그 둘을 짝지어 넣는다
    register_alias: bool = False
    aliases: Optional[list[AliasRegistration]] = None


@router.get("")
def list_reviews(request: Request, response: Response, person_id: Optional[str] = None,
                 status: Literal["open", "resolved", "changes_requested", "superseded"] = "open",
                 limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                 cursor: Optional[str] = Query(None, max_length=50)):
    """본문은 예전처럼 카드 배열. 전체 건수는 X-Total-Count, 다음 페이지가 있으면 X-Next-Cursor 헤더로 준다."""
    if offset and cursor:
        raise HTTPException(status_code=422, detail="offset과 cursor는 같이 쓸 수 없습니다.")
    try:
        page, next_cursor, total_count = reviews.list_reviews(
            request.app.state.db, person_id, status, limit, offset, cursor
        )
    except reviews.InvalidCursor as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    response.headers["X-Total-Count"] = str(total_count)
    if next_cursor:
        response.headers["X-Next-Cursor"] = next_cursor
    return page


@router.post("")
def open_review(request: Request, opening: ReviewOpening):
    try:
        return reviews.open_review(request.app.state.db, opening.row_id, opening.source_revision, opening.branch)
    except reviews.ReviewNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except reviews.ReviewConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/{task_id}/decision")
def decide(request: Request, task_id: int, decision: ReviewDecision):
    try:
        return reviews.decide(request.app.state.db, task_id, decision.model_dump(), request.app.state.get_resources)
    except reviews.ReviewNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except reviews.ReviewConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except reviews.InvalidDecision as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


# 관리자 홈 요약, 처리 내역 (#38). server가 /api/v1/admin/dashboard, /api/v1/admin/changes로 중계
admin_router = APIRouter(tags=["admin"])


@admin_router.get("/dashboard/summary")
def dashboard_summary(request: Request, top: int = Query(10, ge=1, le=50)):
    """정규화 진행(행 수), 갈래별 대기, 확신도 구간, 가장 오래 기다린 일수, 최근 7일 승인 수(KST), 반복해서 걸린 표기."""
    return reviews.dashboard_summary(request.app.state.db, top)


@admin_router.get("/changes")
def list_changes(request: Request, limit: int = Query(50, ge=1, le=200),
                 before: Optional[str] = Query(None, max_length=100)):
    """처리 내역 최신 순. 다음 페이지는 응답 next_before를 before로."""
    return reviews.list_changes(request.app.state.db, request.app.state.get_resources, limit, before)
