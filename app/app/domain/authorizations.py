"""Personal sources and delegated scopes. A row is never an execution credential."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.domain.method_reads import MethodRead

# A historical eligibility check proves no access. Format-only deliveries are
# receipts, but must not be counted as opening the contents.
CONTENT_READS = ("owner-download", "content", "purchase-copy", "rendition", "process")
ACCESS_READS = (*CONTENT_READS, "format")

AuthorizationKind = Literal[
    "display",
    "expert",
    "frozen",
    "market",
    "processing",
    "platform",
    "subscription",
    "run",
    "method",
    "holding",
    "held_tool",
    "held_expert",
    "sharing",
]
AuthorizationState = Literal["active", "scheduled", "expired", "ended", "unverified"]


class AuthorizationQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    view: Literal["issued", "received"] = "issued"
    search: str = Field(default="", max_length=200)
    kind: AuthorizationKind | None = None
    state: AuthorizationState | None = None
    days: int | None = Field(default=None, ge=1, le=3650)
    material_id: UUID | None = None
    version_no: int | None = Field(default=None, ge=1)
    authorization_id: UUID | None = None
    after: str | None = Field(default=None, min_length=1, max_length=200)
    limit: int = Field(default=24, ge=1, le=100)


class PinnedRendition(BaseModel):
    kind: str
    revision: int = Field(ge=1)


class Authorization(BaseModel):
    key: str
    authorization_id: UUID
    kind: AuthorizationKind
    state: AuthorizationState
    name: str | None
    material_id: UUID | None
    version_no: int | None
    app: str | None
    purpose: str | None
    reference: str | None
    basis: str | None
    revision: int | None
    scope: str | None
    reader_role: str | None
    created_at: AwareDatetime
    starts_at: AwareDatetime | None
    renditions: list[PinnedRendition]
    expires_at: AwareDatetime | None
    ended_at: AwareDatetime | None
    operator_reads: int | None
    method: MethodRead | None


class AuthorizationPage(BaseModel):
    checked_at: AwareDatetime
    items: list[Authorization]
    next_after: str | None
