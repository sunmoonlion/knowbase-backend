"""Evidence that a staff decision concerns exactly the reviewed mapping and tables."""

from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import Field, StrictBool

from app.domain.standard_rule import Strict
from app.domain.standard_trial import Digest, Version


class Reference(Strict):
    draft: UUID
    version: Version
    base: str = Field(min_length=1, max_length=80)
    digest: Digest
    trial: UUID
    scope: Digest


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
