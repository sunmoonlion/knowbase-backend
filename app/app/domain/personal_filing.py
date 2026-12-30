"""Separate a file's identity from the decision to retain it."""

from __future__ import annotations

import hashlib
import json
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    model_validator,
)

from app.domain.user_data import conflict


class Delivery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    beneficiary: str = Field(min_length=1, max_length=255)
    task: UUID
    run: UUID
    delivery: UUID
    revision: PositiveInt
    file: UUID
    version: PositiveInt
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    name: str = Field(min_length=1, max_length=200)
    task_started_at: AwareDatetime
    task_finished_at: AwareDatetime
    grant_ref: str | None = Field(None, min_length=1, max_length=255)
    expert_id: str | None = Field(None, min_length=1, max_length=64)
    expert_version: str | None = Field(None, min_length=1, max_length=32)
    incomplete: bool
    can_retain: bool

    @model_validator(mode="after")
    def check_source(self) -> Delivery:
        if self.task_finished_at < self.task_started_at or bool(self.expert_id) != bool(
            self.expert_version
        ):
            raise ValueError("Inconsistent delivery source")
        return self

    @property
    def origin(self) -> str:
        return (
            f"workspace:{self.task}:{self.run}:{self.delivery}:"
            f"{self.revision}:{self.file}:{self.version}"
        )


def digest(data: dict[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class Filing(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    operation: UUID
    origin: str
    request_digest: str
    material_id: str
    version_no: PositiveInt
    sha256: str
    created_at: AwareDatetime

    def verify(self, origin: str, request_digest: str) -> Filing:
        if self.origin != origin or self.request_digest != request_digest:
            raise conflict(
                "filing_conflict", "The filing request or original delivery changed"
            )
        return self
