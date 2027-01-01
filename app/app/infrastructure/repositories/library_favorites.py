"""Keep only locators in decision history. Re-evaluate visibility on every read."""

from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, and_, func, literal, or_, select, text
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Subquery

from app.application.errors.exceptions import ConcurrencyConflictError, NotFoundError
from app.domain.library_favorites import (
    FavoriteCard,
    FavoriteCards,
    FavoriteDecision,
    FavoriteReceipt,
    PublicCard,
    PublicCards,
)
from app.domain.public_access import PublicGate
from app.domain.user_library import PUBLIC_OWNER, ContentVersion
from app.infrastructure.models.library_favorite import FavoriteRecord as Record
from app.infrastructure.models.user_data import UserDataHolding as Holding
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.models.user_data import UserDataRead
from app.infrastructure.models.user_data import UserDataVersion as Version
from app.infrastructure.repositories.restrictions import covers
from app.infrastructure.repositories.user_library import content_version

PAGE_SIZE = 20


def _latest(subject: str) -> Subquery:
    return (
        select(Record)
        .where(Record.subject == subject)
        .distinct(Record.material_id)
        .order_by(Record.material_id, Record.revision.desc())
        .subquery()
    )


def _public(subject: str, gate: PublicGate) -> ColumnElement[bool]:
    return and_(
        literal(gate.allows(subject)),
        Item.owner_subject == PUBLIC_OWNER,
        Item.content_origin == "disclosure",
        Item.deleted_at.is_(None),
        Item.disabled_at.is_(None),
        Item.purged_at.is_(None),
        Item.provenance["channel"].astext != "",
        Item.provenance["channel_doc_id"].astext != "",
        Holding.subject == PUBLIC_OWNER,
        Holding.basis == "collect",
        Holding.ended_at.is_(None),
        covers(Holding, Version.version_no),
    )


async def originals(
    db: AsyncSession, subject: str, gate: PublicGate, q: str, page: int
) -> PublicCards:
    latest = _latest(subject)
    rows = (
        (
            await db.execute(
                select(
                    Item.id,
                    Item.name,
                    Version.version_no,
                    Item.provenance["channel"].astext,
                    latest.c.revision,
                    latest.c.saved,
                )
                .select_from(Item)
                .join(
                    Version,
                    (Version.item_id == Item.id)
                    & (Version.version_no == Item.current_version),
                )
                .join(Holding, Holding.item_id == Item.id)
                .outerjoin(latest, latest.c.material_id == Item.id)
                .where(
                    _public(subject, gate),
                    Item.name.icontains(q.strip(), autoescape=True),
                )
                .order_by(Item.name, Item.id)
                .limit(PAGE_SIZE + 1)
                .offset((page - 1) * PAGE_SIZE)
            )
        )
        .tuples()
        .all()
    )
    return PublicCards(
        items=[
            PublicCard(
                material_id=key,
                name=name,
                version_no=v,
                channel=channel,
                revision=revision or 0,
                saved=bool(saved),
            )
            for key, name, v, channel, revision, saved in rows[:PAGE_SIZE]
        ],
        more=len(rows) > PAGE_SIZE,
    )


