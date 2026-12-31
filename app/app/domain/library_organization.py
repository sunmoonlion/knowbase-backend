"""Personal releases are separate from reading permission and directory edits."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.organization_delivery import (
    Amount,
    Candidates,
    Fixed,
    Fragment,
    Hash,
    Offer,
    OrganizationUsage,
    Pin,
    Proposal,
)


class Selection(Fragment):
    material: UUID
    version: int = Field(strict=True, gt=0)
    original: Hash


class Automatic(Fragment):
    source: Literal["upload"]
    material: UUID | None = None


class Preview(Fixed):
    terms: Selection | Automatic
    pin: Pin | None
    excerpt: str | None
    offer: Offer
    basis: Hash


class Approval(Fixed):
    operation: UUID
    basis: Hash
    ceiling: Amount

    @model_validator(mode="after")
    def positive(self) -> "Approval":
        if Decimal(self.ceiling) <= 0:
            raise ValueError("Check the spending limit")
        return self


Revision = Annotated[int, Field(strict=True, ge=0, le=2147483647)]


class Manual(Approval):
    action: Literal["manual"]
    selection: Selection


class Enable(Approval):
    action: Literal["enable"]
    scope: Automatic
    revision: Revision


class Disable(Fixed):
    action: Literal["disable"]
    operation: UUID
    revision: Revision


class Withdraw(Fixed):
    action: Literal["withdraw"]
    operation: UUID
    work: UUID


class Decide(Fixed):
    action: Literal["adopt", "edit", "discard"]
    operation: UUID
    work: UUID
    position: int = Field(strict=True, ge=0, lt=24)
    revision: Revision
    replacement: Proposal | None = None

    @model_validator(mode="after")
    def edit(self) -> "Decide":
        if (self.action == "edit") != (self.replacement is not None):
            raise ValueError("An edit needs a replacement")
        return self


Action = Annotated[
    Manual | Enable | Disable | Withdraw | Decide, Field(discriminator="action")
]


class Receipt(Fixed):
    operation: UUID
    action: Literal[
        "enable", "disable", "manual", "withdraw", "adopt", "edit", "discard"
    ]
    work: UUID | None
    position: int | None
    revision: int
    at: datetime


class Setting(Fixed):
    scope: Automatic
    since: datetime
    ceiling: str
    held: str
    price: Offer


class Decision(Fixed):
    position: int
    adopted: Proposal | None


class Work(Fixed):
    id: UUID
    material: UUID
    name: str | None
    held: str
    read_id: UUID | None
    version: int
    created: datetime
    setting: int | None
    state: Literal[
        "waiting",
        "queued",
        "sent",
        "pending",
        "unconfirmed",
        "paused",
        "failed",
        "ready",
        "stopped",
    ]
    reason: str | None
    withdrawn: bool
    task: UUID | None
    pin: Pin | None
    price: Offer | None
    result: OrganizationUsage | None
    candidates: Candidates | None
    revision: int | None
    current: bool
    evidence: dict[int, str]
    decisions: list[Decision]


class Overview(Fixed):
    automatic: Setting | None
    revision: int
    orders: list[Work]
    more: bool
