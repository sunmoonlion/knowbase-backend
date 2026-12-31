"""资料库的记录（PostgreSQL，SDD 0043 第二节）。

资料就是 `user_data_item` 的一行：当前版本的几栏（sha256、object_key、size_bytes、
media_type）缓存当前版本；内容版本、使用权、改动记录在各自的表里。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, datetime
from typing import cast

from sqlalchemy import and_, delete, exists, func, or_, select, true, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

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
from app.domain.library_reader import (
    ReadingPage,
    ReadWindow,
    SearchReceipt,
    reading_page,
)
from app.domain.library_search import (
    READING_KINDS,
    ListedEntry,
    ShelfQuery,
    ShelfWindow,
)
from app.domain.personal_table import TablePage, TableWindow
from app.domain.reading_index import unavailable_index
from app.domain.reading_orders import ProcessingChoice, ProcessingItem
from app.domain.user_data import conflict, not_found, refused
from app.domain.user_library import (
    PUBLIC_OWNER,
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
from app.domain.vocabulary import class_of
from app.infrastructure.models.user_data import (
    ApprovedReading,
    UserDataBindingFreeze,
    UserDataDeletion,
    UserDataDisplayDecision,
    UserDataExpert,
    UserDataHolding,
    UserDataItem,
    UserDataMaterialLog,
    UserDataPlatformDecision,
    UserDataRead,
    UserDataRendition,
    UserDataRunGrant,
    UserDataRunGrantItem,
    UserDataUse,
    UserDataVersion,
)
from app.infrastructure.repositories import (
    display,
    library_search,
    personal_table,
    platform_consent,
    reading_indexes,
    reading_orders,
)
from app.infrastructure.repositories.classification import catalog
from app.infrastructure.repositories.knowledge_arrivals import (
    Plan,
    held_sources,
    prepare,
)


def _rendition(row: UserDataRendition, current: bool) -> Rendition:
    return Rendition(
        id=str(row.id),
        version_id=str(row.version_id),
        kind=row.kind,  # type: ignore[arg-type]
        rendition_no=row.rendition_no,
        processor=row.processor,
        processor_version=row.processor_version,
        status=row.status,  # type: ignore[arg-type]
        created_at=row.created_at,
        sha256=row.sha256,
        detail=dict(row.detail or {}),
        ready_at=row.ready_at,
        current=current,
    )


async def _renditions(session: AsyncSession, version_id: str) -> list[Rendition]:
    rows = await session.execute(
        select(UserDataRendition, ApprovedReading.current)
        .outerjoin(ApprovedReading)
        .where(
            UserDataRendition.version_id == uuid.UUID(version_id),
            (UserDataRendition.status != "ready")
            | ApprovedReading.rendition_id.is_not(None),
        )
        .order_by(UserDataRendition.kind, UserDataRendition.rendition_no)
    )
    return [_rendition(row, bool(selected)) for row, selected in rows]


def _uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError):
        return None


def item_description(row: UserDataItem) -> Description:
    status = row.description_status
    if status not in ("unconfirmed", "confirmed", "checked"):
        raise ValueError("Invalid document description status")
    return Description(
        subject=row.subject_code,
        doc_type=row.doc_type,
        period_start=row.period_start,
        period_end=row.period_end,
        disclosed_on=row.disclosed_on,
        data_format=row.data_format,
        status=status,
        vocab_version=row.vocab_version or 0,
        edition=row.doc_edition or "full",
        topics=tuple(row.topics or ()),
        industry=row.industry,
        classification_revision=row.classification_revision,
        service_industries=tuple(row.affiliations),
        specialties=tuple(
            code for group in row.affiliations.values() for code in group
        ),
        language=row.language,
        attributes=dict(row.attributes or {}),
    )


def _material(row: UserDataItem) -> Material:
    return Material(
        id=str(row.id),
        owner=row.owner_subject,
        name=row.name,
        content_origin=row.content_origin,  # type: ignore[arg-type]
        license=row.license,  # type: ignore[arg-type]
        description=item_description(row),
        current_version=row.current_version,
        created_at=row.created_at,
        deleted_at=row.deleted_at,
        disabled_at=row.disabled_at,
        provenance=dict(row.provenance) if row.provenance is not None else None,
        purged_at=row.purged_at,
    )


def _version(row: UserDataVersion) -> ContentVersion:
    return ContentVersion(
        id=str(row.id),
        material_id=str(row.item_id),
        version_no=row.version_no,
        sha256=row.sha256,
        size_bytes=row.size_bytes,
        media_type=row.media_type,
        object_key=row.object_key,
        created_at=row.created_at,
        created_by=row.created_by,
        disclosed_on=row.disclosed_on,
        source_url=row.source_url,
    )


def _holding(row: UserDataHolding) -> Holding:
    return Holding(
        id=str(row.id),
        subject=row.subject,
        material_id=str(row.item_id),
        basis=row.basis,  # type: ignore[arg-type]
        license=row.license,  # type: ignore[arg-type]
        created_at=row.created_at,
        version_no=row.version_no,
        ref=row.ref,
        ended_at=row.ended_at,
        end_reason=row.end_reason,
    )


def _listed(
    item: UserDataItem,
    claim: UserDataHolding,
    version: UserDataVersion,
    count: int,
    shown: list[str] | None,
    readings: list[str] | None,
) -> ListedEntry:
    return ListedEntry(
        _material(item),
        _holding(claim),
        _version(version),
        count,
        tuple(shown or ()),
        tuple(k for k in READING_KINDS if readings and k in readings),
    )


async def _apply_description(
    session: AsyncSession, row: UserDataItem, description: Description
) -> None:
    if description.classification_revision is None and (
        row.industry
        or row.affiliations
        or row.attributes
        or description.classified
        or description.attributes
    ):
        raise refused("classification_required", "review the current classification")
    if description.classification_revision is not None or (
        description.doc_type and class_of(description.doc_type) == "research"
    ):
        row.affiliations = description.affiliations(
            await catalog(session, writing=True)
        )
    else:
        row.affiliations = {}
    _store_description(row, description)


def _store_description(row: UserDataItem, description: Description) -> None:
    row.classification_revision = description.classification_revision
    row.subject_code = description.subject
    row.doc_type = description.doc_type
    row.period_start = description.period_start
    row.period_end = description.period_end
    row.disclosed_on = description.disclosed_on
    row.data_format = description.data_format
    row.description_status = description.status
    row.vocab_version = description.vocab_version
    row.doc_edition = description.edition
    row.topics = list(description.topics)
    row.industry = description.industry
    row.language = description.language
    row.attributes = dict(description.attributes)


async def space_used(session: AsyncSession, subject: str) -> int:
    others = exists().where(
        UserDataHolding.item_id == UserDataItem.id,
        UserDataHolding.subject != UserDataItem.owner_subject,
        UserDataHolding.ended_at.is_(None),
    )
    total = await session.scalar(
        select(func.coalesce(func.sum(UserDataVersion.size_bytes), 0))
        .join(UserDataItem, UserDataItem.id == UserDataVersion.item_id)
        .where(
            UserDataItem.owner_subject == subject,
            or_(UserDataItem.deleted_at.is_(None), others),
        )
    )
    return int(total or 0)


async def insert_material(
    session: AsyncSession, material: Material, version: ContentVersion, holding: Holding
) -> Material:
    """在调用方的事务里写资料、第 1 版与所有者的使用权（产出区写入也用它）。"""
    row = UserDataItem(
        id=uuid.UUID(material.id),
        owner_subject=material.owner,
        name=material.name,
        media_type=version.media_type,
        size_bytes=version.size_bytes,
        sha256=version.sha256,
        object_key=version.object_key,
        created_at=material.created_at,
        content_origin=material.content_origin,
        license=material.license,
        current_version=1,
        provenance=material.provenance,
    )
    await _apply_description(session, row, material.description)
    session.add(row)
    await session.flush()
    session.add(_version_row(version))
    session.add(_holding_row(holding))
    await session.flush()
    if (material.content_origin, holding.basis) in {
        ("upload", "upload"),
        ("collected", "collect"),
    } and material.owner == holding.subject:
        await display.apply_preference(
            session,
            material.owner,
            row.id,
            material.content_origin,
            material.created_at,
        )
    await session.refresh(row)
    return _material(row)


async def insert_upload(
    session: AsyncSession,
    material: Material,
    version: ContentVersion,
    holding: Holding,
    uses: Sequence[Use],
    logs: Sequence[LogEntry],
) -> Material:
    entity = await insert_material(session, material, version, holding)
    key = uuid.UUID(material.id)
    for use in uses:
        session.add(
            UserDataUse(
                id=uuid.UUID(use.id),
                subject=use.subject,
                item_id=key,
                use=use.use,
                scope=dict(use.scope),
                version_no=use.version_no,
                created_at=use.created_at,
                created_via=use.created_via,
            )
        )
    for use in uses:
        await reading_orders.enqueue_upload(session, version, use)
    for log in logs:
        session.add(
            UserDataMaterialLog(
                item_id=key,
                at=material.created_at,
                actor=material.owner,
                what=log.what,
                before=dict(log.before),
                after=dict(log.after),
            )
        )
    return entity


async def append_version(
    session: AsyncSession,
    version: ContentVersion,
    uses: Sequence[Use] = (),
    description: Description | None = None,
) -> Material:
    key = uuid.UUID(version.material_id)
    row = await session.get(UserDataItem, key, with_for_update=True)
    if row is None or row.deleted_at is not None or row.disabled_at is not None:
        raise not_found()
    if version.version_no != row.current_version + 1:
        raise conflict("version_conflict", "another version was added first")
    session.add(_version_row(version))
    row.current_version = version.version_no
    row.sha256 = version.sha256
    row.size_bytes = version.size_bytes
    row.media_type = version.media_type
    row.object_key = version.object_key
    for use in uses:
        basis = await _ensure_use(session, use)
        await reading_orders.enqueue_upload(session, version, basis)
    if description is not None:
        await _apply_description(session, row, description)
        row.provenance = {**(row.provenance or {}), "source_url": version.source_url}
    await session.flush()
    await session.refresh(row)
    entity = _material(row)
    return entity


async def receive_one(
    db: AsyncSession,
    delivery: OriginalDelivery,
    plan: Plan,
    preparation: UploadPreparation,
    written: list[str],
    *,
    staged_key: str | None = None,
) -> Delivered:
    row = plan.arrival
    target = plan.target
    public = target.owner == PUBLIC_OWNER
    if row.version_id is not None:
        version = await db.get(UserDataVersion, row.version_id)
        if not version or version.sha256 != row.sha256:
            raise conflict("original_changed", "check the original receipt")
        saved = await db.get(UserDataItem, version.item_id, with_for_update=True)
        if not saved:
            raise not_found()
        if not plan.replay:
            db.add(row)
        return Delivered(_material(saved), _version(version), False)

    previous = plan.previous
    now = preparation.now()
    material_id = str(previous.item_id) if previous else preparation.new_id()
    content = replace(
        preparation.content_version(
            target.owner,
            material_id,
            previous.version_no + 1 if previous else 1,
            delivery.media,
            delivery.content,
            now,
            object_key=staged_key,
        ),
        disclosed_on=target.description.disclosed_on,
        source_url=delivery.source_url,
    )
    if previous:
        material = await append_version(db, content, description=target.description)
    else:
        material = await insert_material(
            db,
            Material(
                id=material_id,
                owner=target.owner,
                name=delivery.name,
                content_origin="disclosure" if public else "collected",
                license=target.license,
                description=target.description,
                current_version=1,
                created_at=now,
                provenance=delivery.provenance(target),
            ),
            content,
            Holding(
                id=preparation.new_id(),
                subject=target.owner,
                material_id=material_id,
                basis="collect",
                license=target.license,
                created_at=now,
            ),
        )
        if not public:
            await _ensure_use(
                db,
                replace(
                    preparation.processing_basis(target.owner, content),
                    created_via="knowfeed",
                ),
            )
    row.version_id = uuid.UUID(content.id)
    row.object_key = content.object_key
    db.add(row)
    await db.flush()
    if staged_key is None:
        written.append(content.object_key)
        await preparation.objects.put(
            content.object_key, delivery.content, delivery.media
        )
    return Delivered(material, content, True)


class SqlUserLibraryRepository:
    def __init__(
        self, sessions: Callable[[], async_sessionmaker[AsyncSession]]
    ) -> None:
        self._sessions = sessions

    async def classification(self) -> Catalog:
        async with self._sessions()() as session:
            return await catalog(session)

    async def add_material(
        self,
        material: Material,
        version: ContentVersion,
        holding: Holding,
        *,
        uses: Sequence[Use] = (),
        logs: Sequence[LogEntry] = (),
    ) -> Material:
        """一个事务里记资料、第 1 版、所有者的使用权，连同上传时的同意依据（账号默认
        展示）与留痕（识别、上传时选的许可档）。"""
        async with self._sessions()() as session, session.begin():
            return await insert_upload(session, material, version, holding, uses, logs)

    async def add_version(
        self, version: ContentVersion, *, uses: Sequence[Use] = ()
    ) -> Material:
        """记下一个内容版本：锁住资料，版本号必须正好是当前的下一个；缓存跟着换。"""
        async with self._sessions()() as session, session.begin():
            return await append_version(session, version, uses)

    async def receive_original(
        self,
        delivery: OriginalDelivery,
        targets: list[Recipient],
        preparation: UploadPreparation,
    ) -> list[Delivered]:
        written: list[str] = []
        outcomes: dict[str, Delivered] = {}
        async with self._sessions()() as session, session.begin():
            plans = await prepare(session, delivery, targets)
            pending = [p for p in plans if p.arrival.decision == "review"]
            try:
                if pending:
                    # No partial grants when another recipient's delivery conflicts.
                    for plan in pending:
                        if plan.replay:
                            continue
                        row = plan.arrival
                        row.object_key = (
                            f"{preparation.prefix.rstrip('/')}/review/{row.id}"
                        )
                        session.add(row)
                        written.append(row.object_key)
                        await preparation.objects.put(
                            row.object_key, delivery.content, delivery.media
                        )
                    await session.flush()
                else:
                    for plan in sorted(plans, key=lambda p: p.target.realm):
                        outcomes[plan.target.realm] = await receive_one(
                            session, delivery, plan, preparation, written
                        )
            except Exception:
                # Only roll back objects belonging to this uncommitted transaction.
                # A lost commit reply leaves all objects available for reconciliation.
                for key in written:
                    await preparation.objects.delete(key)
                raise
        if pending:
            raise conflict("original_review", "check delivery evidence by handoff")
        return [outcomes[t.realm] for t in targets]

    async def renditions(self, version_id: str) -> list[Rendition]:
        async with self._sessions()() as session:
            return await _renditions(session, version_id)

    async def public_holdings(
        self, *, subject: str, doc_type: str, start: date, end: date, edition: str
    ) -> list[HoldingMatch]:
        """只查公共原件主档；许可档不是公开性，披露日不是报告期。"""
        async with self._sessions()() as session:
            rows = await session.execute(
                select(
                    UserDataItem.id, UserDataItem.current_version, UserDataItem.sha256
                )
                .where(
                    UserDataItem.owner_subject == PUBLIC_OWNER,
                    UserDataItem.content_origin == "disclosure",
                    UserDataItem.subject_code == subject,
                    UserDataItem.doc_type == doc_type,
                    UserDataItem.doc_edition == edition,
                    UserDataItem.period_start == start,
                    UserDataItem.period_end == end,
                    UserDataItem.purged_at.is_(None),
                    UserDataItem.deleted_at.is_(None),
                    UserDataItem.disabled_at.is_(None),
                )
                .order_by(UserDataItem.id)
            )
            return [
                HoldingMatch(str(row.id), row.current_version, row.sha256)
                for row in rows
            ]

    async def get_material(self, material_id: str) -> Material | None:
        key = _uuid(material_id)
        if key is None:
            return None
        async with self._sessions()() as session:
            row = await session.get(UserDataItem, key)
            return _material(row) if row is not None else None

    async def sources(
        self,
        subject: str,
        material_id: str,
        version_no: int,
        holding_id: str | None,
        page: int,
    ) -> SourcePage | None:
        item = _uuid(material_id)
        holding = _uuid(holding_id) if holding_id is not None else None
        if item is None or (holding_id is not None and holding is None):
            return None
        async with self._sessions()() as session:
            return await held_sources(session, subject, item, version_no, holding, page)

    async def versions(self, material_id: str) -> list[ContentVersion]:
        key = _uuid(material_id)
        if key is None:
            return []
        async with self._sessions()() as session:
            rows = await session.execute(
                select(UserDataVersion)
                .where(UserDataVersion.item_id == key)
                .order_by(UserDataVersion.version_no)
            )
            return [_version(r) for r in rows.scalars()]

    async def version(self, material_id: str, version_no: int) -> ContentVersion | None:
        key = _uuid(material_id)
        if key is None:
            return None
        async with self._sessions()() as session:
            row = await session.scalar(
                select(UserDataVersion).where(
                    UserDataVersion.item_id == key,
                    UserDataVersion.version_no == version_no,
                )
            )
            return _version(row) if row is not None else None

    async def purchase_locations(
        self, lines: Sequence[PurchaseLine], *, seller_view: bool
    ) -> dict[str, str]:
        """按完整成交行核买家的有效记录。卖方回到自己的持有，买方不依赖卖方仍持有。"""
        keys = [
            (
                key,
                line.seller,
                line.buyer,
                line.transaction_ref,
                line.version_no,
                line.sha256,
            )
            for line in lines
            if (key := _uuid(line.material_id)) is not None
        ]
        if not keys:
            return {}
        purchase, item, version = UserDataHolding, UserDataItem, UserDataVersion
        viewer = aliased(UserDataHolding) if seller_view else purchase
        stmt = (
            select(purchase.ref, viewer.id)
            .select_from(purchase)
            .join(item, item.id == purchase.item_id)
            .join(
                version,
                and_(
                    version.item_id == item.id,
                    version.version_no == purchase.version_no,
                ),
            )
            .where(
                purchase.basis == "purchase",
                purchase.ended_at.is_(None),
                item.disabled_at.is_(None),
                item.purged_at.is_(None),
                tuple_(
                    item.id,
                    item.owner_subject,
                    purchase.subject,
                    purchase.ref,
                    version.version_no,
                    version.sha256,
                ).in_(keys),
            )
        )
        if seller_view:
            stmt = stmt.join(
                viewer,
                and_(
                    viewer.item_id == item.id,
                    viewer.subject == item.owner_subject,
                    viewer.version_no.is_(None),
                    viewer.ended_at.is_(None),
                ),
            )
        async with self._sessions()() as session:
            return {ref: str(key) for ref, key in await session.execute(stmt)}

    async def holdings_of(self, subject: str, material_id: str) -> list[Holding]:
        """这个用户对这份资料还有效的使用权。"""
        key = _uuid(material_id)
        if key is None:
            return []
        async with self._sessions()() as session:
            rows = await session.execute(
                select(UserDataHolding).where(
                    UserDataHolding.subject == subject,
                    UserDataHolding.item_id == key,
                    UserDataHolding.ended_at.is_(None),
                )
            )
            return [_holding(r) for r in rows.scalars()]

    async def listed(
        self,
        subject: str,
        material_id: str,
        version_no: int | None,
        holding_id: str | None,
    ) -> ListedEntry | None:
        stmt = library_search.listed_versions(subject, version_no).where(
            UserDataItem.id == _uuid(material_id)
        )
        if holding_id is not None:
            stmt = stmt.where(UserDataHolding.id == _uuid(holding_id))
        async with self._sessions()() as session:
            row = (
                (
                    await session.execute(
                        stmt.order_by(*library_search.preferred()).limit(1)
                    )
                )
                .tuples()
                .first()
            )
            return _listed(*row) if row else None

    async def personal_table(self, entry: ListedEntry, query: TableWindow) -> TablePage:
        async with self._sessions()() as session:
            return await personal_table.query(session, entry, query)

    async def search(
        self, subject: str, query: ShelfQuery
    ) -> tuple[ShelfWindow, list[ListedEntry]]:
        async with self._sessions()() as session:
            window, rows = await library_search.search(session, subject, query)
            return window, [_listed(*row) for row in rows]

    async def preparation_materials(self, subject: str) -> list[PreparationMaterial]:
        # 多笔权源可指向同一版。只合并本次提示，不改持有记录。
        item, version = UserDataItem, UserDataVersion
        fields = (item.id, item.name, version.version_no, version.sha256)
        latest = func.max(UserDataHolding.created_at)
        stmt = (
            library_search.held_versions(subject)
            .with_only_columns(*fields)
            .where(item.deleted_at.is_(None))
            .group_by(*fields)
            .order_by(latest.desc(), item.id, version.version_no.desc())
        )
        async with self._sessions()() as session:
            rows = await session.execute(stmt)
            return [
                PreparationMaterial(str(mid), name, number, digest)
                for mid, name, number, digest in rows
            ]

    async def shelf(
        self, subject: str, *, references_only: bool = False
    ) -> list[ShelfEntry]:
        """内部按取得依据核对，逐项保留不同来源和版本。"""
        stmt = library_search.held_versions(subject)
        if references_only:
            stmt = stmt.where(UserDataHolding.basis == "reference")
        async with self._sessions()() as session:
            rows = await session.execute(
                stmt.order_by(UserDataHolding.created_at.desc())
            )
            return [
                ShelfEntry(_material(i), _holding(h), _version(v)) for i, h, v in rows
            ]

    async def bytes_used(self, subject: str) -> int:
        """他名下的资料占的空间：所有版本都算；自己删了、但还有别人的使用权的，照算
        （SDD 0043 第 2.2 节：资料算所有者的空间，直到最后一条别人的使用权失效）。"""
        async with self._sessions()() as session:
            return await space_used(session, subject)

    async def set_description(
        self,
        material_id: str,
        description: Description,
        actor: str,
        at: datetime,
    ) -> Material:
        key = uuid.UUID(material_id)
        async with self._sessions()() as session:
            row = await session.get(UserDataItem, key, with_for_update=True)
            if row is None or row.deleted_at is not None:
                raise not_found()
            before = item_description(row).as_dict()
            await _apply_description(session, row, description)
            session.add(
                UserDataMaterialLog(
                    item_id=key,
                    at=at,
                    actor=actor,
                    what="description",
                    before=before,
                    after=description.as_dict(),
                )
            )
            await session.flush()
            await session.refresh(row)
            entity = _material(row)
            await session.commit()
            return entity

    async def set_license(
        self,
        material_id: str,
        license_: str,
        actor: str,
        at: datetime,
        attested: bool,
    ) -> Material:
        key = uuid.UUID(material_id)
        async with self._sessions()() as session:
            row = await session.get(UserDataItem, key, with_for_update=True)
            if row is None or row.deleted_at is not None:
                raise not_found()
            before = row.license
            row.license = license_
            # 所有者自己的使用权跟着改；买家的按交易时的依据，不动（第三轮评审 L3-11）
            await session.execute(
                update(UserDataHolding)
                .where(
                    UserDataHolding.item_id == key,
                    UserDataHolding.subject == row.owner_subject,
                    UserDataHolding.basis != "purchase",
                    UserDataHolding.ended_at.is_(None),
                )
                .values(license=license_)
            )
            session.add(
                UserDataMaterialLog(
                    item_id=key,
                    at=at,
                    actor=actor,
                    what="license",
                    before={"license": before},
                    after={"license": license_, "attested": attested},
                )
            )
            await session.flush()
            await session.refresh(row)
            entity = _material(row)
            await session.commit()
            return entity

    async def history(self, material_id: str) -> list[dict[str, object]]:
        key = _uuid(material_id)
        if key is None:
            return []
        async with self._sessions()() as session:
            rows = await session.execute(
                select(UserDataMaterialLog)
                .where(UserDataMaterialLog.item_id == key)
                .order_by(UserDataMaterialLog.at)
            )
            return [
                {
                    "at": r.at,
                    "actor": r.actor,
                    "what": r.what,
                    "before": r.before,
                    "after": r.after,
                }
                for r in rows.scalars()
            ]

    async def search_receipt(
        self, subject: str, entry: ListedEntry, key: uuid.UUID
    ) -> SearchReceipt:
        async with self._sessions()() as session:
            event = await session.get(UserDataRead, key)
            if (
                not event
                or event.reader != subject
                or event.app != "knowbase"
                or str(event.item_id) != entry.material.id
                or event.version_no != entry.version.version_no
                or event.sha256 != entry.version.sha256
                or not event.reading
                or event.reading.get("holding") != entry.holding.id
                or not event.reading.get("index")
            ):
                raise not_found("search")
            return SearchReceipt.model_validate(event.reading)

    async def read_page(
        self,
        subject: str,
        entry: ListedEntry,
        query: ReadWindow,
        content: bytes | TextReading | list[Page],
        at: datetime,
        receipt: SearchReceipt | None,
    ) -> ReadingPage:
        async with self._sessions()() as session:
            index = None
            match: bool | SearchReceipt | None = receipt
            if receipt:
                index = receipt.index
            elif query.search_id:
                index, match = await reading_indexes.web_match(
                    session, entry, subject, query, content
                )
            result = await asyncio.to_thread(
                reading_page, entry.version, content, query, match
            )
            evidence = {**result.evidence(query), "holding": entry.holding.id}
            if index:
                evidence.update(
                    index=str(index), total=result.total, offset=result.offset
                )
            await self._save_read(
                session,
                at,
                subject,
                "knowbase",
                entry,
                "rendition" if query.rendition else "content",
                None,
                result.read_id,
                evidence,
                receipt is not None,
            )
            return result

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
    ) -> None:
        async with self._sessions()() as session:
            await self._save_read(
                session,
                at,
                reader,
                actor,
                entry,
                operation,
                display_id,
                read_id,
                reading,
                False,
            )

    async def _save_read(
        self,
        session: AsyncSession,
        at: datetime,
        reader: str,
        actor: str | None,
        entry: ShelfEntry,
        operation: str,
        display_id: str | None,
        read_id: uuid.UUID | None,
        reading: dict[str, object] | None,
        replay: bool,
    ) -> None:
        key = uuid.UUID(entry.material.id)
        holding_id = entry.holding.id
        version_no = entry.version.version_no
        sha256 = entry.version.sha256
        # Fetching and parsing may outlive permission. Serialize final release
        # with changes to the item and the exact version's holdings.
        held = await library_search.lock_materials(session, reader, [(key, version_no)])
        if not any(str(row.id) == holding_id and row.sha256 == sha256 for row in held):
            raise not_found()
        if reading and (pin := reading.get("rendition")):
            if not isinstance(pin, dict) or not await session.scalar(
                select(UserDataRendition.id)
                .join(ApprovedReading)
                .join(
                    UserDataVersion,
                    UserDataVersion.id == UserDataRendition.version_id,
                )
                .where(
                    UserDataVersion.item_id == key,
                    UserDataVersion.version_no == version_no,
                    UserDataRendition.kind == pin["kind"],
                    UserDataRendition.rendition_no == pin["rendition_no"],
                    UserDataRendition.status == "ready",
                    UserDataRendition.sha256 == pin["sha256"],
                )
                .with_for_update(read=True)
            ):
                raise not_found("rendition")
        if display_id:
            shown = await session.get(
                UserDataUse, uuid.UUID(display_id), with_for_update=True
            )
            if (
                not shown
                or shown.withdrawn_at
                or shown.subject != reader
                or shown.item_id != key
                or (shown.use != "market" and shown.version_no != version_no)
            ):
                raise not_found()
        if reading and (index := reading.get("index")):
            current = await reading_indexes.approved_source(
                session, uuid.UUID(str(index)), lock=True
            )
            if (
                not current
                or current.material != key
                or current.version_no != version_no
            ):
                raise unavailable_index()
            if replay:
                return
            source, _ = await reading_indexes.ready_text(
                session, current.version, "web", lock=True
            )
            if source != current:
                raise unavailable_index()
        session.add(
            UserDataRead(
                id=read_id or uuid.uuid4(),
                at=at,
                owner_subject=entry.material.owner,
                app=actor,
                item_id=key,
                version_no=version_no,
                sha256=sha256,
                reader=reader,
                operation=operation,
                reading=reading,
            )
        )
        await session.commit()

    async def remove(self, material_id: str, subject: str, at: datetime) -> None:
        """所有者在栏里删：逻辑删，所有者的使用权结束；买家的使用权与内容都不动。"""
        key = uuid.UUID(material_id)
        async with self._sessions()() as session:
            row = await session.get(UserDataItem, key, with_for_update=True)
            if (
                row is None
                or row.deleted_at is not None
                or row.owner_subject != subject
            ):
                raise not_found()
            row.deleted_at = at
            await session.execute(
                update(UserDataHolding)
                .where(
                    UserDataHolding.item_id == key,
                    UserDataHolding.subject == subject,
                    UserDataHolding.basis != "purchase",
                    UserDataHolding.ended_at.is_(None),
                )
                .values(ended_at=at, end_reason="deleted")
            )
            # 删除事件写明对象与原因：撤所有者的关系，内容不删（0043 第 2.8 节）
            session.add(
                UserDataDeletion(
                    id=uuid.uuid4(),
                    subject=subject,
                    item_id=key,
                    action="relation",
                    reason="owner-removed",
                    actor=subject,
                    requested_at=at,
                    state="done",
                    pending=[],
                    done_at=at,
                )
            )
            await session.commit()

    # —— 同意依据（第四版） ——

    async def frozen_uses(
        self, subject: str, key: str, *, create: Sequence[Use] | None = None
    ) -> list[Use] | None:
        async with self._sessions()() as session, session.begin():
            if create is None:
                if await session.get(UserDataBindingFreeze, (subject, key)) is None:
                    return None
            else:
                inserted = await session.scalar(
                    insert(UserDataBindingFreeze)
                    .values(subject=subject, use=key)
                    .on_conflict_do_nothing()
                    .returning(UserDataBindingFreeze.use)
                )
                if inserted:
                    return [await _ensure_use(session, use) for use in create]
            rows = await session.scalars(
                select(UserDataUse)
                .where(
                    UserDataUse.subject == subject,
                    UserDataUse.use == key,
                    UserDataUse.withdrawn_at.is_(None),
                )
                .order_by(UserDataUse.item_id)
            )
            return [_use(row) for row in rows]

    async def add_platform_scope(self, uses: list[Use]) -> list[Use]:
        subject, name = uses[0].subject, uses[0].use
        async with self._sessions()() as session, session.begin():
            await platform_consent.lock_scope(session, subject)
            if await session.get(
                UserDataPlatformDecision, (subject, name)
            ) or await session.scalar(
                select(
                    exists().where(
                        UserDataUse.subject == subject,
                        UserDataUse.use == name,
                        UserDataUse.withdrawn_at.is_not(None),
                    )
                )
            ):
                raise conflict(
                    "process_closed", "a new decision needs a new process reference"
                )
            wanted = {u.material_id: u for u in uses}
            if any(wanted[u.material_id].version_no != u.version_no for u in uses):
                raise conflict("scope_conflict", "choose one version per material")
            existing = await platform_consent.sources(session, subject, name)
            if existing:
                if {(r.item_id, r.version_no) for r in existing} != {
                    (uuid.UUID(u.material_id) if u.material_id else None, u.version_no)
                    for u in uses
                }:
                    raise conflict("scope_conflict", "the confirmed scope has changed")
                return [_use(r) for r in existing]
            for u in sorted(wanted.values(), key=lambda u: u.material_id or ""):
                if u.material_id is not None:
                    key = uuid.UUID(u.material_id)
                    await session.get(UserDataItem, key, with_for_update=True)
                    if not await session.scalar(
                        covering_holding(subject, key, u.version_no).limit(1)
                    ):
                        raise not_found("version")
            return [await _ensure_use(session, u) for u in wanted.values()]

    async def processing_items(
        self, subject: str, version: ContentVersion, operation: uuid.UUID | None
    ) -> list[ProcessingItem]:
        async with self._sessions()() as session, session.begin():
            origin = await reading_orders.lock_version(session, subject, version)
            if operation:
                return [await reading_orders.receipt(session, version, operation)]
            return await reading_orders.preview(
                session, subject, version, personal=origin == "upload"
            )

    async def confirm_processing(
        self, version: ContentVersion, request: ProcessingChoice, basis: Use
    ) -> ProcessingItem:
        async with self._sessions()() as session, session.begin():
            if (
                await reading_orders.lock_version(session, basis.subject, version)
                != "upload"
            ):
                raise not_found()
            return await reading_orders.consent(
                session, version, request, basis, _ensure_use
            )

    async def withdraw_processing(
        self, subject: str, version: ContentVersion, operation: uuid.UUID, at: datetime
    ) -> ProcessingItem:
        async with self._sessions()() as session, session.begin():
            await reading_orders.lock_version(session, subject, version)
            return await reading_orders.withdraw(session, version, operation, at)

    async def add_use(self, use: Use) -> Use:
        """记一条同意依据；同一份资料（或账号级）、同一种用途已有有效的就回已有的那条。"""
        async with self._sessions()() as session:
            result = await _ensure_use(session, use)
            await session.commit()
            return result

    async def withdraw_use(
        self, subject: str, material_id: str, use: str, at: datetime
    ) -> bool:
        """撤这份资料的这种用途；没有有效的回 False。"""
        async with self._sessions()() as session:
            result = await session.execute(
                update(UserDataUse)
                .where(
                    UserDataUse.subject == subject,
                    UserDataUse.item_id == uuid.UUID(material_id),
                    UserDataUse.use == use,
                    UserDataUse.withdrawn_at.is_(None),
                )
                .values(withdrawn_at=at)
            )
            await session.commit()
            return bool(cast(CursorResult, result).rowcount)

    async def raise_frozen_license(
        self,
        subject: str,
        use: str,
        material_id: str,
        version_no: int,
        license_: str,
        at: datetime,
    ) -> Use | None:
        """把冻结的那一份记下的许可改成 license_（只往高改由服务核），留许可留痕。"""
        key = uuid.UUID(material_id)
        async with self._sessions()() as session:
            row = await session.scalar(
                select(UserDataUse)
                .where(
                    UserDataUse.subject == subject,
                    UserDataUse.item_id == key,
                    UserDataUse.use == use,
                    UserDataUse.version_no == version_no,
                    UserDataUse.withdrawn_at.is_(None),
                )
                .with_for_update()
            )
            if row is None:
                return None
            before = dict(row.scope or {})
            row.scope = {**before, "license": license_}
            session.add(
                UserDataMaterialLog(
                    item_id=key,
                    at=at,
                    actor=subject,
                    what="license",
                    before={"frozen": use, "license": before.get("license")},
                    after={"frozen": use, "license": license_, "attested": True},
                )
            )
            await session.commit()
            return _use(row)

    async def withdraw_named(self, subject: str, use: str, at: datetime) -> int:
        """撤订阅或冻结绑定的有效依据。"""
        async with self._sessions()() as session:
            await session.execute(
                delete(UserDataBindingFreeze).where(
                    UserDataBindingFreeze.subject == subject,
                    UserDataBindingFreeze.use == use,
                )
            )
            result = await session.execute(
                update(UserDataUse)
                .where(
                    UserDataUse.subject == subject,
                    UserDataUse.use == use,
                    UserDataUse.withdrawn_at.is_(None),
                )
                .values(withdrawn_at=at)
            )
            await session.commit()
            return int(cast(CursorResult, result).rowcount or 0)

    async def named(self, subject: str, prefix: str) -> list[Use]:
        """用途以 `prefix` 开头的有效依据，按时间。"""
        async with self._sessions()() as session:
            rows = await session.execute(
                select(UserDataUse)
                .where(
                    UserDataUse.subject == subject,
                    UserDataUse.use.startswith(prefix, autoescape=True),
                    UserDataUse.withdrawn_at.is_(None),
                )
                .order_by(UserDataUse.created_at, UserDataUse.use)
            )
            return [_use(r) for r in rows.scalars()]

    async def uses_of(self, subject: str, material_id: str) -> list[Use]:
        async with self._sessions()() as session:
            rows = await session.execute(
                select(UserDataUse)
                .where(
                    UserDataUse.subject == subject,
                    UserDataUse.item_id == uuid.UUID(material_id),
                    UserDataUse.withdrawn_at.is_(None),
                )
                .order_by(UserDataUse.created_at)
            )
            return [_use(r) for r in rows.scalars()]

    async def display_preview(
        self, subject: str, request: DisplayRequest, at: datetime
    ) -> DisplayPreview:
        async with self._sessions()() as session:
            await platform_consent.lock_scope(session, subject)
            return await display.impact(session, subject, request, at)

    async def decide_display(
        self,
        subject: str,
        action: DisplayDecision | uuid.UUID,
        now: Callable[[], datetime],
    ) -> DisplayReceipt:
        async with self._sessions()() as session:
            return await display.decide(session, subject, action, now)

    async def display_receipt(
        self, subject: str, operation_id: uuid.UUID
    ) -> DisplayReceipt:
        async with self._sessions()() as session:
            row = await session.get(UserDataDisplayDecision, (subject, operation_id))
            if row is None:
                raise not_found("decision")
            return display.receipt(row)

    async def display_column(self, subject: str, use: str) -> list[ShelfEntry]:
        item, holding, version, shown = (
            UserDataItem,
            UserDataHolding,
            UserDataVersion,
            UserDataUse,
        )
        stmt = (
            select(item, holding, version)
            .select_from(shown)
            .join(item, item.id == shown.item_id)
            .join(
                version,
                and_(
                    version.item_id == item.id, version.version_no == shown.version_no
                ),
            )
            .join(
                holding,
                and_(
                    holding.item_id == item.id,
                    holding.subject == subject,
                    holding.ended_at.is_(None),
                    or_(
                        holding.version_no.is_(None),
                        holding.version_no == shown.version_no,
                    ),
                ),
            )
            .where(
                shown.subject == subject,
                shown.use == use,
                shown.withdrawn_at.is_(None),
                item.disabled_at.is_(None),
                item.purged_at.is_(None),
            )
            .order_by(
                shown.created_at.desc(), shown.id, holding.created_at.desc(), holding.id
            )
        )
        async with self._sessions()() as session:
            rows = await session.execute(stmt)
            result: dict[uuid.UUID, ShelfEntry] = {}
            for m, h, v in rows:
                if v.id not in result:
                    result[v.id] = ShelfEntry(_material(m), _holding(h), _version(v))
            return list(result.values())

    async def material_ids_with_use(self, subject: str, use: str) -> set[str]:
        async with self._sessions()() as session:
            rows = await session.execute(
                select(UserDataUse.item_id).where(
                    UserDataUse.subject == subject,
                    UserDataUse.use == use,
                    UserDataUse.withdrawn_at.is_(None),
                    UserDataUse.item_id.is_not(None),
                )
            )
            return {str(r) for r in rows.scalars()}

    # —— 管理端（0044 第四节）：用量、词表、禁用 ——

    async def usage_by_subject(
        self, limit: int, offset: int = 0
    ) -> list[dict[str, object]]:
        """各用户的空间用量，多的在前；算法同 `bytes_used`。公开原件不算谁的空间。"""
        others = exists().where(
            UserDataHolding.item_id == UserDataItem.id,
            UserDataHolding.subject != UserDataItem.owner_subject,
            UserDataHolding.ended_at.is_(None),
        )
        used = func.coalesce(func.sum(UserDataVersion.size_bytes), 0)
        async with self._sessions()() as session:
            rows = await session.execute(
                select(
                    UserDataItem.owner_subject,
                    used.label("used"),
                    func.count(func.distinct(UserDataItem.id)).label("materials"),
                )
                .join(UserDataVersion, UserDataVersion.item_id == UserDataItem.id)
                .where(
                    UserDataItem.owner_subject != PUBLIC_OWNER,
                    or_(UserDataItem.deleted_at.is_(None), others),
                )
                .group_by(UserDataItem.owner_subject)
                .order_by(used.desc(), UserDataItem.owner_subject)
                .offset(offset)
                .limit(limit)
            )
            return [
                {"subject": subject, "bytes_used": int(b), "materials": int(n)}
                for subject, b, n in rows.all()
            ]

    async def description_stats(self) -> list[dict[str, object]]:
        """描述按词表版本、确认状态、细类数一数（没清除的）；旧词表的要重新确认。"""
        async with self._sessions()() as session:
            rows = await session.execute(
                select(
                    UserDataItem.vocab_version,
                    UserDataItem.description_status,
                    UserDataItem.doc_type,
                    func.count(),
                )
                .where(UserDataItem.purged_at.is_(None))
                .group_by(
                    UserDataItem.vocab_version,
                    UserDataItem.description_status,
                    UserDataItem.doc_type,
                )
            )
            return [
                {
                    "vocab_version": version,
                    "status": status,
                    "doc_type": doc_type,
                    "count": int(count),
                }
                for version, status, doc_type, count in rows.all()
            ]

    async def find_materials(
        self,
        *,
        owner: str | None = None,
        material_id: str | None = None,
        disabled: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Material]:
        """管理端找资料：按所有者、编号，或只看禁用了的；新的在前。"""
        query = select(UserDataItem).where(UserDataItem.purged_at.is_(None))
        if owner is not None:
            query = query.where(UserDataItem.owner_subject == owner)
        if material_id is not None:
            key = _uuid(material_id)
            if key is None:
                return []
            query = query.where(UserDataItem.id == key)
        if disabled:
            query = query.where(UserDataItem.disabled_at.is_not(None))
        async with self._sessions()() as session:
            rows = await session.execute(
                query.order_by(UserDataItem.created_at.desc(), UserDataItem.id.desc())
                .offset(offset)
                .limit(limit)
            )
            return [_material(r) for r in rows.scalars()]

    # —— 账号设置、名下专家 ——

    async def display_preference(
        self, subject: str, operation_id: uuid.UUID | None
    ) -> DisplayPreference:
        async with self._sessions()() as session:
            return await display.preference(session, subject, operation_id)

    async def change_preference(
        self, subject: str, action: PreferenceDecision, at: datetime
    ) -> DisplayPreference:
        async with self._sessions()() as session, session.begin():
            return await display.change_preference(session, subject, action, at)

    async def upsert_expert(self, expert: Expert) -> Expert:
        async with self._sessions()() as session:
            row = await session.get(UserDataExpert, expert.expert_id)
            if row is None:
                row = UserDataExpert(expert_id=expert.expert_id)
                session.add(row)
            elif row.owner_subject != expert.owner:
                raise conflict("expert_owner_changed", "the expert has another owner")
            row.owner_subject = expert.owner
            row.name = expert.name
            row.latest_version = expert.latest_version
            row.updated_at = expert.updated_at
            await session.commit()
            return expert

    async def experts_of(self, subject: str) -> list[Expert]:
        async with self._sessions()() as session:
            rows = await session.execute(
                select(UserDataExpert)
                .where(UserDataExpert.owner_subject == subject)
                .order_by(UserDataExpert.name)
            )
            return [
                Expert(
                    expert_id=r.expert_id,
                    owner=r.owner_subject,
                    name=r.name,
                    latest_version=r.latest_version,
                    updated_at=r.updated_at,
                )
                for r in rows.scalars()
            ]

    # —— 买家的使用权 ——

    async def revoke_purchase(self, seller, material_id, buyer, transaction_ref, at):
        key = _uuid(material_id)
        if key is None:
            raise not_found()
        async with self._sessions()() as session, session.begin():
            item = await session.get(UserDataItem, key, with_for_update=True)
            if item is None or item.owner_subject != seller:
                raise not_found()
            matches = (
                await session.scalars(
                    select(UserDataHolding).where(
                        UserDataHolding.item_id == key,
                        UserDataHolding.subject == buyer,
                        UserDataHolding.basis == "purchase",
                        UserDataHolding.ref == transaction_ref,
                    )
                )
            ).all()
            if not matches:
                # A delayed purchase may still arrive after a lost grant response.
                session.add(
                    UserDataHolding(
                        id=uuid.uuid4(),
                        item_id=key,
                        subject=buyer,
                        basis="purchase",
                        ref=transaction_ref,
                        license="self",
                        created_at=at,
                        ended_at=at,
                        end_reason="violation_taken_down",
                    )
                )
            versions = {h.version_no for h in matches if h.ended_at is None}
            for holding in matches:
                holding.ended_at = holding.ended_at or at
                holding.end_reason = "violation_taken_down"

            if versions:
                await session.flush()
                grants = select(UserDataRunGrantItem.grant_id).where(
                    UserDataRunGrantItem.item_id == key,
                    UserDataRunGrantItem.basis.in_(("display", "platform")),
                    ~covering_holding(
                        buyer, key, UserDataRunGrantItem.version_no
                    ).exists(),
                )
                # An unversioned holding covers every version of this material.
                if None not in versions:
                    grants = grants.where(UserDataRunGrantItem.version_no.in_(versions))
                await session.execute(
                    update(UserDataRunGrant)
                    .where(
                        UserDataRunGrant.beneficiary == buyer,
                        UserDataRunGrant.revoked_at.is_(None),
                        UserDataRunGrant.id.in_(grants),
                    )
                    .values(revoked_at=at, revoke_reason="violation_taken_down")
                )

    async def add_holding(self, holding: Holding) -> Holding:
        """记一条使用权；同一人、同一份、同一个交易编号已有有效的就回已有的那条。"""
        async with self._sessions()() as session:
            if holding.basis == "purchase":
                key = uuid.UUID(holding.material_id)
                await session.get(UserDataItem, key, with_for_update=True)
                revoked = await session.scalar(
                    select(UserDataHolding.id)
                    .where(
                        UserDataHolding.item_id == key,
                        UserDataHolding.subject == holding.subject,
                        UserDataHolding.basis == "purchase",
                        UserDataHolding.ref == holding.ref,
                        UserDataHolding.end_reason == "violation_taken_down",
                    )
                    .limit(1)
                )
                if revoked is not None:
                    raise conflict("purchase_revoked", "this purchase has been revoked")
            if holding.ref is not None:
                existing = await session.scalar(
                    select(UserDataHolding).where(
                        UserDataHolding.subject == holding.subject,
                        UserDataHolding.item_id == uuid.UUID(holding.material_id),
                        UserDataHolding.ref == holding.ref,
                        UserDataHolding.ended_at.is_(None),
                    )
                )
                if existing is not None:
                    return _holding(existing)
            session.add(_holding_row(holding))
            await session.commit()
            return holding


def covering_holding(buyer, key, version):
    return select(UserDataHolding.id).where(
        UserDataHolding.subject == buyer,
        UserDataHolding.item_id == key,
        UserDataHolding.ended_at.is_(None),
        or_(
            UserDataHolding.version_no.is_(None), UserDataHolding.version_no == version
        ),
    )


async def _ensure_use(session: AsyncSession, use: Use) -> Use:
    item = (
        UserDataUse.item_id == uuid.UUID(use.material_id)
        if use.material_id is not None
        else UserDataUse.item_id.is_(None)
    )
    existing = await session.scalar(
        select(UserDataUse).where(
            UserDataUse.subject == use.subject,
            item,
            UserDataUse.version_no == use.version_no
            if use.use.startswith("app:")
            else true(),
            UserDataUse.use == use.use,
            UserDataUse.withdrawn_at.is_(None),
        )
    )
    if existing is not None:
        return _use(existing)
    session.add(
        UserDataUse(
            id=uuid.UUID(use.id),
            subject=use.subject,
            item_id=uuid.UUID(use.material_id) if use.material_id else None,
            use=use.use,
            scope=dict(use.scope),
            version_no=use.version_no,
            created_at=use.created_at,
            created_via=use.created_via,
        )
    )
    return use


def _use(row: UserDataUse) -> Use:
    return Use(
        id=str(row.id),
        subject=row.subject,
        use=row.use,
        created_at=row.created_at,
        created_via=row.created_via,
        material_id=str(row.item_id) if row.item_id else None,
        version_no=row.version_no,
        scope=dict(row.scope or {}),
        withdrawn_at=row.withdrawn_at,
    )


def _version_row(version: ContentVersion) -> UserDataVersion:
    return UserDataVersion(
        id=uuid.UUID(version.id),
        item_id=uuid.UUID(version.material_id),
        version_no=version.version_no,
        sha256=version.sha256,
        size_bytes=version.size_bytes,
        media_type=version.media_type,
        object_key=version.object_key,
        created_at=version.created_at,
        created_by=version.created_by,
        disclosed_on=version.disclosed_on,
        source_url=version.source_url,
    )


def _holding_row(holding: Holding) -> UserDataHolding:
    return UserDataHolding(
        id=uuid.UUID(holding.id),
        subject=holding.subject,
        item_id=uuid.UUID(holding.material_id),
        basis=holding.basis,
        license=holding.license,
        version_no=holding.version_no,
        ref=holding.ref,
        created_at=holding.created_at,
    )
