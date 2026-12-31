"""Original publisher evidence shared by the supply and library services."""

import json
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Token = Annotated[
    str, Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f-\x9f]+$")
]
Kind = Literal["publication", "periodic", "bulletin", "response"]


class Origin(BaseModel):
    """Opaque identifiers are compared only inside the issuer's namespace."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    handoff: UUID
    kind: Kind
    issuer: Token | None = None
    publication: Token | None = None
    revision: Token | None = None
    evidence: Token | None = None
    corrects: Token | None = None
    # A claim that this is a correction without its predecessor cannot open v1.
    correction: bool = False
    dimensions: dict[Token, Token] = Field(default_factory=dict, max_length=16)

    @field_validator("issuer", "publication", "revision", "evidence", "corrects")
    @classmethod
    def exact(cls, value: str | None) -> str | None:
        if value is not None and value != value.strip():
            raise ValueError("review surrounding spaces in source evidence")
        return value

    @model_validator(mode="after")
    def typed(self) -> Self:
        if self.corrects and not self.correction:
            raise ValueError("a predecessor requires an explicit correction")
        for key, value in self.dimensions.items():
            self.exact(key)
            self.exact(value)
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
