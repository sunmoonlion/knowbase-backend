"""The original requirement and evidence that can still be shown to its owner."""

from datetime import date, datetime

from pydantic import BaseModel

from app.domain.edition_request import Selection
from app.domain.edition_selection import Finding
from app.domain.user_resolution import Status


class Reference(BaseModel):
    reference: str
    app: str
    name: str
    created_at: datetime
    status: Status
    reason: str | None


class Progress(BaseModel):
    state: str
    reason: str | None
    rule: str | None
    missing: tuple[str, ...]


class Edition(BaseModel):
    progress: Progress | None
    in_library: bool
    material_id: str
    name: str
    version_no: int
    sha256: str
    disclosed_on: date | None
    rendition_no: int | None
    rendition_sha256: str | None
    finding: Finding | None
    prior: Finding | None


class Verification(Reference):
    task_ref: str | None
    need_key: str
    selection: Selection | None
    reading: str
    subject: str | None
    start: date | None
    end: date | None
    topics: tuple[str, ...]
    industry: str | None
    classification_revision: int | None
    codes: tuple[str, ...]
    editions: list[Edition]


class References(BaseModel):
    material_id: str
    version_no: int
    page: int
    entries: list[Reference]
    more: bool
