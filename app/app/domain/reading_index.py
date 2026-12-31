"""The only source for web and evidence indexes is an approved text."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.domain.user_data import UserDataError


def unavailable_index() -> UserDataError:
    return UserDataError(
        503, "index_unavailable", "search unavailable for this reading"
    )


IndexStatus = Literal["pending", "unavailable", "failed", "unconfirmed", "ready"]
Purpose = Literal["web", "evidence"]


class IndexSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    material: UUID
    version: UUID
    version_no: int = Field(gt=0)
    original: str = Field(pattern="^[0-9a-f]{64}$")
    reading: UUID
    edition: int = Field(gt=0)
    digest: str = Field(pattern="^[0-9a-f]{64}$")
    operation: UUID
    rule: str = Field(min_length=1, max_length=40)
    grant_id: UUID
    basis: UUID | None
    arrival: UUID | None

    def key(self, purpose: Purpose) -> str:
        return f"reading:{self.reading}:{purpose}"


EXECUTION_KEY = "ingestion_execution_v1"
EXECUTION_MARKER = {"version": 1}


class VerifiedUpload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset_id: str
    dataset_name: str
    document_id: str
    filename: str
    sha256: str
    provider_scope: str


class IngestionExecution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    generation: int = Field(default=0, ge=0, strict=True)
    step: int = Field(default=0, ge=0, strict=True)
    verification: UUID | None = None
    phase: Literal["prepare", "poll"] = "prepare"
    upload: VerifiedUpload | None = None
    deadline: AwareDatetime | None = None
    interval: float = Field(default=1, ge=0.1, le=60, allow_inf_nan=False)
    ready_at: AwareDatetime | None = None
    last_run: str | None = None
    read_error: str | None = None

    @model_validator(mode="after")
    def valid_cursor(self) -> IngestionExecution:
        if self.phase == "poll" and (self.upload is None or self.deadline is None):
            raise ValueError("poll cursor is missing its upload or deadline")
        if self.deadline is not None and self.upload is None:
            raise ValueError("parse deadline requires a verified upload")
        if self.step > 0 and (
            self.ready_at is None
            or (self.deadline is None and self.verification is None)
        ):
            raise ValueError("scheduled cursor requires its original timer")
        return self


def status_entry(
    status: str,
    *,
    last_error: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "status": status,
        "at": datetime.now(UTC).isoformat(),
    }
    if last_error:
        entry["last_error"] = last_error
    if metadata:
        entry["metadata"] = metadata
    return entry
