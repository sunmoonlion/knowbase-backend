"""The case fixes the subject and edition. The operator selects only a lookup key."""

from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.authorizations import PinnedRendition


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Source(Strict):
    revision: int = Field(ge=1)
    operation: UUID


class Refer(Source):
    reason: Literal["correction", "security", "appeal"]


class Report(Source):
    outcome: Literal["confirmed", "discrepancy", "incomplete"]


class Resolution(Report):
    case: UUID
    at: datetime


class Referral(Refer):
    origin: UUID
    case: UUID
    at: datetime
    outcome: Literal["confirmed", "discrepancy", "incomplete"] | None


class Position(Strict):
    after: UUID | None = None
    limit: int = Field(default=20, ge=1, le=50)


class Find(Position):
    revision: int = Field(ge=1)
    by: Literal["material", "authorization", "task", "call"] | None = None
    match: str | None = Field(
        default=None, min_length=1, max_length=160, pattern=r"^[^\x00-\x1f\x7f]+$"
    )

    @model_validator(mode="after")
    def complete(self) -> Self:
        if (self.by is None) != (self.match is None) or (
            self.match and self.match.strip() != self.match
        ):
            raise ValueError("Choose a key and an exact reference")
        return self


class Scope(Strict):
    case: UUID
    revision: int
    received: datetime
    origin: UUID
    reason: str
    material: UUID
    version: int
    beneficiary: str
    bytes_used: int | None
    quota_bytes: int | None


class Work(Strict):
    items: list[Scope]
    after: UUID | None
    checked_at: datetime


class Entry(Strict):
    id: UUID
    at: datetime
    kind: Literal["permission", "binding", "read", "format", "check"]
    version: int | None
    app: str | None
    purpose: str | None
    basis: str | None
    authorization: UUID | None
    task: str | None
    call: UUID | None
    revision: int | None
    allowed: str | None
    operation: UUID | None
    rule: str | None
    renditions: list[PinnedRendition]
    transfer: Literal["denied", "permitted", "unverified"]
    current: Literal["active", "scheduled", "unverified", "ended", "expired"]
    until: datetime | None
    missing: bool


class History(Strict):
    scope: Scope
    checked_at: datetime
    items: list[Entry]
    after: UUID | None
