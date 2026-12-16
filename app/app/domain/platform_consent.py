"""One platform process has a fixed scope and an independently recoverable decision."""

from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict


class PlatformAction(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    operation_id: UUID
    revision: UUID
    preview_id: UUID


class PlatformPin(BaseModel):
    material_id: UUID
    version_no: int


class AffectedGrant(BaseModel):
    grant_id: UUID
    revision: int
    executor_app: str
    ref: str
    reader_role: str
    expires_at: AwareDatetime


class PlatformPreview(BaseModel):
    app: str
    kind: str
    ref: str
    revision: UUID
    preview_id: UUID
    items: list[PlatformPin]
    stop: list[AffectedGrant]
    independent: list[AffectedGrant]
    released: int
    in_flight: int


class PlatformReceipt(BaseModel):
    operation_id: UUID
    preview: PlatformPreview
    effective_at: AwareDatetime
    synced_at: AwareDatetime | None
