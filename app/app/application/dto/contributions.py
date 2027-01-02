"""Only fields in Disclosure may be shown to a reader outside the review."""

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

Permission = Literal["unknown", "creator", "license"]
State = Literal["draft", "pending", "correction", "rejected", "approved", "withdrawn"]
Correction = Literal[
    "title", "body", "source", "permission", "signature", "attachment", "version"
]
Reason = Literal["permission", "evidence", "source", "body", "unavailable", "changed"]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Version = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class Wording(Strict):
    title: str = Field(min_length=1, max_length=180)
    body: str = Field(default="", max_length=32_000)
    source: str = Field(default="", max_length=800)
    signature: str | None = Field(default=None, min_length=1, max_length=100)


class Attachment(Strict):
    sha256: Digest
    size: int = Field(ge=0)
    media: str


class Disclosure(Wording):
    attachment: Attachment | None


class PermissionClaim(Strict):
    permission: Permission
    evidence: str = Field(max_length=2000)


class Save(Wording, PermissionClaim):
    action: Literal["save"]
    operation: UUID
    application: UUID
    revision: int = Field(ge=0, strict=True)
    material: UUID
    version: Version
    attachment: bool = Field(default=False, strict=True)


class Decision(Strict):
    action: Literal["submit", "withdraw", "cancel"]
    operation: UUID
    application: UUID
    revision: Version
    preview: Digest


class Opinion(Strict):
    action: Literal["return", "reject", "approve"]
    reason: str = Field(min_length=1, max_length=600)
    fields: tuple[Correction, ...] = ()
    materials: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def corrections(self) -> Self:
        if self.action == "return":
            if (
                not self.materials
                or not self.fields
                or len(set(self.fields)) != len(self.fields)
            ):
                raise ValueError("Specify fields and accepted evidence")
        elif self.fields or self.materials:
            raise ValueError("Corrections require a return decision")
        return self


class Review(Opinion):
    operation: UUID
    revision: Version
    submission: Version
    preview: Digest


class Record(Strict):
    application: UUID
    revision: int
    material: UUID
    version: int
    state: State
    at: datetime


class Receipt(Record):
    operation: UUID
    digest: Digest


class Item(Record):
    title: str


class Position(Strict):
    material: UUID | None = None
    after: UUID | None = None
    limit: int = Field(default=10, ge=1, le=40)


class Page(Strict):
    items: list[Item]
    after: UUID | None


class Advice(Opinion):
    version: int
    submission: int
    at: datetime


class Snapshot(PermissionClaim):
    disclosure: Disclosure
    digest: Digest
    sha256: Digest
    missing: list[Reason]
    preview: Digest
    advice: list[Advice]


class Remaining(Strict):
    sources: int
    body: bool
    signature: bool
    attachment: bool


class Previous(Strict):
    version: int
    sha256: Digest
    disclosure: Disclosure


class Detail(Record, Snapshot):
    previous: Previous | None
    remaining: Remaining | None
    event: UUID | None


class ReviewCopy(Snapshot):
    application: UUID
    submission: int
    version: int
    case: UUID
    revision: int
    received: datetime
    duplicates: int
    previous: Previous | None


class Reviewed(Opinion):
    case: UUID
    operation: UUID
    application: UUID
    submission: int
    digest: Digest
    at: datetime


class Filing(Strict):
    application: UUID
    title: str
    signature: str | None
    media: str | None


class ArchiveQuery(Strict):
    state: Literal["approved", "correction", "rejected", "withdrawn"]
    after: UUID | None = None
    limit: int = Field(default=10, ge=1, le=40)


class Closed(Filing):
    received: datetime
    at: datetime
    version: int
    operation: UUID | None
    event: UUID | None


class Archive(Strict):
    items: list[Closed]
    after: UUID | None
