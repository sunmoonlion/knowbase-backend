"""Versioned object types are separate from both documents and real entities."""

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from app.domain.original_evidence import Instant, Token
from app.domain.verification import Digest

Code = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")]
Reason = Annotated[str, Field(min_length=1, max_length=500)]
Revision = Annotated[int, Field(strict=True, ge=0, le=2147483646)]
Action = Literal["save", "publish", "retire"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class Mandate(Record):
    domain: Code
    assignment: UUID
    can_edit: bool
    can_review: bool
    can_publish: bool


class Source(Record):
    channel: Token
    kind: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")


class Identifier(Source):
    namespace: Code
    entity: Code
    field: str = Field(pattern=r"^(issuer|subject|dimension\.[a-z][a-z0-9_]{0,47})$")
    reliable: StrictBool


class Named(Record):
    code: Code
    name: Token
    # A purely local label never grants a method or hand-off a business meaning.
    meaning: UUID | None = None


class Relation(Named):
    source: Code
    target: Code
    exclusive: StrictBool


class Attribute(Named):
    source: Code
    value: Literal["text", "date", "number", "boolean", "fact"]


class Rule(Record):
    since: Instant
    until: Instant | None = None
    zone: Token
    entities: tuple[Named, ...] = Field(min_length=1, max_length=128)
    identifiers: tuple[Identifier, ...] = Field(max_length=256)
    relations: tuple[Relation, ...] = Field(max_length=128)
    attributes: tuple[Attribute, ...] = Field(max_length=128)

    @model_validator(mode="after")
    def coherent(self) -> Self:
        try:
            ZoneInfo(self.zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Unknown business time zone") from exc
        if self.until and self.until <= self.since:
            raise ValueError("Rule end must follow its start")
        for group in (self.entities, self.relations, self.attributes):
            if len({e.code for e in group}) != len(group):
                raise ValueError("Duplicate type")
        types = {e.code for e in self.entities}
        if any(
            r.source not in types or r.target not in types for r in self.relations
        ) or any(a.source not in types for a in self.attributes):
            raise ValueError("Undeclared endpoint type")
        fields = set()
        namespaces: dict[str, str] = {}
        for i in self.identifiers:
            key = (i.channel, i.kind, i.field)
            if (
                key in fields
                or i.entity not in types
                or namespaces.setdefault(i.namespace, i.entity) != i.entity
            ):
                raise ValueError("Ambiguous identifier field or namespace")
            fields.add(key)
        return self


class Change(Record):
    assignment: UUID
    expected: Revision
    action: Action
    rule: Rule | None = None

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if (self.action == "save") != (self.rule is not None):
            raise ValueError("Publish only an existing draft")
        return self


class Decision(Change):
    operation: UUID
    reason: Reason
    digest: Digest


class Impact(Record):
    versions: int
    identified: int
    undated: int
    conflicting: int
    affected: int
    digest: Digest


class Receipt(Record):
    domain: Code
    operation: UUID
    revision: int
    action: Action
    reason: Reason
    proposal: UUID
    rule: Rule
    recorded: datetime
    impact: Impact


class Reference(Record):
    name: Token
    version: UUID
    revision: int
    kind: Literal["role", "term"]


class Desk(Mandate):
    sources: list[Source]
    references: list[Reference]
    revision: int
    draft: Receipt | None
    active: Receipt | None
    previous: Receipt | None
    contributed: bool
