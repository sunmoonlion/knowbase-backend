"""A review can identify an edition without disclosing the private filename."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.application.dto.disposal import Receipt, State, Strict, Version
from app.domain.user_runs import Process

Basis = Literal["rights", "privacy", "safety", "retention"]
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


Decision = Annotated[
    Disable | Reading | Purpose | Release | Decline, Field(discriminator="action")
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


class Result(Receipt):
    case: UUID
    next_case: UUID | None
    versions: list[int]
    value: str | None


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
