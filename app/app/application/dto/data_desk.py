"""One command vocabulary for the two independently authorized data desks."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application.dto.contributions import Filing
from app.domain.processing_order import SourceReturn


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Context(Strict):
    action: Literal["context"]


class Protected(Strict):
    policy: str = Field(pattern=r"^[0-9a-f]{64}$")
    nonce: str = Field(min_length=32, max_length=128)


class Choose(Protected):
    action: Literal["select"]
    role: str = Field(max_length=96)


class Position(Strict):
    due_at: datetime | None
    received_at: datetime
    id: UUID
    rank: int = Field(ge=0, le=1)


class Queue(Protected):
    action: Literal["queue"]
    view: Literal["mine", "available", "supervise"]
    term: str = Field(default="", max_length=96, pattern=r"^[\w .\-]*$")
    due_only: bool = False
    after: Position | None = None
    limit: int = Field(default=10, ge=1, le=40)


class Inspect(Protected):
    action: Literal["detail"]
    case_id: UUID
    revision: int = Field(ge=1)


class Receipt(Protected):
    action: Literal["receipt"]
    operation: UUID
    case_id: UUID
    revision: int = Field(ge=1)


class Change(Protected):
    action: Literal["claim", "assign"]
    case_id: UUID
    revision: int = Field(ge=1)
    operation: UUID
    recipient: UUID | None = None
    reason: str = Field(default="", max_length=240)

    @model_validator(mode="after")
    def target(self):
        if self.action == "assign" and (not self.recipient or not self.reason.strip()):
            raise ValueError("Reassignment needs a recipient and reason")
        if self.action == "claim" and (self.recipient or self.reason):
            raise ValueError("Claim is for the current operator")
        return self


Command = Annotated[
    Context | Choose | Queue | Inspect | Change | Receipt,
    Field(discriminator="action"),
]


CaseKind = Literal[
    "job",
    "origin",
    "quality",
    "members",
    "access",
    "evidence",
    "disposal",
    "contribution",
]


class Entry(Strict):
    id: UUID
    duty: str
    label: str
    # The desk also validates replies from KnowFeed. Only KnowFeed owns returns.
    kind: CaseKind | Literal["return"]
    filing: Filing | None = None
    revision: int
    received_at: datetime
    due_at: datetime | None
    assigned: bool
    rank: int
    action: Literal["claim", "assign", "detail"]


class Record(Strict):
    revision: int
    kind: str
    at: datetime


class Candidate(Strict):
    actor_id: UUID
    label: str


class SourceReview(Strict):
    request: SourceReturn
    delivery: UUID
    job: UUID
    attempt: UUID
    channel: str
    document: str
    started: datetime
    finished: datetime


class DeskResult(Strict):
    app: Literal["knowfeed", "knowbase"]
    policy: str
    current: str | None
    assigned: tuple[str, ...]
    nonce: str
    operator: UUID
    at: datetime
    items: list[Entry] = Field(default_factory=list)
    count: int | None = None
    more: bool = False
    source_id: UUID | None = None
    source_review: SourceReview | None = None
    history: list[Record] = Field(default_factory=list)
    candidates: list[Candidate] = Field(default_factory=list)
    receipt: UUID | None = None
    revision: int | None = None
