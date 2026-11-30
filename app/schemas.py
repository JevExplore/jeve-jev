"""정규화 API 요청과 응답 형식."""

from typing import Any, List, Optional

from pydantic import BaseModel, ConfigDict


class ProfileSnapshot(BaseModel):
    model_config = ConfigDict(extra="allow")

    person_id: str
    project: List[dict[str, Any]]


class IngestResult(BaseModel):
    person_id: str
    changed_row_ids: List[str]
    removed_row_ids: List[str]
    unchanged_count: int
    job_ids: List[int]
    ignored_stale: bool
    profile_revision: Optional[int] = None   # 다음 PUT의 If-Match에 넣을 값


class JobStatus(BaseModel):
    job_id: int
    row_id: str
    revision: int
    status: str
    error: Optional[str]
