"""An assertion has an identifier and separate supporting or opposing citations."""

import re
from datetime import date, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.domain import object_identities as i
from app.domain import object_rules as g
from app.domain.object_identities import Sample
from app.domain.original_evidence import Instant, Token
from app.domain.verification import Digest


class Reading(g.Record):
    field: Literal["text", "pages", "table"]
    pin: UUID
    number: int


class Source(Sample):
    arrival: UUID
    evidence: Token
    issuer: Token | None
    original: Token
    readings: list[Reading]


class Sources(g.Record):
    items: list[Source]
    more: bool


class Scalar(g.Record):
    kind: Literal["text", "number", "date", "boolean"]
    value: Token

    @model_validator(mode="after")
    def typed(self) -> Self:
        if self.kind == "boolean" and self.value not in ("true", "false"):
            raise ValueError("Expected true or false")
        if (
            self.kind == "date"
            and date.fromisoformat(self.value).isoformat() != self.value
        ):
            raise ValueError("Expected a calendar date")
        if self.kind == "number":
            if not re.fullmatch(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?", self.value):
                raise ValueError("Expected a decimal number")
            value = (
                self.value.rstrip("0").rstrip(".") if "." in self.value else self.value
            )
            if value != self.value or value == "-0":
                raise ValueError(
                    "Use a canonical decimal without trailing fractional zeros"
                )
        return self


class Statement(i.Term):
    rule: UUID
    subject: UUID
    predicate: g.Code
    target: UUID | None = None
    value: Scalar | None = None
    fact: UUID | None = None

    @model_validator(mode="after")
    def complete(self) -> Self:
        if sum(v is not None for v in (self.target, self.value, self.fact)) != 1:
            raise ValueError("Choose one target, typed value or existing fact")
        return self


Stance = Literal["supports", "disputes"]
State = Literal["active", "conflict", "checking", "inactive", "updating"]
Disposition = Literal["submit", "return", "approve", "reject", "withdraw"]
Line = Annotated[int, Field(strict=True, ge=1, le=1000000)]


class Position(g.Record):
    arrival: UUID
    edition: UUID
    field: Literal["original", "text", "pages", "table"]
    pin: UUID
    part: int
    line: Line
    digest: Digest


class Reference(g.Record):
    read: UUID
    line: Line


class Plan(Reference):
    statement: Statement
    stance: Stance
    assignment: UUID
    # A returned proposal can be corrected on the same statement.
    replaces: UUID | None = None


class Submit(Plan, i.Decision):
    action: Literal["submit"]
    expected: g.Revision


class Choice(i.Decision):
    assertion: UUID
    expected: g.Revision
    support: UUID


class Review(Choice):
    action: i.Verdict
    proposal: UUID
    read: UUID


class Withdraw(Choice):
    action: Literal["withdraw"]


Command = Annotated[Submit | Review | Withdraw, Field(discriminator="action")]


class Receipt(g.Record):
    domain: g.Code
    operation: UUID
    action: Disposition
    assertion: UUID
    revision: int
    support: UUID
    recorded: datetime
    adopted: int


class Name(i.Authority):
    zone: Token
    recorded: datetime
    field: str
    arrival: UUID
    version: int
    material: UUID


class Endpoint(g.Record):
    label: Token
    namespace: g.Code
    identifier: Token


class Hit(Endpoint):
    identity: UUID
    entity: g.Code
    updated: datetime
    revision: Digest
    relations: int


class Records(g.Record):
    items: list[Hit]
    next_cursor: str | None


class Event(g.Record):
    operation: UUID
    revision: int
    recorded: datetime
    action: Disposition
    reason: g.Reason


class Citation(Position):
    id: UUID
    version: int
    material: UUID
    evidence: Token
    channel: Token
    recorded: datetime


class Support(Citation):
    stance: Stance
    action: Disposition
    operation: UUID
    revision: int
    own: bool
    history: list[Event]


class Published(Statement):
    zone: Token
    assertion: UUID
    revision: int
    caption: Token
    subject_name: Endpoint
    target_name: Endpoint | None
    updated: datetime
    basis: int


class Summary(Published):
    state: State
    pending: int
    adopted: int


class Queue(g.Record):
    items: list[Summary]
    next_cursor: str | None


class Fact(g.Record):
    fact: UUID
    line: int
    rule: str
    code: str
    period: date
    duration: str
    unit: str
    currency: str
    amount: str
    consolidation: str


class Detail(Summary):
    evidence: list[Support]
    conflicts: list[UUID]
    standard: Fact | None
    active: bool
    digest: Digest


class Preview(g.Record):
    assertion: UUID | None
    revision: int
    caption: Token
    subject: Endpoint
    target: Endpoint | None
    exclusive: bool
    position: Position
    conflicts: list[UUID]
    digest: Digest


class Account(Hit):
    names: list[Name]
    pending: int


class Entity(g.Record):
    code: g.Code
    name: Token


class Area(g.Record):
    domain: g.Code
    entities: list[Entity]


class Label(i.Term):
    zone: Token
    label: Token
    namespace: g.Code
    identifier: Token
    reliable: bool
    edition: UUID
    recorded: datetime
    field: str
    version: int
    material: UUID


class Profile(Hit):
    names: list[Label]


class Connections(g.Record):
    items: list[Published]
    next_cursor: str | None


class Explanation(Published):
    evidence: list[Citation]
    standard: Fact | None
    digest: Digest


class Locate(g.Record):
    operation: UUID
    support: UUID
    digest: Digest
    at: Instant | None = None


class Excerpt(g.Record):
    operation: UUID
    domain: g.Code
    assertion: UUID
    support: UUID
    edition: UUID
    version: int
    recorded: datetime
    content: str | None = None
