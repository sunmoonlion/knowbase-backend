"""The owner reviews one item of a signed run before changing its permission."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class ReadWithdrawal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    operation_id: UUID
    revision: int = Field(ge=1, strict=True)
    preview_id: UUID


class RunTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    grant_id: UUID
    material_id: UUID
    version_no: int = Field(ge=1, le=2_147_483_647)


class RunUse(RunTarget):
    reference: str
    revision: int = Field(ge=1)
    process: Literal["delegation", "session", "incubation"]
    scope: Literal["content", "format"]
    expires_at: AwareDatetime
    state: Literal["active", "revoked", "expired"]
    revoked_at: AwareDatetime | None
    withdrawal_id: UUID | None
    preview_id: UUID
    in_flight: int = Field(ge=0)
    released: int = Field(ge=0)
    other_items: int = Field(ge=0)
    independent: int = Field(ge=0)
