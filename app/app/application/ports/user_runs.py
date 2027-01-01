"""运行的端口（SDD 0043 块 1c）：输入组合、运行授权、读法、产出区、删除事件。"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from app.domain.authorizations import AuthorizationPage, AuthorizationQuery
from app.domain.evidence_search import Lookup, SearchResult
from app.domain.method_reads import (
    MethodReadConsent,
    MethodReadReceipt,
    MethodWithdrawal,
)
from app.domain.personal_filing import Filing
from app.domain.platform_consent import PlatformAction, PlatformPreview, PlatformReceipt
from app.domain.processing_order import (
    HandoffItem,
    HandoffResult,
    ProcessingOrder,
    ProcessingProgress,
    SourceReturn,
)
from app.domain.user_facts import FactQuery, FactRow, RawFact
from app.domain.user_library import (
    ContentVersion,
    Holding,
    License,
    Material,
    Rendition,
)
from app.domain.user_readings import Page, TextReading
from app.domain.user_runs import InputPin, InputSet, Output, RunGrant, Session


class UserRunRepository(Protocol):
    async def has_use(
        self, subject: str, material_id: str, use: str, version_no: int | None = None
    ) -> bool: ...

    async def filing_constraints(
        self,
        beneficiary: str,
        *,
        ref: str | None,
        session_window: tuple[datetime, datetime] | None,
    ) -> list[tuple[str, int]]: ...

    async def frozen_binding(
        self, material_id: str, use: str, version_no: int
    ) -> tuple[str, dict[str, object]] | None: ...

    async def pending_processing(self, limit: int) -> list[ProcessingOrder]: ...

    async def withdraw_delivery(
        self, order: ProcessingOrder, at: datetime
    ) -> ProcessingProgress: ...

    async def source_returns(self, after: int, limit: int) -> list[SourceReturn]: ...

    async def handoff_readings(self, item: HandoffItem) -> HandoffResult: ...

    async def processing_progress(self, operation: uuid.UUID) -> ProcessingProgress: ...

    async def renditions(self, version_id: str) -> list[Rendition]: ...

    async def rendition(
        self, version_id: str, kind: str, rendition_no: int
    ) -> Rendition | None: ...

    async def add_rendition(
        self,
        rendition: Rendition,
        *,
        grant_id: str,
        text: TextReading | None = None,
        pages: tuple[Page, ...] = (),
    ) -> Rendition: ...

    async def reading_text(self, rendition_id: str) -> TextReading | None: ...

    async def reading_pages(
        self, rendition_id: str, first: int | None = None, last: int | None = None
    ) -> list[Page]: ...

    async def page_count(self, rendition_id: str) -> int: ...

    async def search_evidence(
        self, request: Lookup, now: Callable[[], datetime]
    ) -> SearchResult: ...

    async def add_fact_batch(
        self,
        rendition: Rendition,
        material_id: str,
        version_no: int,
        raw: list[RawFact],
        *,
        grant_id: str,
    ) -> Rendition: ...

    async def current_reading(self, version_id: str, kind: str) -> Rendition | None: ...

    async def facts(
        self,
        query: FactQuery,
        *,
        pins: list[InputPin] | None = None,
        first_release: bool = False,
    ) -> list[FactRow]: ...

    async def input_set(self, input_set_id: str) -> InputSet | None: ...

    async def add_grant(
        self,
        grant: RunGrant,
        *,
        input_set: InputSet,
        appendable: bool,
        order: ProcessingOrder | None = None,
    ) -> RunGrant:
        """同一件事排队取下一个修订号；别人的同名事 409 `ref_taken`。"""
        ...

    async def get_grant(self, grant_id: str) -> RunGrant | None: ...

    async def begin_method_access(
        self, subject: str, receipt: MethodReadReceipt, operation_id: str, now: datetime
    ) -> None: ...

    async def finish_method_access(
        self,
        subject: str,
        receipt: MethodReadReceipt,
        operation_id: str,
        now: datetime,
        *,
        success: bool,
    ) -> bool: ...

    async def revoke_method_read(
        self,
        subject: str,
        grant_id: str,
        call_id: str,
        withdrawal: MethodWithdrawal,
        now: datetime,
    ) -> MethodReadReceipt: ...

    async def store_method_read(
        self, subject: str, grant_id: str, consent: MethodReadConsent
    ) -> None: ...

    async def method_read(
        self, subject: str, call_id: str, now: datetime
    ) -> MethodReadReceipt | None: ...

    async def grant_ids(
        self,
        *,
        executor_app: str | None = None,
        ref: str | None = None,
        beneficiary: str | None = None,
        material_id: str | None = None,
        active_at: datetime | None = None,
    ) -> list[str]: ...

    async def revoke(self, grant_ids: list[str], at: datetime, reason: str) -> int: ...
    async def record_released_ref(
        self,
        executor_app: str,
        ref: str,
        beneficiary: str | None,
        released_at: datetime,
    ) -> None: ...

    async def is_ref_released(self, executor_app: str, ref: str) -> bool: ...

    async def has_frozen_bindings(self, material_id: str) -> bool: ...

    async def active_grants_for_others(
        self, material_id: str, owner: str, now: datetime
    ) -> bool: ...

    async def record_read(
        self,
        *,
        owner: str,
        material_id: str,
        version_no: int,
        sha256: str,
        reader: str,
        operation: str,
        acting_app: str,
        at: datetime,
        grant_id: str,
        beneficiary: str,
        reader_role: str,
        access_id: uuid.UUID | None = None,
        facts: tuple[FactRow, ...] = (),
    ) -> None: ...

    async def reads_of(
        self,
        subject: str,
        material_id: str | None,
        *,
        as_owner: bool,
        version_no: int | None = None,
        before: str | None,
        limit: int,
    ) -> list[dict[str, object]]: ...

    async def add_session(self, session: Session) -> Session: ...

    async def get_session(self, session_id: str) -> Session | None: ...

    async def end_session(self, session_id: str, at: datetime) -> None: ...

    async def find_output(
        self, owner: str, caller: str, task_ref: str, run_ref: str, name: str
    ) -> tuple[Output, ContentVersion] | None: ...

    async def filing(
        self,
        subject: str,
        *,
        operation: uuid.UUID | None = None,
        origin: str | None = None,
    ) -> Filing | None: ...

    async def conversions(
        self, subject: str, source: str, version: int
    ) -> list[str | None]: ...

    async def retention_ceiling(
        self, subject: str, pins: list[tuple[str, int]]
    ) -> License: ...

    async def file_personal(
        self,
        receipt: Filing,
        material: Material,
        version: ContentVersion,
        holding: Holding,
        pins: list[tuple[str, int]],
    ) -> Filing: ...

    async def add_output(
        self,
        material: Material,
        version: ContentVersion,
        holding: Holding,
        output: Output,
    ) -> Material: ...

    async def output(self, material_id: str) -> Output | None: ...

    async def disable(self, material_id: str, at: datetime) -> bool: ...

    async def other_holders(self, material_id: str, owner: str) -> int: ...

    async def preview_platform(
        self, subject: str, use: str, at: datetime
    ) -> PlatformPreview: ...

    async def close_platform(
        self,
        subject: str,
        use: str,
        at: datetime,
        reason: str,
        action: PlatformAction | None,
    ) -> PlatformReceipt: ...

    async def platform_receipts(
        self, subject: str, operation_id: uuid.UUID | None = None
    ) -> list[PlatformReceipt]: ...

    async def begin_platform_access(
        self, grant: RunGrant, at: datetime
    ) -> uuid.UUID: ...

    async def fail_platform_access(
        self, access_id: uuid.UUID, at: datetime
    ) -> None: ...

    async def authorizations(
        self, subject: str, query: AuthorizationQuery, at: datetime
    ) -> AuthorizationPage: ...

    async def frozen_used_by_others(self, author: str, use: str) -> bool: ...

    async def owned_material_ids(self, subject: str) -> list[str]: ...

    async def end_holdings(self, subject: str, at: datetime, reason: str) -> int: ...

    async def withdraw_all_uses(self, subject: str, at: datetime) -> int: ...

    async def mark_purged(
        self,
        material_id: str,
        at: datetime,
        *,
        deletion_id: str,
        reason: str,
        actor: str,
        pending: list[str],
    ) -> None: ...

    async def add_deletion(
        self,
        *,
        deletion_id: str,
        subject: str,
        material_id: str | None,
        action: str,
        reason: str,
        actor: str,
        at: datetime,
        pending: list[str],
    ) -> None: ...

    async def deletions_of(self, subject: str) -> list[dict[str, object]]: ...
