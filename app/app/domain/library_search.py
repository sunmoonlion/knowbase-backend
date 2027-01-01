"""本人知识清单的检索条件和分栏统计。"""

from dataclasses import dataclass
from typing import Literal, Self, get_args
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    Json,
    field_validator,
    model_validator,
)

from app.domain.attribute_rules import AttributeFilter
from app.domain.classification import Filter, IndustryCode, SpecialtyCode
from app.domain.method_classification import MethodAssignment
from app.domain.personal_methods import (
    Closed,
    Description,
    DescriptionFields,
    Kind,
    Reference,
    Source,
)
from app.domain.user_library import CATEGORY_OF_BASIS, Basis, ShelfEntry
from app.domain.vocabulary import (
    DOC_CLASSES,
    check_doc_type,
    class_of,
)


class MaterialTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    material_id: UUID
    version_no: int = Field(ge=1, strict=True)


ReadingKind = Literal["text", "pages", "table"]
READING_KINDS: tuple[ReadingKind, ...] = get_args(ReadingKind)


@dataclass(frozen=True)
class ListedEntry(ShelfEntry):
    visible_version_count: int
    shown: tuple[str, ...]
    ready_readings: tuple[ReadingKind, ...]


class MethodQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Kind | None = None
    source: Source | None = None
    q: str = Field(default="", max_length=200)
    order: Literal["recent", "name"] = "recent"
    limit: int = Field(default=30, ge=1, le=50)
    cursor: str | None = Field(default=None, min_length=1, max_length=100)
    method_id: UUID | None = None
    version: int | None = Field(default=None, ge=1, le=2147483647)
    classification: Json[Filter] | None = None


class MethodSummary(Reference):
    classification: MethodAssignment | None
    title: Description
    purpose: Description
    id: UUID
    sources: list[Source]
    updated_at: AwareDatetime
    conflict: bool
    eligibility: Literal["unverified"] = "unverified"


class HeldMethod(MethodSummary, DescriptionFields):
    pass


class VisibleBranches(Closed):
    revision: int
    services: dict[IndustryCode, list[SpecialtyCode]]


class MethodPage(Closed):
    classification_pending: int
    items: list[MethodSummary]
    total: int
    next_cursor: str | None


class ShelfQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    folder: UUID | Literal["unfiled"] | None = None
    category: str | None = None
    basis: Basis | None = None
    topic: str = Field(default="", max_length=32)
    classification: Json[Filter] | None = None
    data_format: str = Field(default="", max_length=16)
    attributes: Json[AttributeFilter] | None = None
    q: str = Field(default="", max_length=200)
    subject: str = Field(default="", max_length=64)
    doc_class: str = Field(default="", max_length=32)
    doc_type: str = Field(default="", max_length=32)
    year: int | None = Field(default=None, ge=1, le=9999)
    shown_to: Literal["none", "market", "app:knowbench", "app:knowlab"] | None = None
    unconfirmed: bool = False
    order: Literal["recent", "name", "period", "disclosed"] = "recent"
    limit: int = Field(default=30, ge=1, le=50)
    cursor: str | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def applicable(self) -> Self:
        if self.doc_class and self.doc_class not in DOC_CLASSES:
            raise ValueError("unknown document class")
        if self.doc_type:
            check_doc_type(self.doc_type)
            if self.doc_class and class_of(self.doc_type) != self.doc_class:
                raise ValueError("document type outside selected class")
        return self

    @field_validator("category")
    @classmethod
    def known_category(cls, value: str | None) -> str | None:
        if value is not None and value not in CATEGORY_OF_BASIS.values():
            raise ValueError("unknown category")
        return value


class ShelfWindow(BaseModel):
    overall: int
    basis_counts: dict[str, int]
    years: list[int]
    unconfirmed: int
    classification_pending: int
    total: int
    next_cursor: str | None
