"""Original publisher evidence shared by the supply and library services."""

import json
from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    model_validator,
)


def exact(value: str) -> str:
    if value != value.strip():
        raise ValueError("review surrounding spaces in source evidence")
    return value


Token = Annotated[
    str,
    Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f-\x9f]+$"),
    AfterValidator(exact),
]


Change = Literal["release", "effective", "correction", "withdrawal", "expiry"]
Proof = Literal["history", "sequence", "manifest", "snapshot"]
Purpose = Literal["delegation", "test"]


def _offset(value: object) -> object:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or "T" not in value or value.endswith("-00:00"):
        raise ValueError("Specify a time with an offset")
    return value


Instant = Annotated[AwareDatetime, BeforeValidator(_offset)]


class Observation(BaseModel):
    """One original source's evidence for this publication and edition only."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    source: Token
    record: Token
    revision: int = Field(ge=1, strict=True)
    purposes: tuple[Purpose, ...] = Field(min_length=1, max_length=2)
    proof: Proof
    changes: tuple[Change, ...] = Field(min_length=1, max_length=5)
    checked: Instant
    since: Instant | None = None
    through: Instant | None = None
    disclosed: Instant | None = None
    discovered: Instant | None = None
    obtained: Instant | None = None
    effective: Instant | None = None
    withdrawn: Instant | None = None
    expires: Instant | None = None
    initial: StrictBool | None = None
    gap: Token | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (
            any(
                len(set(values)) != len(values)
                for values in (self.purposes, self.changes)
            )
            or (self.since and self.through and self.through < self.since)
            or any(
                t and t > self.checked
                for t in (self.through, self.since, self.disclosed, self.discovered)
            )
            or (self.obtained and self.discovered and self.obtained < self.discovered)
            or (self.discovered and self.disclosed and self.discovered < self.disclosed)
            or (
                self.proof == "snapshot"
                and self.since is not None
                and self.since != self.through
            )
        ):
            raise ValueError("Inconsistent source evidence")
        return self


class RelatedPublication(BaseModel):
    """Another numbered publication of this issuer, identified to the edition."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["erratum", "replaces"]
    publication: Token
    revision: Token
    edition: Token


class Origin(BaseModel):
    """Opaque identifiers are compared only inside the issuer's namespace."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    handoff: UUID
    kind: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")
    issuer: Token | None = None
    publication: Token | None = None
    revision: Token | None = None
    evidence: Token | None = None
    corrects: Token | None = None
    # A claim that this is a correction without its predecessor cannot open v1.
    correction: bool = False
    dimensions: dict[Token, Token] = Field(default_factory=dict, max_length=16)

    observation: Observation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    related: RelatedPublication | None = Field(
        default=None, exclude_if=lambda link: link is None
    )

    @model_validator(mode="after")
    def typed(self) -> Self:
        if self.correction and self.observation and self.observation.initial:
            raise ValueError("A correction cannot be the first publication")
        if self.corrects and not self.correction:
            raise ValueError("a predecessor requires an explicit correction")
        if not self.handoff.int:
            raise ValueError("missing handoff")
        return self

    def header(self) -> dict[str, str]:
        encoded = json.dumps(
            self.model_dump(mode="json"), ensure_ascii=True, separators=(",", ":")
        )
        if len(encoded) > 8192:
            raise ValueError("origin evidence is too large")
        return {"X-SunMoon-Origin": encoded}
