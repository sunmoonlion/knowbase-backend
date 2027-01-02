"""Only owner-visible evidence leaves the recycle bin."""

from datetime import date, datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

Basis = Literal["rights", "privacy", "safety", "retention"]
State = Literal[
    "recycled",
    "restored",
    "held",
    "clearing",
    "retained",
    "cleared",
    "stopped",
    "reconcile",
    "restricted",
    "review",
    "returned",
    "approved",
]
Effect = Literal[
    "display",
    "expert",
    "frozen",
    "market",
    "holding",
    "purchase",
    "use",
    "grant",
    "subscription",
    "processing",
    "processing_permission",
    "organization",
    "knowledge",
    "index",
    "reference",
    "evidence",
    "sharing",
    "contribution",
    "contribution_review",
    "method",
    "trial",
    "unconfirmed",
    "supply",
    "restriction",
]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Version(BaseModel):
    version: int
    size: int
    created: datetime
    effects: list[Effect]


class Folder(BaseModel):
    id: UUID
    name: str


class Preview(BaseModel):
    material: UUID
    preview: str
    name: str
    versions: list[Version]
    folders: list[Folder]
    policy_days: int | None


class Remove(Strict):
    operation: UUID
    preview: str = Field(pattern="^[a-f0-9]{64}$")


class Restore(Strict):
    operation: UUID
    action: Literal["restore"]
    revision: int = Field(ge=1, strict=True)


class Clear(Strict):
    action: Literal["clear"]
    revision: int = Field(ge=1, strict=True)
    operation: UUID
    preview: str = Field(pattern="^[a-f0-9]{64}$")


class Stop(Strict):
    action: Literal["stop"]
    revision: int = Field(ge=1, strict=True)
    operation: UUID


class Plan(BaseModel):
    version: int
    effect: Literal["erase", "release", "review"]
    reasons: list[Effect]


class Clearance(BaseModel):
    preview: str
    versions: list[Plan]


ContentPart = Literal[
    "relations",
    "original",
    "text",
    "pages",
    "facts",
    "derivatives",
    "cache",
    "supply",
]
Part = ContentPart | Literal["index"]
StepState = Literal[
    "waiting",
    "executing",
    "unknown",
    "released",
    "cleared",
    "retained",
    "failed",
    "stopped",
]


class Step(BaseModel):
    operation: UUID
    version: int
    part: ContentPart | Literal["web_index", "evidence_index"]
    state: StepState
    reasons: list[Effect]
    updated: datetime
    keep_until: datetime | None = None


class Receipt(BaseModel):
    operation: UUID
    record: UUID
    action: str
    state: State
    revision: int
    at: datetime


class Record(BaseModel):
    kind: Literal["recycle", "special"]
    record: UUID
    material: UUID
    revision: int
    name: str | None
    state: State
    started: datetime
    due: datetime | None
    folders: list[str]


class Detail(Record):
    versions: list[Version]
    history: list[Receipt]
    recoverable: bool
    clearance: Clearance | None
    steps: list[Step]
    stoppable: bool
    review_at: datetime | None
    retention_reason: Basis | None


class Search(Strict):
    name: str | None = Field(None, min_length=1, max_length=200)
    state: State | None = None
    start: date | None = None
    end: date | None = None
    after: UUID | None = None
    limit: int = Field(default=20, strict=True, ge=1, le=50)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.start and self.end and self.end < self.start:
            raise ValueError("Check the date range")
        return self


class Page(BaseModel):
    records: list[Record]
    after: UUID | None
