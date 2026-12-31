"""资料库的端口（SDD 0043 第二节）。对象存储沿用 `ports.user_data.UserObjects`。"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from datetime import date, datetime
from typing import Protocol

from app.application.original_delivery import Delivered, OriginalDelivery, Recipient
from app.application.upload_preparation import UploadPreparation
from app.domain.classification import Catalog
from app.domain.display import (
    DisplayDecision,
    DisplayPreference,
    DisplayPreview,
    DisplayReceipt,
    DisplayRequest,
    PreferenceDecision,
)
from app.domain.knowledge_identity import SourcePage
from app.domain.library_reader import ReadingPage, ReadWindow, SearchReceipt
from app.domain.library_search import ListedEntry, ShelfQuery, ShelfWindow
from app.domain.personal_table import TablePage, TableWindow
from app.domain.reading_orders import ProcessingChoice, ProcessingItem
from app.domain.user_library import (
    ContentVersion,
    Description,
    Expert,
    Holding,
    HoldingMatch,
    LogEntry,
    Material,
    PreparationMaterial,
    PurchaseLine,
    Rendition,
    ShelfEntry,
    Use,
)
from app.domain.user_readings import Page, TextReading


class UserLibraryRepository(Protocol):
    async def classification(self) -> Catalog: ...

    async def raise_frozen_license(
        self,
        subject: str,
        use: str,
        material_id: str,
        version_no: int,
        license_: str,
        at: datetime,
    ) -> Use | None: ...

    async def add_material(
        self,
        material: Material,
        version: ContentVersion,
        holding: Holding,
        *,
        uses: Sequence[Use] = (),
        logs: Sequence[LogEntry] = (),
    ) -> Material:
        """一个事务里记资料、第 1 版、所有者的使用权，连同上传时的同意依据与留痕。"""
        ...

    async def add_version(
        self, version: ContentVersion, *, uses: Sequence[Use] = ()
    ) -> Material:
        """版本号必须正好是当前的下一个，否则 409 `version_conflict`。"""
        ...

    async def receive_original(
        self,
        delivery: OriginalDelivery,
        targets: list[Recipient],
        preparation: UploadPreparation,
    ) -> list[Delivered]: ...

    async def renditions(self, version_id: str) -> list[Rendition]: ...

    async def public_holdings(
        self, *, subject: str, doc_type: str, start: date, end: date, edition: str
    ) -> list[HoldingMatch]: ...

    async def get_material(self, material_id: str) -> Material | None: ...

    async def sources(
        self,
        subject: str,
        material_id: str,
        version_no: int,
        holding_id: str | None,
        page: int,
    ) -> SourcePage | None: ...

    async def versions(self, material_id: str) -> list[ContentVersion]: ...

    async def version(
        self, material_id: str, version_no: int
    ) -> ContentVersion | None: ...

    async def purchase_locations(
        self, lines: Sequence[PurchaseLine], *, seller_view: bool
    ) -> dict[str, str]: ...

    async def holdings_of(self, subject: str, material_id: str) -> list[Holding]: ...

    async def listed(
        self,
        subject: str,
        material_id: str,
        version_no: int | None,
        holding_id: str | None,
    ) -> ListedEntry | None: ...

    async def personal_table(
        self, entry: ListedEntry, query: TableWindow
    ) -> TablePage: ...

    async def search(
        self, subject: str, query: ShelfQuery
    ) -> tuple[ShelfWindow, list[ListedEntry]]: ...

    async def preparation_materials(
        self, subject: str
    ) -> list[PreparationMaterial]: ...

    async def shelf(
        self, subject: str, *, references_only: bool = False
    ) -> list[ShelfEntry]: ...

    async def bytes_used(self, subject: str) -> int: ...

    async def set_description(
        self, material_id: str, description: Description, actor: str, at: datetime
    ) -> Material: ...

    async def set_license(
        self,
        material_id: str,
        license_: str,
        actor: str,
        at: datetime,
        attested: bool,
    ) -> Material: ...

    async def history(self, material_id: str) -> list[dict[str, object]]: ...

    async def search_receipt(
        self, subject: str, entry: ListedEntry, key: uuid.UUID
    ) -> SearchReceipt: ...

    async def read_page(
        self,
        subject: str,
        entry: ListedEntry,
        query: ReadWindow,
        content: bytes | TextReading | list[Page],
        at: datetime,
        receipt: SearchReceipt | None,
    ) -> ReadingPage: ...

    async def record_read(
        self,
        at: datetime,
        reader: str,
        actor: str | None,
        entry: ShelfEntry,
        operation: str,
        *,
        display_id: str | None = None,
        read_id: uuid.UUID | None = None,
        reading: dict[str, object] | None = None,
    ) -> None: ...

    async def remove(self, material_id: str, subject: str, at: datetime) -> None: ...

    async def frozen_uses(
        self, subject: str, key: str, *, create: Sequence[Use] | None = None
    ) -> list[Use] | None: ...

    async def add_platform_scope(self, uses: list[Use]) -> list[Use]: ...

    async def processing_items(
        self, subject: str, version: ContentVersion, operation: uuid.UUID | None
    ) -> list[ProcessingItem]: ...

    async def confirm_processing(
        self, version: ContentVersion, request: ProcessingChoice, basis: Use
    ) -> ProcessingItem: ...

    async def withdraw_processing(
        self, subject: str, version: ContentVersion, operation: uuid.UUID, at: datetime
    ) -> ProcessingItem: ...

    async def add_use(self, use: Use) -> Use:
        """同一份资料、同一种用途已有有效的就回已有的那条。"""
        ...

    async def withdraw_use(
        self, subject: str, material_id: str, use: str, at: datetime
    ) -> bool: ...

    async def withdraw_named(self, subject: str, use: str, at: datetime) -> int: ...

    async def named(self, subject: str, prefix: str) -> list[Use]: ...

    async def uses_of(self, subject: str, material_id: str) -> list[Use]: ...

    async def display_preview(
        self, subject: str, request: DisplayRequest, at: datetime
    ) -> DisplayPreview: ...
    async def decide_display(
        self,
        subject: str,
        action: DisplayDecision | uuid.UUID,
        now: Callable[[], datetime],
    ) -> DisplayReceipt: ...
    async def display_receipt(
        self, subject: str, operation_id: uuid.UUID
    ) -> DisplayReceipt: ...

    async def display_column(self, subject: str, use: str) -> list[ShelfEntry]: ...

    async def material_ids_with_use(self, subject: str, use: str) -> set[str]: ...

    async def usage_by_subject(
        self, limit: int, offset: int = 0
    ) -> list[dict[str, object]]: ...

    async def description_stats(self) -> list[dict[str, object]]: ...

    async def find_materials(
        self,
        *,
        owner: str | None = None,
        material_id: str | None = None,
        disabled: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Material]: ...

    async def display_preference(
        self, subject: str, operation_id: uuid.UUID | None
    ) -> DisplayPreference: ...

    async def change_preference(
        self, subject: str, action: PreferenceDecision, at: datetime
    ) -> DisplayPreference: ...

    async def upsert_expert(self, expert: Expert) -> Expert:
        """专家换了所有者就 409 `expert_owner_changed`。"""
        ...

    async def experts_of(self, subject: str) -> list[Expert]: ...

    async def revoke_purchase(
        self,
        seller: str,
        material_id: str,
        buyer: str,
        transaction_ref: str,
        at: datetime,
    ) -> None: ...

    async def add_holding(self, holding: Holding) -> Holding:
        """同一人、同一份、同一个交易编号已有有效的就回已有的那条。"""
        ...
