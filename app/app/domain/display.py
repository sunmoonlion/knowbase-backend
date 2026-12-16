"""A display decision changes candidates for one app, never a signed task."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.domain.platform_consent import AffectedGrant


class DisplayTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    material_id: UUID
    version_no: int = Field(ge=1, strict=True)


class DisplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    app: Literal["knowbench", "knowlab"]
    visible: bool = Field(strict=True)
    targets: tuple[DisplayTarget, ...] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.targets)) != len(self.targets):
            raise ValueError("select each version only once")
        return self


class DisplayPreview(BaseModel):
    request: DisplayRequest
    revision: UUID
    preview_id: UUID
    changes: list[DisplayTarget]
    unchanged_grants: list[AffectedGrant]


class DisplayDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: UUID
    request: DisplayRequest
    revision: UUID
    preview_id: UUID


class DisplayReceipt(BaseModel):
    operation_id: UUID
    preview: DisplayPreview
    effective_at: AwareDatetime
