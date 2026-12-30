"""A display decision changes candidates for one app, never a signed task."""

from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.domain.library_search import MaterialTarget
from app.domain.platform_consent import AffectedGrant


class DisplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    app: Literal["knowbench", "knowlab"]
    visible: bool = Field(strict=True)
    targets: tuple[MaterialTarget, ...] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.targets)) != len(self.targets):
            raise ValueError("select each version only once")
        return self


class DisplayPreview(BaseModel):
    request: DisplayRequest
    revision: UUID
    preview_id: UUID
    changes: list[MaterialTarget]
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


class DisplayChoices(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    upload: tuple[Literal["knowbench", "knowlab"], ...] = Field(max_length=2)
    collected: tuple[Literal["knowbench", "knowlab"], ...] = Field(max_length=2)

    @model_validator(mode="after")
    def unique(self) -> Self:
        if any(len(set(v)) != len(v) for v in (self.upload, self.collected)):
            raise ValueError("choose each application only once")
        return self


class PreferenceDecision(DisplayChoices):
    revision: int = Field(ge=0, strict=True)
    operation_id: UUID


class DisplayPreference(DisplayChoices):
    revision: int
    operation_id: UUID | None
    decided_at: AwareDatetime | None
