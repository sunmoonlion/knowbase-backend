"""Offsets count Unicode code points in a single returned line or page."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.library_reader import ReadingPin

Note = Annotated[str, Field(max_length=2000, pattern=r"^[^\x00]*$")]


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: UUID
    expected: int = Field(ge=0, strict=True)


class Locate(Change):
    action: Literal["position", "bookmark", "highlight"]
    read_id: UUID
    number: int = Field(ge=1, strict=True)
    start: int | None = Field(None, ge=0, strict=True)
    end: int | None = Field(None, gt=0, strict=True)
    note: Note = ""

    @model_validator(mode="after")
    def check_selection(self):
        if self.action == "highlight":
            if self.start is None or self.end is None or self.end <= self.start:
                raise ValueError("select a text range")
        elif self.start is not None or self.end is not None or self.note:
            raise ValueError("only highlights accept a range or note")
        return self


class Edit(Change):
    action: Literal["edit"]
    mark_id: UUID
    note: Note


class Remove(Change):
    action: Literal["remove"]
    mark_id: UUID


Decision = Annotated[Locate | Edit | Remove, Field(discriminator="action")]


class MarkReceipt(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    operation: UUID
    mark_id: UUID
    revision: int
    action: Literal["position", "bookmark", "highlight", "edit", "remove"]
    item_id: UUID
    version_no: int


class Anchor(BaseModel):
    kind: Literal["position", "bookmark", "highlight"]
    sha256: str
    rendition: ReadingPin | None
    sheet: int
    number: int
    start: int | None
    end: int | None
    note: str


class Mark(Anchor):
    mark_id: UUID
    revision: int
