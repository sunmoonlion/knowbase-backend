"""KnowFeed may read a private original only for the selected processing item."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.processing_order import Kind


class ProcessingChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: UUID
    kind: Kind
    quote: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProcessingItem(BaseModel):
    kind: Kind
    rule: str
    status: Literal[
        "available",
        "queued",
        "unconfirmed",
        "failed",
        "ready",
        "withdrawn",
        "restricted",
    ]
    operation: UUID | None = None
    updated_at: datetime | None = None
    rendition_no: int | None = None
    quote: str | None = None
    fee_minor: Literal[0] | None = None
    reason: str | None = None
    can_withdraw: bool = False
