"""Immutable, scope-bound proposals. Labels are for discovery only."""

from datetime import date, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, StrictBool, StringConstraints, model_validator

from app.domain.classification import IndustryCode, Selection
from app.domain.meaning_import import Digest, Model, Origin
from app.domain.semantic_catalog import (
    Concept,
    Identifier,
    fingerprint,
    normalize_label,
)

Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)
]
Explanation = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)
]
Kind = Literal["role", "dimension", "term", "mapping"]
Action = Literal[
    "save", "submit", "return", "approve", "cancel", "publish", "retire", "block"
]


class Alias(Model):
    name: Label
    language: str = Field(pattern=r"^[a-zA-Z]{2,8}(-[a-zA-Z0-9]{1,8})*$")
    context: Label
    industry: IndustryCode | None = None


class Definition(Model):
    name: Label
    description: Explanation
    applies: Explanation
    excludes: Explanation
    positive: Explanation
    negative: Explanation
    basis: Explanation
    since: date | None = None
    until: date | None = None
    classification: Selection
    aliases: tuple[Alias, ...] = Field(default=(), max_length=32)

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if self.since and self.until and self.since > self.until:
            raise ValueError("Invalid applicability interval")
        if normalize_label(self.positive) == normalize_label(self.negative):
            raise ValueError("Examples must distinguish outcomes")
        if len(set(self.aliases)) != len(self.aliases):
            raise ValueError("Duplicate alias")
        return self

    def labels(self) -> list[str]:
        return sorted(
            {normalize_label(n) for n in [self.name, *(a.name for a in self.aliases)]}
        )

    def dependencies(self) -> tuple[UUID, ...]:
        return ()


class Role(Definition):
    kind: Literal["role"]


class Dimension(Definition):
    kind: Literal["dimension"]
    domain: Label
    values: tuple[Label, ...] = Field(default=(), max_length=100)
    comparison: Literal["exact", "set", "period"]
    identity: StrictBool

    @model_validator(mode="after")
    def unique_values(self) -> Self:
        if len(set(map(normalize_label, self.values))) != len(self.values) or (
            self.comparison == "period" and self.values
        ):
            raise ValueError("Check the value domain")
        return self


class Condition(Model):
    axis: UUID
    value: Label


class Axis(Model):
    version: UUID
    need: Literal["required", "conditional", "irrelevant"]
    when: Condition | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.need == "conditional") != bool(self.when):
            raise ValueError("Only a conditional requirement takes a predicate")
        return self


class Term(Definition):
    kind: Literal["term"]
    roles: tuple[UUID, ...] = Field(min_length=1, max_length=24)
    dimensions: tuple[Axis, ...] = Field(max_length=64)

    def dependencies(self) -> tuple[UUID, ...]:
        return (*self.roles, *(a.version for a in self.dimensions))

    @model_validator(mode="after")
    def required_condition(self) -> Self:
        refs = self.dependencies()
        required = {a.version for a in self.dimensions if a.need == "required"}
        if len(set(refs)) != len(refs) or any(
            a.when and a.when.axis not in required for a in self.dimensions
        ):
            raise ValueError(
                "Choose distinct published roles and axes with a required condition key"
            )
        return self


class Mapping(Definition):
    kind: Literal["mapping"]
    start: UUID
    target: UUID
    relation: Literal[
        "related", "equivalent", "specializes", "conditional", "conversion", "blocked"
    ]
    conditions: tuple[Condition, ...] = Field(default=(), max_length=32)
    conversion: Label | None = None

    def dependencies(self) -> tuple[UUID, ...]:
        return (self.start, self.target)

    @model_validator(mode="after")
    def direction(self) -> Self:
        if self.start == self.target:
            raise ValueError("Choose two distinct released definitions")
        if (self.relation == "conversion") != bool(self.conversion):
            raise ValueError("Only conversions cite a transformation")
        if self.relation == "conditional" and not self.conditions:
            raise ValueError("Missing conditions")
        if len({a.axis for a in self.conditions}) != len(self.conditions):
            raise ValueError("Duplicate condition key")
        return self


Document = Annotated[Role | Dimension | Term | Mapping, Field(discriminator="kind")]


class Anchor(Model):
    batch: UUID
    code: Identifier


class Source(Anchor):
    context: Digest
    concept: Concept
    digest: Digest


class Change(Anchor):
    action: Action
    base: UUID | None = None
    document: Document | None = None
    reason: Explanation | None = None

    @model_validator(mode="after")
    def payload(self) -> Self:
        if self.action == "save":
            if not self.document or self.reason:
                raise ValueError("Provide the proposed document")
        elif self.document or not self.reason or not self.base:
            raise ValueError("Decisions require the last operation and a reason")
        return self


class Confirm(Model):
    operation: UUID
    change: Change
    preview: Digest


class Summary(Anchor):
    operation: UUID
    term: UUID
    revision: int
    version: UUID
    context: Digest
    name: Label
    kind: Kind
    action: Action
    created_at: datetime
    digest: Digest


class Snapshot(Summary):
    document: Document


Issue = Literal["conflict", "review"]


class FieldUse(Model):
    version: UUID
    drafts: int
    facts: int
    pending: int
    sent: int


class Impact(Model):
    current: UUID | None
    clearance: Digest | None
    checked: datetime | None
    dependencies: list[Summary]
    similar: list[Summary]
    affected: list[Summary]
    references: list[str]
    usage: FieldUse | None = None
    usage_digest: Digest | None = None
    sequence: int
    issues: list[Issue]
    digest: Digest

    def evidence(self) -> str:
        return fingerprint(
            self.model_dump(
                mode="json",
                exclude={
                    "digest",
                    "checked",
                    "clearance",
                    "issues",
                    "sequence",
                    "usage",
                },
            )
        )


class Receipt(Snapshot):
    base: UUID | None
    actor: str
    reason: str | None
    impact: Impact
    sequence: int | None
    manifest: Digest | None


class Access(Model):
    draft: bool
    review: bool
    publish: bool


class Filter(Model):
    batch: UUID | None = None
    code: Identifier | None = None
    operation: UUID | None = None
    kind: Kind | None = None
    context: Digest | None = None
    industry: IndustryCode | None = None
    status: Action | None = None
    uses: UUID | None = None
    dispute: Literal["conflict", "clear"] | None = None
    name: Label | None = None
    offset: int = Field(default=0, ge=0, le=2147483600)

    @model_validator(mode="after")
    def focus(self) -> Self:
        if (self.batch is None) != (self.code is None) or (
            self.batch and self.operation
        ):
            raise ValueError("Choose an accepted row or an operation")
        return self


class Node(Model):
    code: str
    label: str
    industry: str | None = None


class State(Model):
    usage: FieldUse | None
    document: Document
    version: UUID
    revision: int
    operation: UUID
    sequence: int
    status: Literal["available", "superseded", "dependency", "retire", "block"]
    digest: Digest


class Desk(Model):
    states: list[State]
    grants: dict[Digest, Access]
    origins: list[Origin]
    sources: list[Source]
    records: list[Summary]
    more: bool
    options: list[Snapshot]
    current: Receipt | None
    history: list[Summary]
    actions: list[Action]
    classification: int
    industries: list[Node]
    specialties: list[Node]
