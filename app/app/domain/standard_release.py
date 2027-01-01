"""Evidence that a staff decision concerns exactly the reviewed mapping and tables."""

from dataclasses import dataclass
from datetime import date
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, StrictBool, model_validator

from app.domain.standard_rule import Rule, Strict
from app.domain.standard_trial import Digest, Version
from app.domain.statement_meaning import Citation


class Reference(Strict):
    draft: UUID
    version: Version
    base: str = Field(min_length=1, max_length=80)
    digest: Digest
    trial: UUID
    scope: Digest


class Publication(Reference):
    operation: UUID
    review: UUID
    reason: str = Field(min_length=1, max_length=500)


class Release(Publication):
    kind: Literal["release"] = "release"
    row: UUID
    total: Version
    revision: str


class Review(Reference):
    operation: UUID
    accept: StrictBool
    reason: str = Field(min_length=1, max_length=500)


class ReviewReceipt(Review):
    kind: Literal["review"] = "review"
    row: UUID
    total: Version


class Affected(Strict):
    material: UUID
    name: str
    subject: str
    version: Version
    reading: Literal["table"] = "table"
    edition: Version
    original_digest: Digest
    table_digest: Digest
    disclosed: date | None
    periods: tuple[date, ...]


class Impact(Reference):
    total: Version
    items: list[Affected]
    review: ReviewReceipt | None
    can_review: bool
    can_publish: bool
    clearance: Literal[
        "unavailable", "unverified", "ineligible", "eligible", "read_only"
    ]


@dataclass(frozen=True)
class Target:
    item: Affected
    version_id: UUID
    rendition_id: UUID
    description: str
    rows_digest: str


class Control(Strict):
    operation: UUID
    publication: UUID
    expected: UUID
    reason: str = Field(min_length=1, max_length=500)
    action: Literal["pause", "resume", "retry", "rollback"]
    failure: UUID | None = None
    scope: Digest | None = None

    @model_validator(mode="after")
    def check_attempt(self) -> Self:
        if (self.action == "retry") != (self.failure is not None):
            raise ValueError("Only a retry must identify a completed failed attempt")
        if (self.action == "rollback") != (self.scope is not None):
            raise ValueError("Only a rollback requires its current preview")
        return self


class ControlReceipt(Control):
    kind: Literal["control"] = "control"
    draft: UUID
    version: Version
    failed_reason: str | None
    restore: int = 0
    waiting: int = 0
    keep: int = 0
    revision: str | None = None


class Summary(Strict):
    publication: UUID
    revision: str
    last: UUID
    paused: bool
    reversed_by: UUID | None
    can_control: bool
    pending: int
    sent: int
    applied: int
    failed: int
    superseded: int


class Publications(Strict):
    items: list[Summary]
    more: bool


class Calculation(Strict):
    id: UUID
    reading: Literal["table"]
    state: Literal["pending", "sent", "applied", "failed", "superseded"]
    attempt: UUID | None
    reason: str | None
    material: UUID | None
    subject: str | None
    name: str | None
    version: Version | None
    edition: Version | None
    result: Version | None
    can_retry: bool


class Progress(Summary):
    row: UUID | None
    rule: Rule | None
    meaning: Citation | None
    available: bool
    items: list[Calculation]
    more: bool


class Restoration(Strict):
    name: str | None
    material: UUID | None
    version: Version | None
    edition: Version | None
    replacement: Version | None
    outcome: Literal["restore", "waiting", "keep"]


class Rollback(Strict):
    publication: UUID
    last: UUID
    base: str
    scope: Digest
    items: list[Restoration]
    restore: int
    waiting: int
    keep: int
    pending: int
    sent: int
    more: bool
