"""List User2 review cards and record their decisions."""

from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.services import reviews


router = APIRouter(prefix="/reviews", tags=["reviews"])


class ReviewOpening(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    row_id: str = Field(min_length=1)
    source_revision: int = Field(ge=1)
    branch: Literal["client_project", "tech", "role"]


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


@router.get("")
def list_reviews(request: Request, person_id: Optional[str] = None,
                 status: Literal["open", "resolved", "changes_requested", "superseded"] = "open",
                 limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    return reviews.list_reviews(request.app.state.db, person_id, status, limit, offset)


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
