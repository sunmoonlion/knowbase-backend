from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel


class UploadFields(BaseModel):
    subject: str
    doc_type: str | None
    period_start: date | None
    period_end: date | None
    edition: str


class UploadRequestRead(BaseModel):
    app: Literal["knowbench"]
    prefill: UploadFields
    return_url: str | None
    expires: datetime


class TargetRead(BaseModel):
    web_base_url: str


class LinksRead(BaseModel):
    # 这个应用自己的名字：带人去别的应用时，链接里的 from 写它
    app: str
    targets: dict[str, TargetRead]
