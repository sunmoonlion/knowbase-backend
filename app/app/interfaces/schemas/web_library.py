"""knowbase web端自家用的模型（SDD 0044）：不是跨应用契约，只给本仓的网页用。

总栏的一行、详情里用的几块，尽量直接用 `user-data/v2` 的模型（同一套服务、同一个样子），
这里只放 web端多要的：展示到哪里、空间用量、识别结果、影响清单、给平台的授权。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.library_search import ReadingKind, ShelfWindow
from app.domain.reading_index import IndexStatus, Purpose
from app.interfaces.schemas.user_library import HistoryEntryRead, ShelfEntryRead
from app.interfaces.schemas.user_runs import ConvertIn, ReadingEdition


class WebReadingEdition(ReadingEdition):
    indexes: dict[Purpose, IndexStatus]


class WebHistoryEntry(HistoryEntryRead):
    operation: UUID | None


class WebEntryRead(ShelfEntryRead):
    description_revision: int | None
    holding_id: UUID
    visible_version_count: int = Field(ge=1)
    ready_readings: tuple[ReadingKind, ...]
    # 这份资料展示到哪里：有效的用途（app:knowbench、app:knowlab、market、expert:…）
    shown: list[str]


class WebShelfPage(ShelfWindow):
    items: list[WebEntryRead]


class UsageRead(BaseModel):
    bytes_used: int
    quota_bytes: int
    max_item_bytes: int
    # 收哪几种文件（扩展名，后端 `kind_of` 的那份）
    accepted: list[str]


class RecognizedDescription(BaseModel):
    subject: str | None
    doc_type: str | None
    doc_class: str | None
    period_start: date | None
    period_end: date | None
    disclosed_on: date | None
    data_format: str | None
    edition: str
    topics: list[str]
    industry: str | None
    classification_revision: int | None
    language: str | None
    attributes: dict[str, object]


class RecognitionRead(BaseModel):
    """识别出来的描述（待确认）、认出了哪几栏、按哪一版规则、有没有读到首页。"""

    description: RecognizedDescription
    fields: list[str]
    rules_version: int
    read_first_page: bool


class ImpactRead(BaseModel):
    """删、改低许可之前列出来给本人看的。"""

    # 除本人外还有几条使用权（买家、引用）：照旧可读
    other_holders: int
    # 交给着 knowmart：会跟着失效
    market: bool
    # 绑给了哪几位专家（下一版）、冻结在哪几个专家版本里（照旧可读）
    bound_experts: list[str]
    frozen_experts: list[str]
    # 钉住它、还在跑的授权几条
    active_grants: int


ReceiptVersion = Annotated[str, Field(pattern=r"^(all|[1-9][0-9]{0,8})$")]


class ReceiptPageParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    before: UUID | None = None
    limit: int = Field(40, ge=1, le=100)


class ReceiptQuery(ReceiptPageParams):
    version_no: ReceiptVersion


class PersonalReceiptQuery(ReceiptPageParams):
    version_no: ReceiptVersion | None = None
    material_id: UUID | None = None


class ReadReceipt(BaseModel):
    reading: dict[str, object] | None = None
    receipt_id: str
    at: datetime
    material_id: str
    version_no: int | None
    operation: str
    app: str | None
    sha256: str
    reader_role: str | None
    mine: bool
    grant_id: str | None
    revision: int | None
    reference: str | None
    purpose: str | None
    method_call_id: str | None
    function_call_id: str | None
    process: str | None


class ReadPage(BaseModel):
    items: list[ReadReceipt]
    next_before: str | None


class ConversionStatus(BaseModel):
    source: str
    version: int
    maximum: str
    saved: bool
    available: list[str]


class ConfirmedConversion(ConvertIn):
    operation: UUID
