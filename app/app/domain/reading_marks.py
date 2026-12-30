"""Offsets count Unicode code points in a single returned line or page."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.library_reader import ReadingPin
from app.domain.reading_reference import Coordinates

Note = Annotated[str, Field(max_length=2000, pattern=r"^[^\x00]*$")]


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: UUID
    expected: int = Field(ge=0, strict=True)


class Locate(Change, Coordinates):
    action: Literal["position", "bookmark", "highlight"]
    note: Note = ""

    @model_validator(mode="after")
    def check_selection(self) -> "Locate":
        if self.action == "highlight":
            if self.start is None:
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
