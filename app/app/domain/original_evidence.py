"""Original publisher evidence shared by the supply and library services."""

import json
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


def exact(value: str) -> str:
    if value != value.strip():
        raise ValueError("review surrounding spaces in source evidence")
    return value


Token = Annotated[
    str,
    Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f-\x9f]+$"),
    AfterValidator(exact),
]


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

    related: RelatedPublication | None = Field(
        default=None, exclude_if=lambda link: link is None
    )

    @model_validator(mode="after")
    def typed(self) -> Self:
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
