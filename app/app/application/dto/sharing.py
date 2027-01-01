"""Only a confirmed scope leaves the sender's private library."""

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Number = Annotated[int, Field(ge=1, strict=True, le=2147483647)]
Reading = Literal["original", "text", "pages", "table"]
Use = Literal["read", "download"]
Action = Literal["share", "narrow", "withdraw"]
Notice = Literal["queued", "waiting", "received", "superseded", "outdated"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Own(Input):
    material: UUID
    version: Number
    holding: UUID


class Prior(Input):
    authorization: UUID
    revision: Number


class Terms(Input):
    readings: list[Reading] = Field(min_length=1, max_length=4)
    use: Use
    until: AwareDatetime
    onward: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if len(set(self.readings)) != len(self.readings) or (
            self.use == "download" and "original" not in self.readings
        ):
            raise ValueError(
                "Choose each reading once. Downloads require the original."
            )
        return self


class Give(Input):
    action: Literal["share"]
    source: Own | Prior
    recipient: str = Field(min_length=1, max_length=255)
    terms: Terms


class Narrow(Prior):
    action: Literal["narrow"]
    terms: Terms


class Withdraw(Prior):
    action: Literal["withdraw"]


Request = Annotated[Give | Narrow | Withdraw, Field(discriminator="action")]


class Command(Input):
    operation: UUID
    request: Request
    preview: str = Field(pattern="^[a-f0-9]{64}$")
    confirmed: bool = Field(strict=True)

    @model_validator(mode="after")
    def explicit(self) -> Self:
        if not self.confirmed:
            raise ValueError("Confirm the displayed rights and scope.")
        return self


class Open(Input):
    revision: Number
    kind: Reading
    offset: int = Field(ge=0, le=100000, strict=True, default=0)
    sheet: int = Field(ge=0, lt=50, strict=True, default=0)


class Pin(BaseModel):
    revision: int
    sha256: str


class Offer(BaseModel):
    source: Own
    title: str
    readings: list[Reading]
    original_readable: bool


class Impact(BaseModel):
    affected: int
    delivered: int
    independent: bool
    downloads: int


class Preview(BaseModel):
    title: str
    recipient: str | None
    version: int
    terms: Terms | None
    previous: Terms | None
    pins: dict[Reading, Pin]
    impact: Impact
    preview: str


class Receipt(Prior):
    action: Action
    operation: UUID
    at: datetime
    impact: Impact
    terms: Terms | None


class Detail(Prior):
    direction: Literal["issued", "received"]
    state: Literal["active", "ended", "expired", "unverified"]
    title: str | None
    recipient: str | None
    material: UUID | None
    version: int
    original_readable: bool
    terms: Terms | None
    notice: Notice | None
    available: list[Reading]
    pins: dict[Reading, Pin]
    latest: UUID | None