async def favorites(
    db: AsyncSession, subject: str, gate: PublicGate, page: int
) -> FavoriteCards:
    latest = _latest(subject)
    personal = (
        select(
            func.jsonb_agg(
                aggregate_order_by(
                    func.jsonb_build_object(
                        "holding_id",
                        Holding.id,
                        "version_no",
                        func.coalesce(Holding.version_no, Item.current_version),
                        "basis",
                        Holding.basis,
                    ),
                    Holding.version_no.desc(),
                    Holding.id,
                )
            )
        )
        .where(
            Holding.item_id == Item.id,
            Holding.subject == subject,
            Holding.ended_at.is_(None),
        )
        .correlate(Item)
        .scalar_subquery()
    )
    visible = _public(subject, gate)
    rows = (
        (
            await db.execute(
                select(
                    Item.id,
                    Item.name,
                    Version.version_no,
                    latest.c.revision,
                    visible,
                    personal,
                )
                .select_from(Item)
                .join(latest, (latest.c.material_id == Item.id) & latest.c.saved)
                .join(
                    Version,
                    (Version.item_id == Item.id)
                    & (Version.version_no == latest.c.version_no),
                )
                .outerjoin(
                    Holding,
                    (Holding.item_id == Item.id)
                    & (Holding.subject == PUBLIC_OWNER)
                    & (Holding.basis == "collect")
                    & Holding.ended_at.is_(None),
                )
                .where(
                    Item.disabled_at.is_(None),
                    Item.purged_at.is_(None),
                    or_(visible, personal.is_not(None)),
                )
                .order_by(Item.name, Item.id)
                .limit(PAGE_SIZE + 1)
                .offset((page - 1) * PAGE_SIZE)
            )
        )
        .tuples()
        .all()
    )
    return FavoriteCards(
        items=[
            FavoriteCard(
                material_id=key,
                name=name,
                version_no=v,
                revision=revision,
                public=bool(public),
                sources=other or [],
            )
            for key, name, v, revision, public, other in rows[:PAGE_SIZE]
        ],
        more=len(rows) > PAGE_SIZE,
    )


async def public_version(
    db: AsyncSession,
    subject: str,
    gate: PublicGate,
    item: UUID,
    version: int,
    *,
    current: bool = False,
    lock: bool = False,
) -> ContentVersion:
    query = (
        select(Version)
        .join(Item, Item.id == Version.item_id)
        .join(Holding, Holding.item_id == Item.id)
        .where(Item.id == item, Version.version_no == version, _public(subject, gate))
    )
    if current:
        query = query.where(Item.current_version == version)
    row = await db.scalar(query.with_for_update(read=True) if lock else query)
    if not row:
        raise NotFoundError()
    return content_version(row)


def _receipt(record: Record) -> FavoriteReceipt:
    return FavoriteReceipt.model_validate(record, from_attributes=True)


async def lookup(db: AsyncSession, subject: str, operation: UUID) -> FavoriteReceipt:
    row = await db.get(Record, (subject, operation))
    if row is None:
        raise NotFoundError()
    return _receipt(row)


async def decide(
    db: AsyncSession,
    subject: str,
    gate: PublicGate,
    req: FavoriteDecision,
    *,
    save: bool,
) -> FavoriteReceipt:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": "kb-favorite:" + subject},
    )
    expected = FavoriteReceipt(
        operation=req.operation,
        material_id=req.material_id,
        version_no=req.version_no,
        revision=req.revision + 1,
        saved=save,
    )
    prior = await db.get(Record, (subject, req.operation))
    if prior:
        if _receipt(prior) != expected:
            raise ConcurrencyConflictError(code="favorite_operation_changed")
        return expected
    last = await db.scalar(
        select(Record)
        .filter_by(subject=subject, material_id=req.material_id)
        .order_by(Record.revision.desc())
        .limit(1)
    )
    if save:
        await public_version(
            db, subject, gate, req.material_id, req.version_no, current=True, lock=True
        )
    elif not last or last.version_no != req.version_no:
        raise NotFoundError()
    if (last.revision if last else 0) != req.revision or bool(
        last and last.saved
    ) == save:
        raise ConcurrencyConflictError(code="favorite_changed")
    db.add(Record(subject=subject, **expected.model_dump()))
    await db.commit()
    return expected


async def release(
    db: AsyncSession, subject: str, gate: PublicGate, version: ContentVersion
) -> None:
    # A transfer can outlive a withdrawal. Recheck the public evidence under lock.
    item = UUID(version.material_id)
    actual = await public_version(
        db, subject, gate, item, version.version_no, lock=True
    )
    if actual.sha256 != version.sha256 or actual.id != version.id:
        raise NotFoundError()
    db.add(
        UserDataRead(
            id=uuid4(),
            at=func.now(),
            owner_subject=PUBLIC_OWNER,
            app="knowbase",
            item_id=item,
            version_no=version.version_no,
            sha256=version.sha256,
            reader=subject,
            operation="content",
            reading={"basis": "public"},
        )
    )
    await db.commit()
