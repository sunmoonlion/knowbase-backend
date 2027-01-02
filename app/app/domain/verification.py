"""Requirements for this use of a knowledge type, independent of a file's age."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    model_validator,
)

from app.domain.original_evidence import Change, Proof
from app.domain.original_evidence import Purpose as Purpose

Mode = Literal["as_of", "latest"]
Source = Annotated[
    str, Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f-\x9f]+$")
]
Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Seconds = Annotated[int, Field(ge=0, le=2147483647, strict=True)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class Group(_Record):
    """Every group must independently cover the requirement."""

    sources: tuple[Source, ...] = Field(min_length=1, max_length=32)
    combine: StrictBool


class Requirements(_Record):
    modes: tuple[Mode, ...] = Field(min_length=1, max_length=2)
    default_seconds: Seconds
    maximum_seconds: Seconds
    changes: tuple[Change, ...] = Field(min_length=1, max_length=5)
    evidence: tuple[Proof, ...] = Field(min_length=1, max_length=4)
    groups: tuple[Group, ...] = Field(min_length=1, max_length=16)
    allow_known: StrictBool

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.default_seconds > self.maximum_seconds:
            raise ValueError("Default lag exceeds the mandatory limit")
        if "as_of" in self.modes and set(self.evidence) == {"snapshot"}:
            raise ValueError("A point observation cannot establish history")
        sources = [s for g in self.groups for s in g.sources]
        for values in (self.modes, self.changes, self.evidence, sources):
            if len(values) != len(set(values)):
                raise ValueError("Duplicate requirement or source")
        return self


class Key(_Record):
    doc_type: str = Field(min_length=1, max_length=32)
    purpose: Purpose


class Assignment(Key):
    label: str
    can_edit: bool
    can_publish: bool


class Impact(_Record):
    materials: int
    methods: int
    pending: int
    digest: Digest


class Command(Key):
    operation: UUID
    expected: int = Field(ge=0, strict=True)
    impact: Digest
    action: Literal["save", "publish", "retire"]
    requirements: Requirements | None = None
    reason: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def scoped(self) -> Self:
        if not self.operation.int or (
            (self.action == "save") != (self.requirements is not None)
            or (self.action != "save" and "requirements" in self.model_fields_set)
        ):
            raise ValueError("Only a new draft can set requirements")
        return self


class Decision(Key):
    operation: UUID
    revision: int
    action: Literal["save", "publish", "retire"]
    reason: str
    proposal: UUID
    requirements: Requirements
    impact: Impact
    decided_at: AwareDatetime


class Preview(Assignment):
    revision: int
    impact: Impact
    active: Decision | None
    last: Decision | None
    contributed: bool
