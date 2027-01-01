"""Bind a published record type to a steward-verified table in one version."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.application.dto.origin_review import Note, Source
from app.domain.fact_members import MemberRule, Record
from app.domain.original_evidence import Token


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(gt=0, strict=True)
    operation: UUID
    reason: Note
    sheet: int = Field(ge=0, lt=50, strict=True)
    kind: Token
    columns: dict[Token, Annotated[int, Field(ge=0, lt=200, strict=True)]] = Field(
        max_length=32
    )


class Confirm(Proposal):
    preview: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirm: bool = Field(strict=True)


class Comparison(BaseModel):
    total: int
    new: int
    same: int
    corrected: int
    omitted: int
    empty: int
    issues: dict[str, int]


class Preview(Comparison):
    case: UUID
    revision: int
    operation: UUID
    preview: str
    offset: int
    rows: list[Record]


class Receipt(Comparison):
    case: UUID
    revision: int
    operation: UUID
    at: datetime
    confirmed: bool
    material: UUID
    version: int
    policy: str
    sheet: int
    kind: str


class Review(BaseModel):
    case: UUID
    revision: int
    source: Source
    publication: str
    terms: dict[str, str]
    policy: str
    digest: str
    rules: dict[str, MemberRule]
    sheets: list[str]
    sheet: int
    headers: list[str]
    last: Receipt | None
    mapping: Proposal | None
