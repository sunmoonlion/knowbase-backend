"""A review can identify an edition without disclosing the private filename."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field

from app.application.dto.disposal import (
    Basis,
    Plan,
    Receipt,
    State,
    Step,
    Strict,
    Version,
)
from app.domain.user_runs import Process

Revision = Annotated[int, Field(ge=1, strict=True)]


class Request(Strict):
    operation: UUID
    revision: Revision
    reason: Basis


class Referral(Request):
    origin: UUID
    outcome: Literal["applied", "released", "declined", "forwarded"] | None
    case: UUID
    at: datetime


class Command(Strict):
    operation: UUID
    revision: Revision
    preview: str = Field(pattern="^[0-9a-f]{64}$")


class Disable(Command):
    action: Literal["disable"]
    reason: Basis


class Reading(Command):
    action: Literal["reading"]
    reason: Basis
    value: Literal["text", "pages", "table"]


class Purpose(Command):
    action: Literal["purpose"]
    reason: Basis
    value: Process


class Release(Command):
    action: Literal["release"]
    reason: Literal["resolved", "mistake"]


class Decline(Command):
    action: Literal["decline"]
    reason: Literal["unfounded", "insufficient"]


SpecialEffect = Literal["erase", "release"]
Authority = Annotated[str, Field(min_length=1, max_length=96, pattern=r"^[\w./-]+$")]


class RetentionDecision(Command):
    action: Literal["supplement", "proceed"]
    reason: Basis
    reference: Authority


class Retain(Command):
    action: Literal["retain"]
    reason: Basis
    reference: Authority
    next_review: AwareDatetime


class Note(BaseModel):
    operation: UUID
    action: Literal["supplement", "retain", "proceed"]
    reason: Basis
    reference: Authority
    at: datetime
    next_review: datetime | None


class Retention(BaseModel):
    origin: Literal["clear", "expire"]
    due: datetime | None
    next_review: datetime
    plans: list[Plan]
    notes: list[Note]
    can_proceed: bool


class RequestSpecial(Command):
    action: Literal["request_special"]
    reason: Literal["privacy"]
    authority: Authority
    effect: SpecialEffect
    until: AwareDatetime


class Approve(Command):
    action: Literal["approve"]
    reason: Literal["verified", "narrowed"]
    application: UUID
    effect: SpecialEffect
    until: AwareDatetime


class Execute(Command):
    action: Literal["execute", "resume"]
    reason: Literal["confirmed"]
    approval: UUID


class ReturnSpecial(Command):
    action: Literal["return_special"]
    reason: Literal["insufficient", "expired", "changed"]


class Mandate(BaseModel):
    operation: UUID
    authority: Authority
    effect: SpecialEffect
    until: AwareDatetime


class Special(BaseModel):
    plan: Plan
    application: Mandate | None
    approval: Mandate | None
    changed: bool
    remaining: list[Step]


Decision = Annotated[
    Disable
    | Reading
    | Purpose
    | Release
    | Decline
    | RequestSpecial
    | Approve
    | Execute
    | ReturnSpecial
    | RetentionDecision
    | Retain,
    Field(discriminator="action"),
]


class Limit(BaseModel):
    record: UUID
    facet: Literal["reading", "purpose", "disable"]
    value: str
    versions: list[int]


class Workspace(BaseModel):
    case: UUID
    revision: int
    preview: str
    material: UUID
    version: int
    versions: list[Version]
    disclosure: bool
    reason: str
    limits: list[Limit]
    record: UUID | None
    record_revision: int | None
    source: str
    special: Special | None
    retention: Retention | None


class Result(Receipt):
    case: UUID
    next_case: UUID | None
    versions: list[int]
    value: str | None
    mandate: Mandate | None
    note: Note | None


class Update(BaseModel):
    revision: int
    state: State
    at: datetime
    action: str


class Progress(BaseModel):
    record: UUID
    revision: int
    state: State
    updates: list[Update]
    steps: list[Step]
