"""Diagnostic and assigned index case responses."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.reading_index import Purpose


class RAGFlowConfigCheckRead(BaseModel):
    enabled: bool
    reachable: bool
    has_default_embedding: bool
    ready: bool
    issues: list[str]
    details: dict = Field(default_factory=dict)


Action = Literal["verify", "retry"]


class IndexRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    operation: UUID
    job: UUID
    revision: int = Field(strict=True, gt=0)
    action: Action
    snapshot: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: str = Field(min_length=1, max_length=240)


class IndexReceipt(BaseModel):
    operation: UUID
    case: UUID
    job: UUID
    at: datetime
    action: Action
    generation: int
    reading: UUID
    purpose: Purpose


class IndexEntry(BaseModel):
    job: UUID
    purpose: Purpose | None
    status: str
    queued: datetime
    updated: datetime
    material: UUID | None = None
    reading: UUID | None = None
    version: int | None = None
    edition: int | None = None
    rule: str | None = None
    step: int = 0
    generation: int = 0
    progress: str | None = None
    failure: str | None = None
    available: bool = False
    case: UUID | None = None
    revision: int | None = None
    assigned: bool = False
    mine: bool = False
    action: Action | None = None
    snapshot: str | None = None


class IndexPage(BaseModel):
    items: list[IndexEntry]
    more: bool
