"""Authorized edition metadata shared by list, comparison and the description editor."""

from datetime import date, datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.classification import Filter, Selection
from app.domain.specialty_display import SpecialtyVocabulary
from app.domain.user_library import ContentOrigin
from app.domain.vocabulary import DOC_CLASSES, DOC_TYPES, class_of

Quality = Literal["missing", "pending", "ready", "review", "failed"]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Query(Closed):
    q: str | None = Field(None, min_length=1, max_length=120)
    material: UUID | None = None
    category: str | None = None
    doc_type: str | None = None
    subject: str | None = Field(None, min_length=1, max_length=64)
    start: date | None = None
    end: date | None = None
    origin: ContentOrigin | None = None
    quality: Quality | None = None
    classification: Filter | None = None
    limit: int = Field(20, ge=1, le=50, strict=True)
    after: UUID | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.start and self.end and self.start > self.end:
            raise ValueError("invalid period")
        if self.category is not None and self.category not in DOC_CLASSES:
            raise ValueError("unknown category")
        if self.doc_type is not None and (
            self.doc_type not in DOC_TYPES
            or self.category
            and self.category != class_of(self.doc_type)
        ):
            raise ValueError("invalid type")
        return self


class Options(BaseModel):
    categories: dict[str, str]
    types: dict[str, tuple[str, str]]
    catalog: SpecialtyVocabulary


class Record(BaseModel):
    edition: UUID
    version: int
    material: UUID
    public: bool
    case: UUID | None
    revision: int | None
    name: str | None
    subject: str | None
    doc_type: str | None
    start: date | None
    end: date | None
    disclosed: date | None
    origin: ContentOrigin
    quality: Quality
    disabled: bool
    current: bool


class Page(BaseModel):
    records: list[Record]
    total: int
    after: UUID | None


class Edit(Closed):
    revision: int = Field(ge=0, strict=True)
    selection: Selection

    @model_validator(mode="after")
    def affiliations_only(self) -> Self:
        if self.selection.industry is not None:
            raise ValueError("research industry is outside the edit")
        return self


class Confirm(Edit):
    operation: UUID
    signature: str = Field(pattern="^[0-9a-f]{64}$")
    reason: str = Field(min_length=2, max_length=120)


class Comparison(BaseModel):
    signature: str
    before: list[str]
    after: list[str]


class Receipt(Comparison):
    operation: UUID
    edition: UUID
    revision: int
    reason: str
    at: datetime


class Open(Closed):
    operation: UUID
    field: Literal["original", "text", "pages", "table"]
    pin: UUID
    part: int = Field(default=0, ge=0, le=1000000, strict=True)

    @property
    def action(self) -> Literal["view"]:
        return "view"


class Delivery(Open):
    edition: UUID
    at: datetime
    size: int
    more: bool
    content: str | None = None


class Reading(BaseModel):
    pin: UUID | None
    kind: str
    number: int
    rule: str
    quality: Quality
    facts: int | None
    raw: int | None


class Source(BaseModel):
    edition: UUID
    digest: str
    location: str | None
    size: int
    media: str
    received: datetime
    references: int
    grants: int
    reads: int


class Detail(BaseModel):
    record: Record
    versions: list[Record]
    readings: list[Reading]
    sources: list[Source]
    read_access: Literal["view", "receipt", "none"]
    editable: bool
    description_revision: int | None
    groups: dict[str, list[str]]
    paths: list[str]
    saved_paths: list[str]
    history: list[Receipt]
