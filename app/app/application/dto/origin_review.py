"""Governance can supplement missing evidence. It cannot rewrite a publication."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.original_evidence import Token

Outcome = Literal["new", "forward", "correction", "return"]
Note = Annotated[str, Field(min_length=1, max_length=500)]


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(gt=0, strict=True)
    operation: UUID
    action: Literal["supplement", "return"]
    additions: dict[Token, Token] = Field(max_length=16)
    evidence: Note
    reason: Note


class Confirm(Proposal):
    preview: str = Field(pattern="^[0-9a-f]{64}$")


class Source(BaseModel):
    delivery: UUID
    channel: str
    document: str
    evidence: str | None
    name: str
    digest: str
    received: datetime
    fields: dict[str, str | None]
    material: UUID | None = None
    version: int | None = None
    facts: int = 0
    references: int = 0
    reads: int = 0


class Review(BaseModel):
    case: UUID
    revision: int
    rule: str
    policy: str
    received_policy: str
    kind: str
    description: str | None
    normalized: dict[str, str]
    reason: str
    required: tuple[str, ...]
    can_supplement: bool
    missing: list[str]
    incoming: Source
    prior: Source | None


class Assessment(BaseModel):
    review: Review
    outcome: Outcome
    preview: str


class Resolution(BaseModel):
    case: UUID
    operation: UUID
    revision: int
    outcome: Outcome
    handoff: UUID
    material: UUID | None
    version: int | None
    at: datetime
