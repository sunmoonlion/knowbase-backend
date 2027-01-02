"""A personal file tag points to an object, never to a public graph assertion."""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from app.domain.object_identities import Term
from app.domain.object_rules import Code, Reason, Record, Revision
from app.domain.organization_delivery import Fixed, Line
from app.domain.original_evidence import Token
from app.domain.verification import Digest

Role = Literal["about", "mentions", "source"]
Action = Literal["link", "create", "exclude", "defer", "unlink"]
State = Literal["pending", "automatic", "linked", "excluded", "removed", "changed"]


class Target(Record):
    identity: UUID
    authority: UUID
    domain: Code | None


class Object(Target):
    zone: str
    label: Token
    entity: Token
    namespace: Code | None
    identifier: Token | None
    term: Term | None


class Options(Record):
    items: list[Object]
    next_cursor: str | None


class Pin(Record):
    material: UUID
    version: int = Field(strict=True, ge=1, le=2147483647)


class Sheet(Pin):
    edition: UUID
    holding: UUID
    title: str
    disclosed: date | None
    updated: datetime
    digest: Digest


class Citation(Fixed):
    work: UUID
    position: int = Field(ge=0, le=23)
    read: UUID
    reading: UUID
    edition: int
    line: Line
    text: str


class Clue(Record):
    citation: Citation | None = Field(default=None, exclude_if=lambda v: v is None)
    field: str
    value: str
    period_start: date | None
    period_end: date | None
    rule: UUID | None
    suggestion: Object | None
    term: Term | None


class Receipt(Record):
    operation: UUID
    candidate: UUID
    action: Action
    revision: Revision
    recorded: datetime


class Entry(Record):
    reason: Reason | None = Field(default=None, exclude_if=lambda v: v is None)
    sheet: Sheet
    candidate: UUID
    clue: Clue
    digest: Digest
    revision: Revision
    state: State
    target: Object | None
    role: Role | None
    term: Term | None
    last: Receipt | None


class Page(Record):
    sheet: Sheet | None
    items: list[Entry]
    next_cursor: str | None


class Decision(Pin):
    reason: Reason | None = Field(default=None, exclude_if=lambda v: v is None)
    operation: UUID
    digest: Digest
    expected: Revision


class Attach(Decision):
    candidate: UUID | None
    term: Term
    role: Role


class Link(Attach):
    action: Literal["link"]
    target: Target


class Create(Attach):
    action: Literal["create"]
    label: Token
    entity: Token


class Mark(Decision):
    candidate: UUID
    action: Literal["exclude", "defer", "unlink"]


Command = Annotated[Link | Create | Mark, Field(discriminator="action")]
