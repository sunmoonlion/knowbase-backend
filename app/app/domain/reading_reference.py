"""A short-lived reading locator never carries text, annotation or task credentials."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.library_reader import ReadingPin

Purpose = Literal["chat", "work", "expert"]


class Coordinates(BaseModel):
    model_config = ConfigDict(extra="forbid")
    read_id: UUID
    number: int = Field(ge=1, strict=True)
    start: int | None = Field(None, ge=0, strict=True)
    end: int | None = Field(None, gt=0, strict=True)

    @model_validator(mode="after")
    def valid_text_range(self) -> "Coordinates":
        if self.start is None and self.end is None:
            return self
        if self.start is None or self.end is None or self.end <= self.start:
            raise ValueError("select a text range")
        return self


class ReadingOffer(Coordinates):
    operation: UUID
    purpose: Purpose


class ReferenceReceipt(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    operation: UUID
    reference: UUID
    expires_at: datetime
    withdrawn_at: datetime | None


class ReadingReference(BaseModel):
    reference: UUID
    purpose: Purpose
    material_id: UUID
    version_no: int
    sha256: str
    rendition: ReadingPin | None
    kind: Literal["lines", "table", "pages"]
    sheet: int
    number: int
    start: int | None
    end: int | None
    expires_at: datetime
