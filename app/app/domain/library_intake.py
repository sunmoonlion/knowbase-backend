"""Content equality is evidence, never an identity decision."""

from datetime import date, datetime, timedelta
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.domain.processing_order import Kind
from app.domain.user_data import KINDS, MAX_ITEM_BYTES, UserDataError, clean_name

PART = 2 * 1024 * 1024
RETENTION = timedelta(hours=24)
BATCH_LIMIT = 100


class UploadBase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    material_id: UUID
    version_no: int = Field(ge=1, le=2147483646, strict=True)


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=1024)
    base: UploadBase | None = None
    size: int = Field(gt=0, le=MAX_ITEM_BYTES, strict=True)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("path")
    @classmethod
    def relative(cls, value: str) -> str:
        parts = value.split("/")
        try:
            for part in parts:
                if clean_name(part) != part or part.endswith(".") or ":" in part:
                    raise ValueError("invalid path segment")
        except UserDataError as exc:
            raise ValueError("invalid path segment") from exc
        if (
            "." not in parts[-1]
            or "." + parts[-1].rsplit(".", 1)[-1].lower() not in KINDS
        ):
            raise ValueError("unsupported file type")
        return value

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]

    @property
    def count(self) -> int:
        return (self.size + PART - 1) // PART


class Candidate(BaseModel):
    material_id: UUID
    version_no: int
    name: str
    subject: str | None
    doc_type: str | None
    period_start: date | None
    period_end: date | None
    disclosed_on: date | None
    edition: str
    same_name: bool
    same_content: bool
    public: bool
    next_version: int | None


class IntakeReceipt(BaseModel):
    action: Literal["new", "append", "reference"]
    material_id: UUID
    version_no: int
    folder: UUID | None
    process: bool


class RecentBatch(BaseModel):
    batch: UUID
    pending: int


class Supplement(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    operation: UUID
    answer: str = Field(min_length=1, max_length=240)


class UploadRequest(BaseModel):
    operation: UUID
    source: UUID
    kind: Kind
    reason: str
    pending: bool
    reply: Supplement | None


class Transfer(Manifest):
    item: UUID
    batch: UUID
    state: Literal[
        "transferring", "unconfirmed", "invalid", "ready", "removed", "expired", "saved"
    ]
    part_size: int = PART
    received: int
    missing: list[int]
    expires_at: datetime
    receipt: IntakeReceipt | None
    returns: list[UploadRequest] = Field(default_factory=list)


class IntakeDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review: str = Field(pattern=r"^[0-9a-f]{64}$")
    page: int = Field(ge=0, le=100000, strict=True, default=0)
    action: Literal["new", "append", "reference"]
    material_id: UUID | None = None
    expected_version: int | None = Field(ge=1, strict=True, default=None)
    folder: UUID | None = None
    folder_path: list[str] = Field(default_factory=list)
    process: bool = Field(default=False, strict=True)
    license: Literal["self", "via_expert", "sale"] = "self"
    attest: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def check_action(self) -> Self:
        if (self.folder is not None) != bool(self.folder_path):
            raise ValueError("review the target directory")
        if self.action == "new":
            if self.material_id or self.expected_version:
                raise ValueError("separate upload has no target")
        elif (
            not self.material_id
            or not self.expected_version
            or self.license != "self"
            or self.attest
        ):
            raise ValueError("select an existing version without changing rights")
        if self.action == "reference" and self.process:
            raise ValueError("confirm processing separately")
        return self
