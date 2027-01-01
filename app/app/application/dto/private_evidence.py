"""Read-only evidence exposes only approved fields on one immutable edition."""

from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

Kind = Literal["original", "text", "pages", "table", "source"]
Purpose = Literal["correction", "appeal", "security"]
Verdict = Literal["approve", "return"]
ReviewReason = Literal["necessary", "narrowed", "insufficient", "wrong_scope"]
State = Literal["pending", "approved", "returned", "ended", "expired", "invalid"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Command(Strict):
    revision: int = Field(ge=1, strict=True)
    operation: UUID


class Apply(Command):
    purpose: Purpose
    version: int = Field(ge=1, strict=True)
    fields: dict[Kind, UUID] = Field(min_length=1)
    minutes: int = Field(ge=1, le=60, strict=True)
    export: bool = Field(default=False, strict=True)


class Decide(Command):
    outcome: Verdict
    reason: ReviewReason
    fields: list[Kind] = Field(default_factory=list)
    minutes: int = Field(default=0, ge=0, le=60, strict=True)
    export: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def permitted(self) -> Self:
        if self.outcome == "return":
            if (
                self.fields
                or self.minutes
                or self.export
                or self.reason not in ("insufficient", "wrong_scope")
            ):
                raise ValueError("A returned request grants no access")
        elif (
            not self.fields
            or not self.minutes
            or len(set(self.fields)) != len(self.fields)
            or self.reason not in ("necessary", "narrowed")
        ):
            raise ValueError("Choose the approved fields and duration")
        return self


class Stop(Command):
    reason: Literal["completed", "withdrawn", "risk"]


class Inspect(Command):
    approval: UUID
    field: Kind
    action: Literal["view", "export"]
    part: int = Field(default=0, ge=0, le=1_000_000, strict=True)

    @model_validator(mode="after")
    def first_only(self) -> Self:
        if self.action == "export" and self.part:
            raise ValueError("Export the approved field as one file")
        return self


class Access(Strict):
    operation: UUID
    at: datetime
    action: Literal["view", "export"]
    field: Kind
    part: int
    size: int
    more: bool


class Decision(Decide):
    at: datetime
    expires: datetime | None


class Ended(Strict):
    operation: UUID | None
    reason: Literal["completed", "withdrawn", "risk", "revoked"]
    at: datetime


class Record(Strict):
    case: UUID
    origin: UUID
    material: UUID
    application: Apply
    submitted: datetime
    decision: Decision | None
    ended: Ended | None
    state: State
    checked: datetime
    latest: Access | None
    count: int


class Ineligible(Strict):
    eligible: Literal[False] = False


class Workspace(Strict):
    eligible: Literal[True] = True
    material: UUID
    version: int
    fields: dict[Kind, UUID]
    export: bool
    request: Record | None


class Part(Strict):
    receipt: Access
    content: str | None
    filename: str | None
    checked: datetime
    expires: datetime


class Receipt(Strict):
    request: Record
    access: Access | None = None
