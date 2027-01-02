"""Candidate decisions are evidence-specific. Only an approval defines an identity."""

from datetime import date, datetime
from typing import Annotated, Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import Field, computed_field, model_validator

from app.domain.object_rules import Code, Reason, Record, Revision
from app.domain.original_evidence import Instant, Token
from app.domain.semantic_catalog import fingerprint
from app.domain.verification import Digest

Verdict = Literal["approve", "reject", "return"]
Action = Literal["submit", "approve", "reject", "return", "withdraw", "link"]
Status = Literal[
    "pending", "submitted", "approved", "returned", "rejected", "withdrawn", "linked"
]
Precision = Literal["year", "month", "day", "instant"]


class Term(Record):
    since: Instant
    until: Instant | None = None
    ending: Literal["known", "ongoing", "unknown"]
    precision: Precision

    @model_validator(mode="after")
    def valid(self) -> Self:
        if (
            (self.ending == "known") != (self.until is not None)
            or self.until
            and self.until <= self.since
        ):
            raise ValueError(
                "Use a positive half-open interval or state the end condition"
            )
        return self

    def aligned(self, zone: ZoneInfo) -> bool:
        for t in (self.since, self.until):
            if t is None or self.precision == "instant":
                continue
            local = t.astimezone(zone)
            if local.time() != datetime.min.time() or local.fold:
                return False
            if self.precision != "day" and local.day != 1:
                return False
            if self.precision == "year" and local.month != 1:
                return False
        return True

    def covers(self, window: tuple[datetime, datetime]) -> bool:
        return (
            self.ending != "unknown"
            and self.since <= window[0]
            and (not self.until or self.until >= window[1])
        )

    def overlaps(self, other: "Term") -> bool:
        return (not self.until or other.since < self.until) and (
            not other.until or self.since < other.until
        )


class Proposal(Term):
    label: Token
    # Choose an exact, currently supported revision. No free-form target ID.
    basis: UUID | None = None


class Decision(Record):
    operation: UUID
    assignment: UUID
    reason: Reason
    digest: Digest


class Scan(Decision):
    action: Literal["scan"]
    rule: UUID


class Choice(Decision):
    candidate: UUID
    expected: Revision


class Submit(Choice):
    impact: Digest | None = Field(default=None, exclude_if=lambda v: v is None)
    action: Literal["submit"]
    claim: Proposal


class Review(Choice):
    action: Verdict
    proposal: UUID


class Withdraw(Choice):
    action: Literal["withdraw"]


Command = Annotated[Scan | Submit | Review | Withdraw, Field(discriminator="action")]


class Sample(Record):
    edition: UUID
    channel: Token
    publication: Token | None
    version: int
    material: UUID
    disclosed: date | None


class Preview(Record):
    digest: Digest
    editions: list[Sample]
    more: bool


class Coverage(Record):
    registered: int = 0
    examined: int = 0
    queued: int = 0
    stopped: int = 0


class Receipt(Record):
    operation: UUID
    domain: Code
    rule: UUID
    action: Literal["scan", "submit", "approve", "reject", "return", "withdraw"]
    recorded: datetime
    candidate: UUID | None = None
    revision: int | None = None
    identity: UUID | None = None
    coverage: Coverage | None = None


class Evidence(Record):
    arrival: UUID
    edition: UUID
    material: UUID
    version: int
    channel: Token
    kind: Token
    evidence: Token
    field: str
    start: datetime | None
    end: datetime | None
    original: Token
    publication: Token | None


class Candidate(Record):
    candidate: UUID
    revision: int
    status: Status
    entity: Code
    namespace: Code
    reliable: bool
    identifier: Token
    edition: UUID
    version: int


class Authority(Term):
    operation: UUID
    identity: UUID
    label: Token
    namespace: Code
    identifier: Token
    reliable: bool
    edition: UUID


State = Literal["active", "conflict", "checking", "inactive", "updating"]


class Affected(Term):
    zone: Token
    assertion: UUID
    revision: Revision
    subject: UUID
    target: UUID | None
    caption: Token
    predicate: Code
    basis: int
    pending: int
    state: State


class Impact(Record):
    kind: Literal["correct", "attach"]
    current: Authority
    names: list[Authority]
    links: list[Affected]
    references: list[UUID]

    @computed_field
    @property
    def digest(self) -> str:
        return fingerprint(self.model_dump(mode="json", exclude={"digest"}))


class Event(Record):
    impact: Digest | None = Field(default=None, exclude_if=lambda v: v is None)
    operation: UUID
    action: Action
    revision: int
    recorded: datetime
    reason: Reason
    proposal: UUID | None
    claim: Proposal | None
    identity: UUID | None


class Comparison(Candidate):
    impact: Impact | None = Field(default=None, exclude_if=lambda v: v is None)
    rule: UUID
    active: bool
    zone: Token
    source: Evidence
    references: list[Authority]
    history: list[Event]
    digest: Digest
    own: bool
    conflict: bool
    matched: UUID | None


class Board(Record):
    rule: UUID | None
    revision: int | None
    preview: Preview | None
    coverage: Coverage
    items: list[Candidate]
    more: bool
