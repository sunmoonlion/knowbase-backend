"""Only explicitly confirmed text and an existing public reference enter a case."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StrictBool, field_validator

from app.domain.object_assertions import Citation, Published
from app.domain.object_rules import Code, Record
from app.domain.original_evidence import Instant
from app.domain.verification import Digest

Action = Literal["report", "accept", "request", "supplement", "resolve"]
Notice = Literal["queued", "waiting", "outdated", "received", "superseded"]
Revision = Annotated[int, Field(ge=1, le=2147483646, strict=True)]
Message = Annotated[str, Field(min_length=1, max_length=1000)]


class MessageIn(Record):
    operation: UUID
    message: Message
    expected: Revision
    digest: Digest
    disclose: StrictBool

    @field_validator("disclose")
    @classmethod
    def confirmed(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Confirm what will be shared")
        return value


class Report(MessageIn):
    support: UUID
    at: Instant | None = None


class Answer(MessageIn):
    action: Literal["accept", "request", "resolve"]
    assignment: UUID


class Receipt(Record):
    feedback: UUID
    domain: Code
    operation: UUID
    revision: int
    action: Action
    recorded: datetime


class ListItem(Record):
    feedback: UUID
    assertion: UUID
    domain: Code
    reported: int
    revision: int
    action: Action
    updated: datetime


class Page(Record):
    items: list[ListItem]
    next_cursor: str | None


class Step(Record):
    revision: int
    action: Action
    message: Message
    recorded: datetime
    observed: int | None
    notice: Notice | None


class Thread(ListItem):
    support: UUID
    at: datetime | None
    history: list[Step]
    current: Published | None
    citation: Citation | None
    changed: bool
    digest: Digest
