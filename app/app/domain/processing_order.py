"""The KnowFeed reading order and read-only progress contract."""

import hashlib
import json
from datetime import date
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Kind = Literal["text", "pages", "table"]


Problem = Literal["damaged", "content", "format"]


class DeliveredMember(BaseModel):
    """A member of the frozen demand, independent of the source's next round."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    member: UUID
    line: str = Field(pattern=r"^s[1-9][0-9]{0,3}$")
    handoff: UUID
    material_id: UUID
    version_no: int = Field(gt=0, strict=True)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


class RoundDelivery(BaseModel):
    """KnowFeed issues this receipt only after the entire round is delivered."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    event: UUID
    subject: str = Field(min_length=1, max_length=255)
    subscription: UUID
    consent_revision: int = Field(gt=0, le=10000, strict=True)
    number: UUID
    delivery_revision: int = Field(gt=0, le=9007199254740991, strict=True)
    demand: UUID
    expected: int = Field(ge=1, le=1000, strict=True)
    members: tuple[DeliveredMember, ...] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def complete(self) -> Self:
        if (
            self.expected != len(self.members)
            or len({m.member for m in self.members}) != len(self.members)
            or {m.line for m in self.members}
            != {f"s{i + 1}" for i in range(len(self.members))}
            or not all(
                value.int
                for value in (self.event, self.number, self.demand, self.subscription)
            )
            or not all(
                m.member.int and m.handoff.int and m.material_id.int
                for m in self.members
            )
        ):
            raise ValueError("Incomplete or duplicate membership")
        return self

    def digest(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


class RoundAcceptance(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    event: UUID
    digest: str = Field(pattern="^[0-9a-f]{64}$")


class CopyCheck(BaseModel):
    """Only a check of the original handoff, never a request to delete or fetch."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    record: UUID
    revision: int = Field(gt=0, strict=True)
    operation: UUID
    requested: AwareDatetime
    material_id: UUID
    edition: UUID
    version_no: int = Field(gt=0, strict=True)
    arrival: UUID
    owner: str = Field(min_length=1, max_length=255)
    handoff: UUID
    origin_revision: str = Field(min_length=1, max_length=200)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class CopyReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    check: CopyCheck
    delivery: UUID
    generation: UUID
    observed: AwareDatetime
    state: Literal["cleared", "retained"]
    retirement: UUID | None
    keep_until: AwareDatetime | None

    @model_validator(mode="after")
    def confirms_this_delivery(self) -> Self:
        ended = self.state == "cleared"
        if self.observed < self.check.requested:
            raise ValueError("verification predates this request")
        if ended != (self.retirement is not None) or ended != (self.keep_until is None):
            raise ValueError("a retirement and an independent retention are exclusive")
        if self.keep_until is not None and self.keep_until <= self.observed:
            raise ValueError("retention already expired")
        return self


class SourceReturn(BaseModel):
    """Locate a KnowFeed handoff without authorizing another fetch."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    sequence: int = Field(gt=0, strict=True)
    operation: UUID
    source: UUID
    handoff: UUID
    material_id: UUID
    version_no: int = Field(gt=0, strict=True)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    kind: Kind
    rule: str = Field(min_length=1, max_length=40)
    field: str = Field(min_length=1, max_length=128)
    problem: Problem
    location: str = Field(min_length=1, max_length=240)
    reason: str = Field(min_length=1, max_length=240)


class ProcessingOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner: str = Field(min_length=1, max_length=255)
    material_id: str = Field(min_length=1, max_length=64)
    version_no: int = Field(ge=1)
    operation: UUID
    handoff: UUID | None = None
    kind: Kind
    rule: str = Field(min_length=1, max_length=40)


class ProcessingProgress(ProcessingOrder):
    status: Literal["queued", "unconfirmed", "withdrawn", "failed", "ready"]


class FactKeyModel(BaseModel):
    """「要哪些数」展开出的一条：这家公司这一期这几个科目、这个口径（SDD 0051）。"""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["facts"]
    subject: str = Field(min_length=1, max_length=64)
    period_end: date
    codes: list[str] = Field(min_length=1, max_length=30)
    consolidation: Literal["consolidated", "parent"] = "consolidated"
    duration: Literal["year", "half", "quarter", "ytd", "instant"] = "year"
    disclosure: Literal["first", "latest"] = "first"


class PublicOriginalRead(BaseModel):
    """The exact original accepted by KnowBase. It attests to no readings."""

    model_config = ConfigDict(extra="forbid", strict=True)
    material_id: str = Field(min_length=1, max_length=64, pattern=r"^\S+$")
    version_no: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    created: bool


class CollectedOriginalRead(PublicOriginalRead):
    subject: str = Field(min_length=1, max_length=255)
    item_ref: str = Field(min_length=1, max_length=160)


class ReferencesRead(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    recorded: int = Field(ge=1, le=500)


class HandoffItem(BaseModel):
    """A single beneficiary and demand line of an accepted original."""

    model_config = ConfigDict(extra="forbid")
    handoff: UUID
    subject: str = Field(min_length=1, max_length=255)
    item_ref: str = Field(min_length=1, max_length=255)
    material_id: str = Field(min_length=1, max_length=64)
    version_no: int = Field(ge=1, strict=True)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    kinds: tuple[Kind, ...] = Field(min_length=1, max_length=3)
    facts: FactKeyModel | None = None

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if len(set(self.kinds)) != len(self.kinds) or (
            self.facts and "table" not in self.kinds
        ):
            raise ValueError("Check each requested reading once")
        return self

    def encoded(self) -> str:
        return json.dumps(
            self.model_dump(mode="json"), ensure_ascii=True, separators=(",", ":")
        )

    def digest(self) -> str:
        return hashlib.sha256(self.encoded().encode()).hexdigest()


class ReadingResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal[
        "missing", "checking", "ready", "review", "failed", "withdrawn", "unsupported"
    ]
    operation: UUID | None = None
    rule: str | None = Field(default=None, min_length=1, max_length=80)
    rendition_no: int | None = Field(default=None, ge=1, strict=True)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    reason: Literal["evidence", "balance", "mapping", "fields", "source"] | None = None
    missing: tuple[str, ...] = ()

    @model_validator(mode="after")
    def evidence(self) -> Self:
        if self.state == "ready" and not (
            self.operation and self.rule and self.rendition_no and self.sha256
        ):
            raise ValueError("A ready reading requires an approved edition")
        if (self.state == "review") != bool(self.reason) or (
            self.reason == "fields"
        ) != bool(self.missing):
            raise ValueError("Inconsistent reading assessment")
        if self.state == "missing" and (
            not self.rule or self.operation or self.rendition_no or self.sha256
        ):
            raise ValueError("An existing result cannot authorize processing")
        return self


class HandoffResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request: str = Field(pattern=r"^[0-9a-f]{64}$")
    readings: dict[Kind, ReadingResult]

    def matches(self, item: HandoffItem) -> bool:
        if self.request != item.digest() or set(self.readings) != set(item.kinds):
            return False
        return all(
            not r.missing
            or (
                kind == "table"
                and item.facts
                and set(r.missing) <= set(item.facts.codes)
            )
            for kind, r in self.readings.items()
        )


PDF_TEXT_VERSION = "pdf-text-1"
PAGES_VERSION = "pages-pdfplumber-1"
FACTS_VERSION = "periodic-statements-5"
TEXT_VERSION = "text-1"


def processing_rules(media: str) -> dict[Kind, str]:
    base = media.partition(";")[0].strip().lower()
    if base == "application/pdf":
        return {
            "pages": PAGES_VERSION,
            "text": PDF_TEXT_VERSION,
            "table": FACTS_VERSION,
        }
    if base in (
        "text/plain",
        "text/markdown",
        "text/html",
        "application/xhtml+xml",
        "text/csv",
    ):
        return {"text": TEXT_VERSION}
    return {}
