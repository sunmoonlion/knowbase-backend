"""运行的记录：输入组合、运行授权、读法、产出区、删除事件（SDD 0043 块 1c）。

读法的内容在库里：正文 `user_data_text`、按页文字 `user_data_page`、表格的事实行
`user_data_fact_raw` 与 `user_data_fact`（0043 第五节）。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import cast

from sqlalchemy import (
    and_,
    case,
    delete,
    exists,
    func,
    or_,
    select,
    text,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.domain.authorizations import AuthorizationPage, AuthorizationQuery
from app.domain.chart_of_accounts import CHART, CHART_VERSION, standard_unit
from app.domain.method_reads import (
    MethodRead,
    MethodReadConsent,
    MethodReadReceipt,
    MethodWithdrawal,
)
from app.domain.personal_filing import Filing
from app.domain.platform_consent import PlatformAction, PlatformPreview, PlatformReceipt
from app.domain.processing_order import ProcessingOrder, ProcessingProgress
from app.domain.statement_mapping import Mapped
from app.domain.user_data import UserDataError, check_size, conflict, not_found
from app.domain.user_facts import FactQuery, FactRow, RawFact
from app.domain.user_library import (
    PUBLIC_OWNER,
    ContentVersion,
    Description,
    Holding,
    License,
    Material,
    Rendition,
    check_license,
    license_rank,
)
from app.domain.user_readings import Page, TextReading
from app.domain.user_runs import (
    GrantItem,
    InputPin,
    InputSet,
    Output,
    RunGrant,
    Session,
    denied,
)
from app.infrastructure.models.classification import IndustryImport
from app.infrastructure.models.user_data import (
    ApprovedReading,
    UserDataDeletion,
    UserDataFact,
    UserDataFactRaw,
    UserDataHolding,
    UserDataInputSet,
    UserDataItem,
    UserDataMethodAccess,
    UserDataMethodRead,
    UserDataOutput,
    UserDataPage,
    UserDataPlatformAccess,
    UserDataPlatformDecision,
    UserDataRead,
    UserDataReleasedRef,
    UserDataRendition,
    UserDataRunGrant,
    UserDataRunGrantItem,
    UserDataSession,
    UserDataText,
    UserDataUse,
    UserDataVersion,
)
from app.infrastructure.repositories import (
    authorizations,
    platform_consent,
    reading_orders,
)
from app.infrastructure.repositories.user_library import (
    _rendition,
    _renditions,
    _store_description,
    _version,
    covering_holding,
    insert_material,
    space_used,
)


def _grant(row: UserDataRunGrant, items: list[UserDataRunGrantItem]) -> RunGrant:
    return RunGrant(
        id=str(row.id),
        process=row.process,  # type: ignore[arg-type]
        executor_app=row.executor_app,
        beneficiary=row.beneficiary,
        issued_by=row.issued_by,
        ref=row.ref,
        revision=row.revision,
        reader_role=row.reader_role,  # type: ignore[arg-type]
        scope=row.scope,  # type: ignore[arg-type]
        input_set_id=row.input_set_id,
        items=tuple(
            GrantItem(
                material_id=str(i.item_id),
                version_no=i.version_no,
                basis=i.basis,  # type: ignore[arg-type]
                basis_ref=i.basis_ref,
                content_owner=i.content_owner,
            )
            for i in sorted(items, key=lambda i: (str(i.item_id), i.version_no))
        ),
        issued_at=row.issued_at,
        expires_at=row.expires_at,
        platform_use=row.platform_use,
        revoked_at=row.revoked_at,
        revoke_reason=row.revoke_reason,
        method_only=row.method_only,
    )


def _output(row: UserDataOutput) -> Output:
    return Output(
        material_id=str(row.item_id),
        owner=row.owner_subject,
        caller=row.caller,
        task_ref=row.task_ref,
        run_ref=row.run_ref,
        name=row.name,
        evidence=row.evidence,
        created_at=row.created_at,
    )


class SqlUserRunRepository:
    def __init__(
        self, sessions: Callable[[], async_sessionmaker[AsyncSession]]
    ) -> None:
        self._sessions = sessions

    # —— 依据与读法 ——

    @staticmethod
    def _active_use(subject: str, item: uuid.UUID, use: str, version_no: int | None):
        query = select(UserDataUse.id).where(
            UserDataUse.subject == subject,
            UserDataUse.item_id == item,
            UserDataUse.use == use,
            UserDataUse.withdrawn_at.is_(None),
        )
        if version_no is not None:
            query = query.where(UserDataUse.version_no == version_no)
        return query.limit(1)

    async def has_use(
        self, subject: str, material_id: str, use: str, version_no: int | None = None
    ) -> bool:
        """这个人对这份资料有没有这条有效的同意依据；给了版本号的只认该版。"""
        async with self._sessions()() as session:
            query = self._active_use(subject, uuid.UUID(material_id), use, version_no)
            return await session.scalar(query) is not None

    async def items_read(
        self,
        beneficiary: str,
        *,
        ref: str | None,
        session_window: tuple[datetime, datetime] | None,
    ) -> list[tuple[str, int]]:
        """受益人真读过的（资料, 版本）：`ref` 下签过的授权（不论执行方、不论交还与否）
        里读过的；加上 `session_window` 之间 knowbench 会话授权签下或读过的（会话授权
        首读时签，签了就算读过）。版本按授权里钉的那一版。"""
        conditions = []
        if ref is not None:
            conditions.append(
                and_(
                    UserDataRunGrant.ref == ref,
                    exists().where(
                        UserDataRead.grant_id == UserDataRunGrant.id,
                        UserDataRead.item_id == UserDataRunGrantItem.item_id,
                        UserDataRead.version_no == UserDataRunGrantItem.version_no,
                    ),
                )
            )
        if session_window is not None:
            start, end = session_window
            conditions.append(
                and_(
                    UserDataRunGrant.process == "session",
                    UserDataRunGrant.executor_app == "knowbench",
                    or_(
                        UserDataRunGrant.issued_at.between(start, end),
                        exists().where(
                            UserDataRead.grant_id == UserDataRunGrant.id,
                            UserDataRead.item_id == UserDataRunGrantItem.item_id,
                            UserDataRead.version_no == UserDataRunGrantItem.version_no,
                            UserDataRead.at.between(start, end),
                        ),
                    ),
                )
            )
        if not conditions:
            return []
        async with self._sessions()() as session:
            rows = await session.execute(
                select(UserDataRunGrantItem.item_id, UserDataRunGrantItem.version_no)
                .join(
                    UserDataRunGrant,
                    UserDataRunGrant.id == UserDataRunGrantItem.grant_id,
                )
                .where(UserDataRunGrant.beneficiary == beneficiary, or_(*conditions))
                .distinct()
            )
            return [(str(i), int(v)) for i, v in rows.all()]

    async def frozen_binding(
        self, material_id: str, use: str, version_no: int
    ) -> tuple[str, dict[str, object]] | None:
        """这一版有没有冻结给这位专家这一版（`expert:<专家>@<版本>`）：回（冻结它的作者，
        冻结时记下的范围）。冻结记在作者名下，作者可能是资料的所有者，也可能是买来的人；
        专家编号只属于一位作者，有两位就是数据不对，当没有处理。"""
        async with self._sessions()() as session:
            rows = (
                await session.execute(
                    select(UserDataUse.subject, UserDataUse.scope).where(
                        UserDataUse.item_id == uuid.UUID(material_id),
                        UserDataUse.use == use,
                        UserDataUse.version_no == version_no,
                        UserDataUse.withdrawn_at.is_(None),
                    )
                )
            ).all()
            if len({subject for subject, _ in rows}) != 1:
                return None
            subject, scope = rows[0]
            return str(subject), dict(scope or {})

    async def pending_processing(self, limit: int) -> list[ProcessingOrder]:
        async with self._sessions()() as session:
            return await reading_orders.pending(session, limit)

    async def withdraw_delivery(
        self, order: ProcessingOrder, at: datetime
    ) -> ProcessingProgress:
        async with self._sessions()() as session, session.begin():
            return await reading_orders.withdraw_delivery(session, order, at)

    async def processing_progress(self, operation: uuid.UUID) -> ProcessingProgress:
        async with self._sessions()() as session:
            return await reading_orders.progress(session, operation)

    async def renditions(self, version_id: str) -> list[Rendition]:
        async with self._sessions()() as session:
            return await _renditions(session, version_id)

    async def rendition(
        self, version_id: str, kind: str, rendition_no: int
    ) -> Rendition | None:
        async with self._sessions()() as session:
            match = (
                await session.execute(
                    select(UserDataRendition, ApprovedReading.current)
                    .join(ApprovedReading)
                    .where(
                        UserDataRendition.version_id == uuid.UUID(version_id),
                        UserDataRendition.kind == kind,
                        UserDataRendition.rendition_no == rendition_no,
                        UserDataRendition.status == "ready",
                    )
                )
            ).one_or_none()
            return _rendition(*match._tuple()) if match else None

    @staticmethod
    async def _record_result(
        session: AsyncSession, grant_id: str, rendition: Rendition
    ) -> tuple[UserDataRendition, bool, bool]:
        key = uuid.UUID(grant_id)
        vid = uuid.UUID(rendition.version_id)
        saved = await reading_orders.require_live(
            session, key, vid, rendition.created_at, rendition
        )
        if saved is not None:
            selected = await session.scalar(
                select(ApprovedReading.current).where(
                    ApprovedReading.rendition_id == saved.id
                )
            )
            return saved, False, bool(selected)
        version = await session.get(UserDataVersion, vid, with_for_update=True)
        if version is None:
            raise not_found("version")
        latest = await session.scalar(
            select(func.max(UserDataRendition.rendition_no)).where(
                UserDataRendition.version_id == vid,
                UserDataRendition.kind == rendition.kind,
            )
        )
        row = UserDataRendition(
            id=uuid.UUID(rendition.id),
            version_id=vid,
            kind=rendition.kind,
            rendition_no=(latest or 0) + 1,
            processor=rendition.processor,
            processor_version=rendition.processor_version,
            status=rendition.status,
            sha256=rendition.sha256,
            detail=dict(rendition.detail),
            created_at=rendition.created_at,
            ready_at=rendition.ready_at,
        )
        session.add(row)
        await session.flush()
        operation = (
            await session.execute(
                text(
                    "UPDATE reading_attempt SET rendition_id=:r "
                    "WHERE grant_id=:g RETURNING operation"
                ),
                dict(g=key, r=row.id),
            )
        ).scalar_one()
        if row.status == "ready":
            session.add(
                ApprovedReading(
                    rendition_id=row.id,
                    version_id=vid,
                    kind=row.kind,
                    operation=operation,
                    current=True,
                    approved_at=row.ready_at,
                )
            )
        return row, True, row.status == "ready"

    async def add_rendition(
        self,
        rendition: Rendition,
        *,
        grant_id: str,
        text: TextReading | None = None,
        pages: tuple[Page, ...] = (),
    ) -> Rendition:
        """一个事务里记读法版本与它的内容（正文一行、按页文字每页一行）；读法号取这一版
        这一种的下一个（锁住内容版本那一行排队）。"""
        async with self._sessions()() as session:
            row, created, selected = await self._record_result(
                session, grant_id, rendition
            )
            if not created:
                return _rendition(row, selected)
            if text is not None:
                session.add(
                    UserDataText(
                        rendition_id=row.id,
                        title=text.title,
                        published_on=text.published_on,
                        body=text.body,
                    )
                )
            session.add_all(
                UserDataPage(rendition_id=row.id, page=p.number, text=p.text)
                for p in pages
            )
            await session.flush()
            entity = _rendition(row, selected)
            await session.commit()
            return entity

    async def reading_text(self, rendition_id: str) -> TextReading | None:
        async with self._sessions()() as session:
            row = await session.get(UserDataText, uuid.UUID(rendition_id))
            if row is None:
                return None
            return TextReading(
                body=row.body, title=row.title, published_on=row.published_on
            )

    async def reading_pages(
        self, rendition_id: str, first: int | None = None, last: int | None = None
    ) -> list[Page]:
        """按页文字，按页码排；给了起止的只取那几页。"""
        query = select(UserDataPage.page, UserDataPage.text).where(
            UserDataPage.rendition_id == uuid.UUID(rendition_id)
        )
        if first is not None:
            query = query.where(UserDataPage.page >= first)
        if last is not None:
            query = query.where(UserDataPage.page <= last)
        async with self._sessions()() as session:
            rows = await session.execute(query.order_by(UserDataPage.page))
            return [Page(n, t) for n, t in rows.all()]

    async def page_count(self, rendition_id: str) -> int:
        async with self._sessions()() as session:
            return int(
                await session.scalar(
                    select(func.count()).where(
                        UserDataPage.rendition_id == uuid.UUID(rendition_id)
                    )
                )
                or 0
            )

    async def search_pages(
        self, rendition_ids: list[str], terms: list[str], limit: int
    ) -> list[tuple[str, Page]]:
        """含任一关键词的页（区分大小写，同 `str.count`）；每个读法独立限额。"""
        if not rendition_ids or not terms:
            return []
        per_doc_limit = (
            max(50, limit // len(rendition_ids)) if len(rendition_ids) <= 20 else 50
        )
        results: list[tuple[str, Page]] = []
        async with self._sessions()() as session:
            for rid in rendition_ids:
                uid = uuid.UUID(rid)
                rows = await session.execute(
                    select(
                        UserDataPage.rendition_id, UserDataPage.page, UserDataPage.text
                    )
                    .where(
                        UserDataPage.rendition_id == uid,
                        or_(*(func.strpos(UserDataPage.text, t) > 0 for t in terms)),
                    )
                    .order_by(UserDataPage.page)
                    .limit(per_doc_limit)
                )
                for r, n, t in rows.all():
                    results.append((str(r), Page(n, t)))
                    if len(results) >= limit:
                        return results
        return results

    # —— 事实（抽好的表） ——

    async def add_fact_batch(
        self,
        rendition: Rendition,
        material_id: str,
        version_no: int,
        subject_code: str | None,
        raw: list[RawFact],
        mapped: Mapped,
        *,
        grant_id: str,
    ) -> Rendition:
        """一个事务里记表格读法版本与它的这批事实行（读法号取下一个）。"""
        async with self._sessions()() as session:
            row, created, selected = await self._record_result(
                session, grant_id, rendition
            )
            if not created:
                return _rendition(row, selected)
            item = uuid.UUID(material_id)
            session.add_all(
                UserDataFactRaw(
                    id=uuid.uuid4(),
                    rendition_id=row.id,
                    item_id=item,
                    version_no=version_no,
                    ordinal=n,
                    label=r.label,
                    value=r.value,
                    unit=r.unit,
                    unit_source=r.unit_source,
                    label_parts=[list(part) for part in r.label_parts] or None,
                    mapping_issue=mapped.issues.get(n),
                    currency=r.currency,
                    period_end=r.period_end,
                    duration=r.duration,
                    consolidation=r.consolidation,
                    statement_label=r.statement_label,
                    page=r.page,
                    row_no=r.row_no,
                    sheet=r.sheet,
                    cell=r.cell,
                )
                for n, r in enumerate(raw)
            )
            session.add_all(
                UserDataFact(
                    id=uuid.uuid4(),
                    rendition_id=row.id,
                    item_id=item,
                    version_no=version_no,
                    subject_code=subject_code,
                    chart_version=CHART_VERSION,
                    code=f.code,
                    value=f.value,
                    currency=f.currency,
                    period_end=f.period_end,
                    duration=f.duration,
                    consolidation=f.consolidation,
                    derived_from=list(f.derived_from),
                    rule=f.rule,
                    page=f.page,
                )
                for f in mapped.facts
            )
            await session.flush()
            entity = _rendition(row, selected)
            await session.commit()
            return entity

    async def current_reading(self, version_id: str, kind: str) -> Rendition | None:
        async with self._sessions()() as session:
            row = await session.scalar(
                select(UserDataRendition)
                .join(ApprovedReading)
                .where(
                    ApprovedReading.version_id == uuid.UUID(version_id),
                    ApprovedReading.kind == kind,
                    ApprovedReading.current,
                    UserDataRendition.status == "ready",
                )
            )
            return _rendition(row, True) if row else None

    async def facts(
        self,
        query: FactQuery,
        *,
        pins: list[InputPin] | None = None,
        first_release: bool = False,
    ) -> list[FactRow]:
        """在同一快照核对表格、版本与更正。精确引用不改变授权限定的范围。"""
        table = UserDataFact if query.layer == "standard" else UserDataFactRaw
        other = aliased(ApprovedReading)
        selected = exists(
            select(other.rendition_id).where(
                other.version_id == ApprovedReading.version_id,
                other.kind == ApprovedReading.kind,
                other.current,
            )
        )
        state = case(
            (ApprovedReading.current, "current"),
            (selected, "corrected"),
            else_="unconfirmed",
        )
        stmt = (
            select(
                table,
                UserDataItem,
                UserDataRendition,
                UserDataVersion.disclosed_on,
                state,
            )
            .join(UserDataRendition, UserDataRendition.id == table.rendition_id)
            .join(ApprovedReading, ApprovedReading.rendition_id == UserDataRendition.id)
            .join(UserDataVersion, UserDataVersion.id == UserDataRendition.version_id)
            .join(UserDataItem, UserDataItem.id == table.item_id)
            .where(
                UserDataRendition.status == "ready",
                UserDataRendition.kind == "table",
                UserDataVersion.item_id == table.item_id,
                UserDataVersion.version_no == table.version_no,
            )
        )
        stmt = stmt.where(
            UserDataItem.disabled_at.is_(None),
            UserDataItem.purged_at.is_(None),
            UserDataItem.deleted_at.is_(None),
        )
        if pins is not None:
            # Check the original digest as well as the table number and digest.
            # Even with no defaults, historical references still resolve by id.
            exact = []
            versions = []
            for pin in pins:
                key = uuid.UUID(pin.material_id), pin.version_no, pin.sha256
                if pin.rendition_kind == "table":
                    exact.append((*key, pin.rendition_no, pin.rendition_sha256))
                else:
                    versions.append(key)
            identity = (
                UserDataVersion.item_id,
                UserDataVersion.version_no,
                UserDataVersion.sha256,
            )
            stmt = stmt.where(
                or_(
                    tuple_(
                        *identity,
                        UserDataRendition.rendition_no,
                        UserDataRendition.sha256,
                    ).in_(exact),
                    and_(
                        tuple_(*identity).in_(versions),
                        true() if query.ids else ApprovedReading.current,
                    ),
                )
            )
        else:
            stmt = stmt.where(
                UserDataItem.owner_subject == PUBLIC_OWNER,
                UserDataItem.content_origin == "disclosure",
            )
            if not query.ids:
                stmt = stmt.where(
                    UserDataVersion.version_no
                    == (1 if first_release else UserDataItem.current_version),
                    ApprovedReading.current,
                )

        if query.subjects:
            stmt = stmt.where(UserDataItem.subject_code.in_(query.subjects))
        if query.ids:
            stmt = stmt.where(table.id.in_([uuid.UUID(i) for i in query.ids]))
        if query.layer == "standard":
            if query.codes:
                stmt = stmt.where(UserDataFact.code.in_(query.codes))
            if query.labels:
                label_codes = [
                    code for code, item in CHART.items() if item.name in query.labels
                ]
                stmt = stmt.where(UserDataFact.code.in_(label_codes))
        elif query.labels:
            stmt = stmt.where(UserDataFactRaw.label.in_(query.labels))
        if query.period_from is not None:
            stmt = stmt.where(table.period_end >= query.period_from)
        if query.period_to is not None:
            stmt = stmt.where(table.period_end <= query.period_to)
        if query.duration is not None:
            stmt = stmt.where(table.duration == query.duration)
        if query.consolidation is not None:
            stmt = stmt.where(table.consolidation == query.consolidation)
        if query.value_min is not None:
            stmt = stmt.where(table.value >= query.value_min)
        if query.value_max is not None:
            stmt = stmt.where(table.value <= query.value_max)
        if query.order == "value_desc":
            stmt = stmt.order_by(table.value.desc().nulls_last())
        elif query.order == "value_asc":
            stmt = stmt.order_by(table.value.asc().nulls_last())
        else:
            stmt = stmt.order_by(
                UserDataItem.subject_code, table.period_end.desc(), table.id
            )
        async with self._sessions()() as session:
            rows = await session.execute(stmt.limit(query.limit))
            out: list[FactRow] = []
            for fact, item, rendition, disclosed, status in rows.all():
                standard = query.layer == "standard"
                out.append(
                    FactRow(
                        subject=item.subject_code,
                        code=fact.code if standard else None,
                        label=CHART[fact.code].name if standard else fact.label,
                        value=fact.value,
                        unit=standard_unit(fact.code) if standard else fact.unit,
                        currency=fact.currency,
                        period_end=fact.period_end,
                        duration=fact.duration,
                        consolidation=fact.consolidation,
                        material_id=str(item.id),
                        material_name=item.name,
                        disclosed_on=disclosed,
                        version_no=fact.version_no,
                        rendition_no=rendition.rendition_no,
                        page=fact.page,
                        layer=query.layer,
                        reading_status=status,
                        ref=f"{'fact' if standard else 'raw'}:{fact.id}",
                    )
                )
            return out

    # —— 输入组合 ——

    async def input_set(self, input_set_id: str) -> InputSet | None:
        async with self._sessions()() as session:
            row = await session.get(UserDataInputSet, input_set_id)
            if row is None:
                return None
            return InputSet(
                id=row.id,
                pins=tuple(InputPin.from_dict(p) for p in row.pins),
                created_at=row.created_at,
            )

    # —— 运行授权 ——

    async def add_grant(
        self,
        grant: RunGrant,
        *,
        input_set: InputSet,
        appendable: bool,
        order: ProcessingOrder | None = None,
    ) -> RunGrant:
        """同一件事（执行应用 + ref）排队取下一个修订号；不许追加的已有就 409。"""
        async with self._sessions()() as session:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"user_data_run_grant:{grant.executor_app}:{grant.ref}"},
            )
            same = UserDataRunGrant.executor_app == grant.executor_app
            same = same & (UserDataRunGrant.ref == grant.ref)
            latest = await session.scalar(
                select(func.max(UserDataRunGrant.revision)).where(same)
            )
            others = await session.scalar(
                select(UserDataRunGrant.id)
                .where(same, UserDataRunGrant.beneficiary != grant.beneficiary)
                .limit(1)
            )
            if others is not None:
                raise conflict("ref_taken", "this ref belongs to another user's run")
            if latest and not appendable:
                raise conflict(
                    "append_not_allowed", "this run does not take more data midway"
                )
            await platform_consent.lock_scope(session, grant.beneficiary)
            await platform_consent.require_source(session, grant)
            # Serialize a personal grant with takedown of the purchase it relies on.
            personal = sorted(
                {
                    (uuid.UUID(i.material_id), i.version_no)
                    for i in grant.items
                    if i.basis in ("display", "platform")
                }
            )
            for key, version in personal:
                await session.get(UserDataItem, key, with_for_update=True)
                if not await session.scalar(
                    covering_holding(grant.beneficiary, key, version).limit(1)
                ):
                    raise not_found("version")
            # A hide and a new grant must serialize on the same display record.
            for entry in grant.items:
                if entry.basis == "display" and not await session.scalar(
                    self._active_use(
                        grant.beneficiary,
                        uuid.UUID(entry.material_id),
                        entry.basis_ref,
                        entry.version_no,
                    ).with_for_update(read=True)
                ):
                    raise conflict(
                        "not_shown", "the selected version is no longer displayed"
                    )
            # Never leave a new input set behind after a rejected claim.
            await session.execute(
                insert(UserDataInputSet)
                .values(
                    id=input_set.id,
                    pins=[p.as_dict() for p in input_set.pins],
                    created_at=input_set.created_at,
                )
                .on_conflict_do_nothing(index_elements=["id"])
            )
            row = UserDataRunGrant(
                id=uuid.UUID(grant.id),
                process=grant.process,
                executor_app=grant.executor_app,
                beneficiary=grant.beneficiary,
                issued_by=grant.issued_by,
                ref=grant.ref,
                revision=(latest or 0) + 1,
                reader_role=grant.reader_role,
                scope=grant.scope,
                input_set_id=grant.input_set_id,
                platform_use=grant.platform_use,
                method_only=grant.method_only,
                issued_at=grant.issued_at,
                expires_at=grant.expires_at,
            )
            session.add(row)
            await session.flush()
            if grant.process == "processing":
                if order is None:
                    raise conflict("processing_changed", "missing reading order")
                await reading_orders.claim(session, grant, order)
            items = [
                UserDataRunGrantItem(
                    grant_id=row.id,
                    item_id=uuid.UUID(i.material_id),
                    version_no=i.version_no,
                    basis=i.basis,
                    basis_ref=i.basis_ref,
                    content_owner=i.content_owner,
                )
                for i in grant.items
            ]
            session.add_all(items)
            await session.flush()
            entity = _grant(row, items)
            await session.commit()
            return entity

    async def get_grant(self, grant_id: str) -> RunGrant | None:
        try:
            key = uuid.UUID(grant_id)
        except (ValueError, TypeError):
            return None
        async with self._sessions()() as session:
            row = await session.get(UserDataRunGrant, key)
            if row is None:
                return None
            items = await session.execute(
                select(UserDataRunGrantItem).where(UserDataRunGrantItem.grant_id == key)
            )
            result = _grant(row, list(items.scalars()))
            if result.platform_use and not result.revoked_at:
                try:
                    await platform_consent.require_source(session, result)
                except UserDataError as exc:
                    raise denied(
                        "grant_inactive", "platform consent is no longer valid"
                    ) from exc
            return result

    @staticmethod
    async def _lock_read(session, subject, grant_id, call_id):
        parent = await session.get(UserDataRunGrant, grant_id, with_for_update=True)
        if (
            parent is None
            or parent.beneficiary != subject
            or parent.issued_by != subject
            or not parent.method_only
            or parent.executor_app != "knowbench"
        ):
            raise not_found("grant")
        row = await session.get(
            UserDataMethodRead, (subject, call_id), with_for_update=True
        )
        if row is None or row.grant_id != grant_id:
            raise not_found("grant")
        return parent, row

    async def begin_method_access(
        self, subject: str, receipt: MethodReadReceipt, operation_id: str, now: datetime
    ) -> None:
        async with self._sessions()() as session, session.begin():
            parent, row = await self._lock_read(
                session, subject, receipt.grant_id, receipt.method_call_id
            )
            if not self._active_path(parent, row, now):
                raise conflict("grant_inactive", "the original grant is unavailable")
            recorded = await session.scalar(
                insert(UserDataMethodAccess)
                .values(
                    operation_id=uuid.UUID(operation_id),
                    beneficiary=subject,
                    call_id=row.call_id,
                    started_at=now,
                )
                .on_conflict_do_nothing()
                .returning(UserDataMethodAccess.operation_id)
            )
            if recorded is None:
                raise conflict(
                    "read_already_started", "check the original read receipt"
                )

    @staticmethod
    def _active_path(parent, row, now):
        return (
            row.revoked_at is None
            and parent.revoked_at is None
            and now < min(parent.expires_at, row.expires_at)
        )

    async def finish_method_access(
        self,
        subject: str,
        receipt: MethodReadReceipt,
        operation_id: str,
        now: datetime,
        *,
        success: bool,
    ) -> bool:
        async with self._sessions()() as session, session.begin():
            parent, row = await self._lock_read(
                session, subject, receipt.grant_id, receipt.method_call_id
            )
            attempt = await session.get(
                UserDataMethodAccess, uuid.UUID(operation_id), with_for_update=True
            )
            if (
                attempt is None
                or attempt.beneficiary != subject
                or attempt.call_id != row.call_id
                or attempt.finished_at is not None
            ):
                raise conflict("read_mismatch", "check the original read receipt")
            allowed = success and self._active_path(parent, row, now)
            attempt.finished_at = now
            attempt.released = allowed
            if allowed:
                session.add(
                    UserDataRead(
                        id=attempt.operation_id,
                        at=now,
                        owner_subject=subject,
                        app=parent.executor_app,
                        item_id=receipt.read.material_id,
                        sha256=receipt.sha256,
                        version_no=receipt.read.version_no,
                        reader="method:" + str(row.call_id),
                        operation="content",
                        grant_id=parent.id,
                        beneficiary=subject,
                        reader_role=parent.reader_role,
                    )
                )
            return allowed

    async def revoke_method_read(
        self,
        subject: str,
        grant_id: str,
        call_id: str,
        withdrawal: MethodWithdrawal,
        now: datetime,
    ) -> MethodReadReceipt:
        async with self._sessions()() as session, session.begin():
            _, row = await self._lock_read(
                session, subject, uuid.UUID(grant_id), uuid.UUID(call_id)
            )
            receipt = await self._method_receipt(session, subject, call_id, now)
            if receipt is None:
                raise not_found("grant")
            if (
                receipt.preview_id != withdrawal.preview_id
                or receipt.revision != withdrawal.revision
            ):
                raise conflict("preview_changed", "review the current read activity")
            if row.withdrawal_id == withdrawal.operation_id:
                return receipt
            if receipt.state != "active":
                raise conflict("grant_inactive", "the original grant is unavailable")
            row.withdrawal_id = withdrawal.operation_id
            row.withdrawal_preview = withdrawal.preview_id
            row.revoked_at = now
            try:
                await session.flush()
            except IntegrityError as exc:
                raise conflict("withdrawal_conflict", "operation already used") from exc
            return receipt.model_copy(
                update={
                    "withdrawal_id": withdrawal.operation_id,
                    "revoked_at": now,
                    "state": "revoked",
                }
            )

    async def store_method_read(
        self, subject: str, grant_id: str, consent: MethodReadConsent
    ) -> None:
        call_id = consent.read.path[-1].call_id
        values = consent.read.model_dump(mode="json")
        async with self._sessions()() as session, session.begin():
            parent = await session.get(
                UserDataRunGrant, uuid.UUID(grant_id), with_for_update=True
            )
            if (
                parent is None
                or parent.revoked_at is not None
                or not parent.method_only
                or parent.beneficiary != subject
                or parent.ref != consent.read.parent_ref
                or parent.expires_at < consent.expires_at
            ):
                raise conflict("grant_inactive", "the original grant is unavailable")
            # Re-reading the same signed record does not issue a new permission.
            stored = await session.get(
                UserDataMethodRead, (subject, call_id), with_for_update=True
            )
            if stored is None:
                if not await session.scalar(
                    self._active_use(
                        subject,
                        consent.read.material_id,
                        "app:knowbench",
                        consent.read.version_no,
                    ).with_for_update(read=True)
                ):
                    raise conflict(
                        "not_shown", "the selected version is no longer displayed"
                    )
                await session.execute(
                    insert(UserDataMethodRead)
                    .values(
                        beneficiary=subject,
                        call_id=call_id,
                        grant_id=uuid.UUID(grant_id),
                        binding=values,
                        expires_at=consent.expires_at,
                    )
                    .on_conflict_do_nothing(index_elements=["beneficiary", "call_id"])
                )
                stored = await session.get(
                    UserDataMethodRead, (subject, call_id), with_for_update=True
                )
            if (
                stored is None
                or stored.revoked_at is not None
                or str(stored.grant_id) != grant_id
                or stored.binding != values
                or stored.expires_at != consent.expires_at
            ):
                raise conflict(
                    "method_read_conflict",
                    "this invocation already has a different consent",
                )

    async def method_read(
        self, subject: str, call_id: str, now: datetime
    ) -> MethodReadReceipt | None:
        async with self._sessions()() as session:
            return await self._method_receipt(session, subject, call_id, now)

    @staticmethod
    async def _method_receipt(
        session: AsyncSession, subject: str, call_id: str, now: datetime
    ) -> MethodReadReceipt | None:
        access = UserDataMethodAccess
        counts = (
            select(
                func.count().label("attempts"),
                func.count(access.finished_at).label("finished"),
                func.count().filter(access.released.is_(True)).label("released"),
            )
            .where(access.beneficiary == subject, access.call_id == uuid.UUID(call_id))
            .subquery()
        )
        # Inspect both decisions in the same snapshot, including a withdrawal.
        path, parent = UserDataMethodRead, UserDataRunGrant
        result = (
            await session.execute(
                select(
                    path,
                    parent,
                    UserDataInputSet.pins,
                    counts.c.attempts,
                    counts.c.finished,
                    counts.c.released,
                )
                .join_from(path, counts, text("true"))
                .join(parent, path.grant_id == parent.id)
                .join(UserDataInputSet, parent.input_set_id == UserDataInputSet.id)
                .where(
                    path.beneficiary == subject,
                    path.call_id == uuid.UUID(call_id),
                    parent.beneficiary == subject,
                    parent.issued_by == subject,
                    parent.method_only.is_(True),
                    parent.executor_app == "knowbench",
                )
            )
        ).one_or_none()
        if result is None:
            return None
        row, grant, pins, attempts, finished, released = result
        read = MethodRead.model_validate(row.binding)
        if (
            len(pins) != 1
            or pins[0]["material_id"] != str(read.material_id)
            or pins[0]["version_no"] != read.version_no
            or read.path[-1].call_id != row.call_id
            or read.parent_ref != grant.ref
        ):
            raise conflict(
                "method_read_conflict", "the grant does not match its original path"
            )
        expiry = min(row.expires_at, grant.expires_at)
        revoked = row.revoked_at or grant.revoked_at
        return MethodReadReceipt(
            read=read,
            sha256=pins[0]["sha256"],
            grant_id=grant.id,
            revision=grant.revision,
            withdrawal_id=row.withdrawal_id,
            preview_id=row.withdrawal_preview
            or uuid.uuid5(
                grant.id,
                f"{row.call_id}:{grant.revision}:{attempts}:{finished}:{released}",
            ),
            in_flight=attempts - finished,
            released=released,
            method_call_id=row.call_id,
            expires_at=expiry,
            revoked_at=revoked,
            state="revoked" if revoked else "expired" if expiry <= now else "active",
        )

    async def grant_ids(
        self,
        *,
        executor_app: str | None = None,
        ref: str | None = None,
        beneficiary: str | None = None,
        material_id: str | None = None,
        active_at: datetime | None = None,
    ) -> list[str]:
        async with self._sessions()() as session:
            query = select(UserDataRunGrant.id)
            if executor_app is not None:
                query = query.where(UserDataRunGrant.executor_app == executor_app)
            if ref is not None:
                query = query.where(UserDataRunGrant.ref == ref)
            if beneficiary is not None:
                query = query.where(UserDataRunGrant.beneficiary == beneficiary)
            if material_id is not None:
                query = query.where(
                    exists().where(
                        UserDataRunGrantItem.grant_id == UserDataRunGrant.id,
                        UserDataRunGrantItem.item_id == uuid.UUID(material_id),
                    )
                )
            if active_at is not None:
                query = query.where(
                    UserDataRunGrant.revoked_at.is_(None),
                    UserDataRunGrant.expires_at > active_at,
                )
            rows = await session.execute(
                query.order_by(UserDataRunGrant.issued_at, UserDataRunGrant.revision)
            )
            return [str(r) for r in rows.scalars()]

    async def revoke(self, grant_ids: list[str], at: datetime, reason: str) -> int:
        """撤还没撤的；已撤的再撤一次照样成功（不改原来的时间与原因）。"""
        if not grant_ids:
            return 0
        async with self._sessions()() as session:
            result = await session.execute(
                update(UserDataRunGrant)
                .where(
                    UserDataRunGrant.id.in_([uuid.UUID(g) for g in grant_ids]),
                    UserDataRunGrant.revoked_at.is_(None),
                )
                .values(revoked_at=at, revoke_reason=reason)
            )
            await session.commit()
            return int(cast(CursorResult, result).rowcount or 0)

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
    ) -> None:
        async with self._sessions()() as session:
            key = uuid.UUID(grant_id)
            if operation == "process":
                version_id = await session.scalar(
                    select(UserDataVersion.id).where(
                        UserDataVersion.item_id == uuid.UUID(material_id),
                        UserDataVersion.version_no == version_no,
                    )
                )
                if version_id is None:
                    raise not_found("version")
                await reading_orders.require_live(session, key, version_id, at)
            else:
                await platform_consent.check_release(session, key, beneficiary, at)
            if access_id is not None:
                attempt = await session.get(
                    UserDataPlatformAccess, access_id, with_for_update=True
                )
                if not attempt or attempt.grant_id != key or attempt.finished_at:
                    raise conflict(
                        "attempt_changed", "platform access was already resolved"
                    )
                attempt.released = True
                attempt.finished_at = at
            session.add(
                UserDataRead(
                    id=access_id or uuid.uuid4(),
                    at=at,
                    owner_subject=owner,
                    app=acting_app,
                    item_id=uuid.UUID(material_id),
                    version_no=version_no,
                    sha256=sha256,
                    reader=reader,
                    operation=operation,
                    grant_id=uuid.UUID(grant_id),
                    beneficiary=beneficiary,
                    reader_role=reader_role,
                )
            )
            await session.commit()

    async def reads_of(
        self,
        subject: str,
        material_id: str | None,
        *,
        as_owner: bool,
        version_no: int | None = None,
        before: str | None,
        limit: int,
    ) -> list[dict[str, object]]:
        # The cursor must belong to this same viewer and material filter.
        event, grant, access, path = (
            UserDataRead,
            UserDataRunGrant,
            UserDataMethodAccess,
            UserDataMethodRead,
        )
        # Direct downloads identify the reader. Delegated access identifies its
        # beneficiary, and must never treat an executor name as a customer.
        mine = or_(
            event.beneficiary == subject,
            and_(
                event.grant_id.is_(None),
                event.reader == subject,
                or_(
                    event.operation.in_(("owner-download", "format")),
                    event.reading.is_not(None),
                ),
            ),
        )
        filters = [event.owner_subject == subject if as_owner else mine]
        if material_id:
            filters.append(event.item_id == uuid.UUID(material_id))
        if version_no is not None:
            filters.append(event.version_no == version_no)
        async with self._sessions()() as session:
            if before:
                cursor = await session.scalar(
                    select(event).where(*filters, event.id == uuid.UUID(before))
                )
                if cursor is None:
                    raise not_found("receipt")
                filters.append(tuple_(event.at, event.id) < (cursor.at, cursor.id))
            rows = await session.execute(
                select(event, grant, path.binding, mine.is_(True))
                .outerjoin(grant, event.grant_id == grant.id)
                .outerjoin(access, access.operation_id == event.id)
                .outerjoin(
                    path,
                    and_(
                        path.beneficiary == access.beneficiary,
                        path.call_id == access.call_id,
                        path.grant_id == event.grant_id,
                    ),
                )
                .where(*filters)
                .order_by(event.at.desc(), event.id.desc())
                .limit(limit)
            )
            out = []
            for row, source, binding, own in rows:
                # An owner can see use of their version without learning another
                # customer's identity, request, purpose, or grant identifiers.
                if not own or (source and source.beneficiary != subject):
                    source = None
                method = (
                    MethodRead.model_validate(binding) if source and binding else None
                )
                out.append(
                    {
                        "receipt_id": str(row.id),
                        "at": row.at,
                        "material_id": str(row.item_id),
                        "function_call_id": (
                            str(row.id)
                            if method
                            else row.reader.removeprefix("function:")
                            if own and row.reader.startswith("function:")
                            else None
                        ),
                        "version_no": row.version_no,
                        "operation": row.operation,
                        "reading": row.reading if own else None,
                        "app": row.app,
                        "sha256": row.sha256,
                        "reader_role": row.reader_role,
                        "mine": own,
                        "grant_id": str(row.grant_id) if source else None,
                        "revision": source.revision if source else None,
                        "reference": str(method.task_id)
                        if method
                        else source.ref
                        if source
                        else None,
                        "purpose": method.purpose if method else None,
                        "method_call_id": str(method.path[-1].call_id)
                        if method
                        else None,
                        "process": source.process if source else None,
                    }
                )
            return out

    # —— 会话 ——

    async def add_session(self, session: Session) -> Session:
        async with self._sessions()() as db:
            db.add(
                UserDataSession(
                    id=uuid.UUID(session.id),
                    subject=session.subject,
                    executor_app=session.executor_app,
                    scope_use=session.scope_use,
                    created_at=session.created_at,
                    expires_at=session.expires_at,
                )
            )
            await db.commit()
        return session

    async def get_session(self, session_id: str) -> Session | None:
        try:
            key = uuid.UUID(session_id)
        except (ValueError, TypeError):
            return None
        async with self._sessions()() as db:
            row = await db.get(UserDataSession, key)
            if row is None:
                return None
            return Session(
                id=str(row.id),
                subject=row.subject,
                executor_app=row.executor_app,
                scope_use=row.scope_use,
                created_at=row.created_at,
                expires_at=row.expires_at,
                ended_at=row.ended_at,
            )

    async def end_session(self, session_id: str, at: datetime) -> None:
        async with self._sessions()() as db:
            await db.execute(
                update(UserDataSession)
                .where(
                    UserDataSession.id == uuid.UUID(session_id),
                    UserDataSession.ended_at.is_(None),
                )
                .values(ended_at=at)
            )
            await db.commit()

    # —— 产出区 ——

    async def find_output(
        self, owner: str, caller: str, task_ref: str, run_ref: str, name: str
    ) -> tuple[Output, ContentVersion] | None:
        async with self._sessions()() as session:
            row = await session.scalar(
                select(UserDataOutput).where(
                    UserDataOutput.owner_subject == owner,
                    UserDataOutput.caller == caller,
                    UserDataOutput.task_ref == task_ref,
                    UserDataOutput.run_ref == run_ref,
                    UserDataOutput.name == name,
                )
            )
            if row is None:
                return None
            version = await session.scalar(
                select(UserDataVersion).where(
                    UserDataVersion.item_id == row.item_id,
                    UserDataVersion.version_no == 1,
                )
            )
            assert version is not None
            return _output(row), _version(version)

    @staticmethod
    async def _filing(
        session: AsyncSession,
        subject: str,
        operation: uuid.UUID | None,
        origin: str | None,
    ) -> Filing | None:
        rows = (
            (
                await session.execute(
                    text("""
            SELECT operation,origin,request_digest,item_id::text AS material_id,
                   version_no,sha256,created_at
            FROM library_filing WHERE subject=:subject
             AND (operation=CAST(:op AS uuid) OR origin=:origin)
        """),
                    {"subject": subject, "op": operation, "origin": origin},
                )
            )
            .mappings()
            .all()
        )
        if len(rows) > 1:
            raise conflict(
                "filing_conflict", "The operation belongs to a different file"
            )
        return Filing(**rows[0]) if rows else None

    async def filing(
        self,
        subject: str,
        *,
        operation: uuid.UUID | None = None,
        origin: str | None = None,
    ) -> Filing | None:
        async with self._sessions()() as session:
            return await self._filing(session, subject, operation, origin)

    @staticmethod
    async def _conversions(
        session: AsyncSession, subject: str, source: str, version: int
    ) -> list[str | None]:
        visible = exists().where(
            UserDataHolding.item_id == UserDataItem.id,
            UserDataHolding.subject == subject,
            UserDataHolding.ended_at.is_(None),
            or_(UserDataHolding.version_no.is_(None), UserDataHolding.version_no == 1),
        )
        rows = await session.execute(
            select(
                UserDataItem.id,
                and_(
                    UserDataItem.deleted_at.is_(None),
                    UserDataItem.disabled_at.is_(None),
                    UserDataItem.purged_at.is_(None),
                    visible,
                ),
            )
            .where(
                UserDataItem.owner_subject == subject,
                UserDataItem.content_origin == "output",
                UserDataItem.provenance["converted_from"].astext == source,
                UserDataItem.provenance["converted_version"].astext == str(version),
            )
            .order_by(UserDataItem.created_at, UserDataItem.id)
        )
        return [str(item) if live else None for item, live in rows]

    async def conversions(
        self, subject: str, source: str, version: int
    ) -> list[str | None]:
        async with self._sessions()() as session:
            return await self._conversions(session, subject, source, version)

    async def retention_ceiling(
        self, subject: str, pins: list[tuple[str, int]]
    ) -> License:
        async with self._sessions()() as session:
            return await self._ceiling(session, subject, pins)

    @staticmethod
    async def _ceiling(
        session: AsyncSession, subject: str, pins: list[tuple[str, int]]
    ) -> License:
        """Keep source versions and rights locked through commit."""
        if not pins:
            return "sale"
        keys = {(uuid.UUID(item), number) for item, number in pins}
        i, v, h = UserDataItem, UserDataVersion, UserDataHolding
        rows = await session.execute(
            select(i.id, v.version_no, h.license)
            .select_from(v)
            .join(i, i.id == v.item_id)
            .join(h, h.item_id == i.id)
            .where(
                tuple_(v.item_id, v.version_no).in_(keys),
                i.disabled_at.is_(None),
                i.purged_at.is_(None),
                i.provenance["can_retain"].astext.is_distinct_from("false"),
                h.subject == subject,
                h.ended_at.is_(None),
                or_(h.version_no.is_(None), h.version_no == v.version_no),
            )
            .order_by(i.id, v.version_no, h.id)
            .with_for_update(read=True)
        )
        covered: dict[tuple[uuid.UUID, int], License] = {}
        for item, number, level in rows:
            key = (item, number)
            covered[key] = max(
                covered.get(key, "self"), check_license(level), key=license_rank
            )
        if keys != covered.keys():
            raise denied("retention_denied", "Missing permission for a source version")
        return min(covered.values(), key=license_rank)

    async def file_personal(
        self,
        receipt: Filing,
        material: Material,
        version: ContentVersion,
        holding: Holding,
        pins: list[tuple[str, int]],
    ) -> Filing:
        subject = material.owner
        async with self._sessions()() as session, session.begin():
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                {"key": f"filing:{subject}"},
            )
            prior = await self._filing(
                session, subject, receipt.operation, receipt.origin
            )
            if prior:
                return prior.verify(receipt.origin, receipt.request_digest)
            provenance = material.provenance or {}
            original = provenance.get("converted_from")
            if original:
                # Do not recopy, delete or merge pre-receipt conversions.
                previous = await self._conversions(
                    session,
                    subject,
                    str(original),
                    int(str(provenance["converted_version"])),
                )
                if previous:
                    raise conflict(
                        "converted_before",
                        "This original was converted before receipts were introduced",
                    )
                source = await session.get(
                    UserDataItem, uuid.UUID(str(original)), with_for_update=True
                )
                if (
                    not source
                    or source.owner_subject != subject
                    or source.disabled_at
                    or source.deleted_at
                    or source.current_version != provenance["converted_version"]
                    or source.sha256 != version.sha256
                ):
                    raise conflict(
                        "filing_conflict",
                        "The historical source is no longer available",
                    )
            ceiling = await self._ceiling(session, subject, pins)
            if license_rank(material.license) > license_rank(ceiling):
                raise denied("retention_denied", "Input permissions changed")
            check_size(version.size_bytes, await space_used(session, subject))
            await insert_material(session, material, version, holding)
            await session.execute(
                text("""
                INSERT INTO library_filing
                 (subject,operation,origin,request_digest,item_id,version_no,sha256,created_at)
                VALUES (:subject,:operation,:origin,:digest,:item,:version,:sha,:at)
            """),
                dict(
                    subject=subject,
                    operation=receipt.operation,
                    origin=receipt.origin,
                    digest=receipt.request_digest,
                    item=uuid.UUID(material.id),
                    version=version.version_no,
                    sha=version.sha256,
                    at=receipt.created_at,
                ),
            )
            return receipt

    async def add_output(
        self,
        material: Material,
        version: ContentVersion,
        holding: Holding,
        output: Output,
    ) -> Material:
        """一个事务里写资料、第 1 版、使用权与产出记录；同一次运行同名的撞了就 409。"""
        async with self._sessions()() as session:
            entity = await insert_material(session, material, version, holding)
            session.add(
                UserDataOutput(
                    item_id=uuid.UUID(material.id),
                    owner_subject=output.owner,
                    caller=output.caller,
                    task_ref=output.task_ref,
                    run_ref=output.run_ref,
                    name=output.name,
                    evidence=output.evidence,
                    created_at=output.created_at,
                )
            )
            try:
                await session.commit()
            except IntegrityError as exc:  # 并发写同一次运行的同名产出
                await session.rollback()
                if "uq_user_data_output_run" in str(exc):
                    raise conflict(
                        "output_exists", "this run already wrote it"
                    ) from None
                raise
            return entity

    async def output(self, material_id: str) -> Output | None:
        async with self._sessions()() as session:
            row = await session.get(UserDataOutput, uuid.UUID(material_id))
            return _output(row) if row is not None else None

    # —— 禁用与清除 ——

    async def disable(self, material_id: str, at: datetime) -> bool:
        async with self._sessions()() as session:
            result = await session.execute(
                update(UserDataItem)
                .where(
                    UserDataItem.id == uuid.UUID(material_id),
                    UserDataItem.disabled_at.is_(None),
                )
                .values(disabled_at=at)
            )
            await session.commit()
            return bool(cast(CursorResult, result).rowcount)

    async def other_holders(self, material_id: str, owner: str) -> int:
        """除所有者以外还有几条有效的使用权（买家、引用）。"""
        async with self._sessions()() as session:
            return int(
                await session.scalar(
                    select(func.count()).where(
                        UserDataHolding.item_id == uuid.UUID(material_id),
                        UserDataHolding.subject != owner,
                        UserDataHolding.ended_at.is_(None),
                    )
                )
                or 0
            )

    async def frozen_used_by_others(self, author: str, use: str) -> bool:
        """有没有作者以外的人凭这份冻结绑定签过授权（请过这一版专家）。"""
        async with self._sessions()() as session:
            found = await session.scalar(
                select(UserDataRunGrantItem.grant_id)
                .join(
                    UserDataRunGrant,
                    UserDataRunGrant.id == UserDataRunGrantItem.grant_id,
                )
                .where(
                    UserDataRunGrantItem.basis == "frozen_binding",
                    UserDataRunGrantItem.basis_ref == use,
                    UserDataRunGrant.beneficiary != author,
                )
                .limit(1)
            )
            return found is not None

    async def preview_platform(
        self, subject: str, use: str, at: datetime
    ) -> PlatformPreview:
        async with self._sessions()() as session:
            await platform_consent.lock_scope(session, subject)
            return await platform_consent.snapshot(session, subject, use, at)

    async def close_platform(
        self,
        subject: str,
        use: str,
        at: datetime,
        reason: str,
        action: PlatformAction | None,
    ) -> PlatformReceipt:
        async with self._sessions()() as session, session.begin():
            return await platform_consent.close(
                session, subject, use, at, reason, action
            )

    async def platform_receipts(
        self, subject: str, operation_id: uuid.UUID | None = None
    ) -> list[PlatformReceipt]:
        row = UserDataPlatformDecision
        stmt = select(row).where(row.subject == subject, row.reason == "withdrawn")
        if operation_id is not None:
            stmt = stmt.where(row.operation_id == operation_id)
        else:
            stmt = stmt.where(row.synced_at.is_(None))
        async with self._sessions()() as session:
            return [
                platform_consent.receipt(r)
                for r in await session.scalars(
                    stmt.order_by(row.effective_at.desc(), row.operation_id)
                )
            ]

    async def begin_platform_access(self, grant: RunGrant, at: datetime) -> uuid.UUID:
        async with self._sessions()() as session, session.begin():
            key = uuid.UUID(grant.id)
            await platform_consent.check_release(session, key, grant.beneficiary, at)
            access_id = uuid.uuid4()
            session.add(
                UserDataPlatformAccess(id=access_id, grant_id=key, started_at=at)
            )
            return access_id

    async def fail_platform_access(self, access_id: uuid.UUID, at: datetime) -> None:
        async with self._sessions()() as session, session.begin():
            await session.execute(
                update(UserDataPlatformAccess)
                .where(
                    UserDataPlatformAccess.id == access_id,
                    UserDataPlatformAccess.finished_at.is_(None),
                )
                .values(finished_at=at, released=False)
            )

    async def authorizations(
        self, subject: str, query: AuthorizationQuery, at: datetime
    ) -> AuthorizationPage:
        async with self._sessions()() as session:
            return await authorizations.list_authorizations(session, subject, query, at)

    async def owned_material_ids(self, subject: str) -> list[str]:
        async with self._sessions()() as session:
            rows = await session.execute(
                select(UserDataItem.id).where(
                    UserDataItem.owner_subject == subject,
                    UserDataItem.purged_at.is_(None),
                )
            )
            return [str(r) for r in rows.scalars()]

    async def end_holdings(self, subject: str, at: datetime, reason: str) -> int:
        async with self._sessions()() as session:
            result = await session.execute(
                update(UserDataHolding)
                .where(
                    UserDataHolding.subject == subject,
                    UserDataHolding.ended_at.is_(None),
                )
                .values(ended_at=at, end_reason=reason)
            )
            await session.commit()
            return int(cast(CursorResult, result).rowcount or 0)

    async def withdraw_all_uses(self, subject: str, at: datetime) -> int:
        async with self._sessions()() as session:
            result = await session.execute(
                update(UserDataUse)
                .where(
                    UserDataUse.subject == subject, UserDataUse.withdrawn_at.is_(None)
                )
                .values(withdrawn_at=at)
            )
            await session.commit()
            return int(cast(CursorResult, result).rowcount or 0)

    async def mark_purged(
        self,
        material_id: str,
        at: datetime,
        *,
        deletion_id: str,
        reason: str,
        actor: str,
        pending: list[str],
    ) -> None:
        """清除：描述字段、名字清掉，库里的读法内容（正文、按页文字、事实行）删掉，标清除
        时间；原件对象由服务先删。读法版本那一行留着（编号、摘要，留痕用）。"""
        async with self._sessions()() as session:
            row = await session.get(
                UserDataItem, uuid.UUID(material_id), with_for_update=True
            )
            if row is None:
                raise not_found()
            if row.purged_at is not None:
                return
            renditions = (
                select(UserDataRendition.id)
                .join(
                    UserDataVersion, UserDataVersion.id == UserDataRendition.version_id
                )
                .where(UserDataVersion.item_id == row.id)
            )
            for table in (UserDataText, UserDataPage):
                await session.execute(
                    delete(table).where(table.rendition_id.in_(renditions))
                )
            for table in (UserDataFactRaw, UserDataFact):
                await session.execute(delete(table).where(table.item_id == row.id))
            row.purged_at = at
            row.deleted_at = row.deleted_at or at
            row.name = "(cleared)"
            row.affiliations = {}
            _store_description(row, Description())
            await session.execute(
                delete(IndustryImport).where(IndustryImport.item_id == row.id)
            )
            row.provenance = None
            await session.execute(
                update(UserDataHolding)
                .where(
                    UserDataHolding.item_id == row.id,
                    UserDataHolding.ended_at.is_(None),
                )
                .values(ended_at=at, end_reason="purged")
            )
            grants = select(UserDataRunGrantItem.grant_id).where(
                UserDataRunGrantItem.item_id == row.id
            )
            await session.execute(
                update(UserDataRunGrant)
                .where(
                    UserDataRunGrant.id.in_(grants),
                    UserDataRunGrant.revoked_at.is_(None),
                    UserDataRunGrant.expires_at > at,
                )
                .values(revoked_at=at, revoke_reason="purged")
            )
            session.add(
                UserDataDeletion(
                    id=uuid.UUID(deletion_id),
                    subject=row.owner_subject,
                    item_id=row.id,
                    action="purge",
                    reason=reason,
                    actor=actor,
                    requested_at=at,
                    state="processing",
                    pending=pending,
                )
            )
            await session.commit()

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
    ) -> None:
        async with self._sessions()() as session:
            session.add(
                UserDataDeletion(
                    id=uuid.UUID(deletion_id),
                    subject=subject,
                    item_id=uuid.UUID(material_id) if material_id else None,
                    action=action,
                    reason=reason,
                    actor=actor,
                    requested_at=at,
                    state="processing" if pending else "done",
                    pending=pending,
                    done_at=None if pending else at,
                )
            )
            await session.commit()

    async def deletions_of(self, subject: str) -> list[dict[str, object]]:
        async with self._sessions()() as session:
            rows = await session.execute(
                select(UserDataDeletion)
                .where(UserDataDeletion.subject == subject)
                .order_by(UserDataDeletion.requested_at)
            )
            return [
                {
                    "id": str(r.id),
                    "material_id": str(r.item_id) if r.item_id else None,
                    "action": r.action,
                    "reason": r.reason,
                    "state": r.state,
                    "pending": list(r.pending),
                }
                for r in rows.scalars()
            ]

    async def record_released_ref(
        self,
        executor_app: str,
        ref: str,
        beneficiary: str | None,
        released_at: datetime,
    ) -> None:
        async with self._sessions()() as session:
            stmt = (
                insert(UserDataReleasedRef)
                .values(
                    executor_app=executor_app,
                    ref=ref,
                    beneficiary=beneficiary,
                    released_at=released_at,
                )
                .on_conflict_do_nothing(index_elements=["executor_app", "ref"])
            )
            await session.execute(stmt)
            await session.commit()

    async def is_ref_released(self, executor_app: str, ref: str) -> bool:
        async with self._sessions()() as session:
            row = await session.get(UserDataReleasedRef, (executor_app, ref))
            return row is not None

    async def has_frozen_bindings(self, material_id: str) -> bool:
        """这份资料冻结给过专家吗：交付时冻结的用途（`expert:<专家>@<版本>`）还有效，或者
        有人凭冻结绑定签过授权。只「绑给专家」、还没交付冻结的（`expert:<专家>`）不算
        （账 185：已上架专家的绑定没人请过时，清除不能真删）。"""
        async with self._sessions()() as session:
            mid = uuid.UUID(material_id)
            frozen = await session.scalar(
                select(UserDataUse.id)
                .where(
                    UserDataUse.item_id == mid,
                    UserDataUse.use.startswith("expert:", autoescape=True),
                    UserDataUse.use.contains("@", autoescape=True),
                    UserDataUse.withdrawn_at.is_(None),
                )
                .limit(1)
            )
            if frozen is not None:
                return True
            granted = await session.scalar(
                select(UserDataRunGrantItem.item_id)
                .where(
                    UserDataRunGrantItem.item_id == mid,
                    UserDataRunGrantItem.basis == "frozen_binding",
                )
                .limit(1)
            )
            return granted is not None

    async def active_grants_for_others(
        self, material_id: str, owner: str, now: datetime
    ) -> bool:
        async with self._sessions()() as session:
            mid = uuid.UUID(material_id)
            row = await session.execute(
                select(UserDataRunGrant.id)
                .join(
                    UserDataRunGrantItem,
                    UserDataRunGrantItem.grant_id == UserDataRunGrant.id,
                )
                .where(
                    UserDataRunGrantItem.item_id == mid,
                    UserDataRunGrant.beneficiary != owner,
                    UserDataRunGrant.revoked_at.is_(None),
                    UserDataRunGrant.expires_at > now,
                )
                .limit(1)
            )
            return row.scalar() is not None
