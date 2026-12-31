"""Only the actual reader can follow a correction. A notice never grants access."""

from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.public_access import PublicGate
from app.domain.user_data import UserDataError
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.models.user_data import ApprovedReading
from app.infrastructure.models.user_data import UserDataRead as Read
from app.infrastructure.models.user_data import UserDataRunGrantItem as GrantItem
from app.infrastructure.repositories import platform_consent
from app.infrastructure.repositories.library_search import lock_materials
from app.infrastructure.repositories.standard_fields import Item, Table, Version
from app.infrastructure.repositories.standard_recalculation import valid_source
from app.infrastructure.repositories.user_runs import SqlUserRunRepository


class Correction(BaseModel):
    event: UUID
    read_id: UUID
    material_id: UUID
    version_no: int
    holding_id: UUID | None
    previous: int
    replacement: int | None
    current: int | None


async def _authorized(
    db: AsyncSession, subject: str, read: Read, gate: PublicGate, holding: UUID | None
) -> bool:
    if not read.grant_id:
        return read.reader == subject and not read.beneficiary and holding is not None
    if read.beneficiary != subject or read.version_no is None:
        return False
    try:
        grant = await platform_consent.check_release(
            db, read.grant_id, subject, datetime.now(UTC)
        )
    except UserDataError:
        return False
    entry = await db.scalar(
        select(GrantItem).where(
            GrantItem.grant_id == read.grant_id,
            GrantItem.item_id == read.item_id,
            GrantItem.version_no == read.version_no,
        )
    )
    if not entry or grant.scope != "content" or grant.executor_app != read.app:
        return False
    if entry.basis == "public":
        return gate.allows(subject)
    if entry.basis == "reference":
        return holding is not None
    if entry.basis == "display":
        return bool(
            await db.scalar(
                SqlUserRunRepository.active_use(
                    subject, read.item_id, entry.basis_ref, read.version_no
                ).with_for_update(read=True)
            )
        )
    return entry.basis in ("platform", "frozen_binding")


async def visible(
    db: AsyncSession,
    subject: str,
    event: UUID,
    gate: PublicGate,
    *,
    sending: bool = False,
) -> Correction | None:
    row = (
        await db.execute(
            text("""
        SELECT * FROM reading_correction
        WHERE event=:e AND owner_subject=:s AND state=:state
    """),
            dict(e=event, s=subject, state="queued" if sending else "received"),
        )
    ).one_or_none()
    if not row:
        return None
    read = await db.get(Read, row.read_id)
    if (
        not read
        or read.operation != "rendition"
        or not read.reading
        or not read.version_no
    ):
        return None
    candidates = await lock_materials(db, subject, [(read.item_id, read.version_no)])
    holding = next(
        (
            h.id
            for h in candidates
            if str(h.id) == read.reading.get("holding") and h.sha256 == read.sha256
        ),
        None,
    )
    if not await _authorized(db, subject, read, gate, holding):
        return None
    result = (
        await db.execute(
            select(Item, Version, Table)
            .select_from(Version)
            .join(Item, Item.id == Version.item_id)
            .join(Table, Table.version_id == Version.id)
            .join(ApprovedReading, ApprovedReading.rendition_id == Table.id)
            .where(
                Version.id == row.version_id,
                Version.item_id == read.item_id,
                Version.version_no == read.version_no,
                Version.sha256 == read.sha256,
                Table.id == row.prior,
                Table.kind == "table",
                Table.status == "ready",
                Item.owner_subject == PUBLIC_OWNER,
                Item.content_origin == "disclosure",
                Item.disabled_at.is_(None),
                Item.purged_at.is_(None),
                Item.deleted_at.is_(None),
            )
            .with_for_update(read=True)
        )
    ).one_or_none()
    if not result:
        return None
    item, version, prior = result
    if not await valid_source(db, version, item, prior):
        return None
    editions = await db.execute(
        select(Table, ApprovedReading.current)
        .join(ApprovedReading)
        .where(
            Table.version_id == version.id,
            Table.kind == "table",
            Table.status == "ready",
            (Table.id == row.replacement) | ApprovedReading.current,
        )
        .with_for_update(read=True)
    )
    current = replacement = None
    for table, active in editions:
        if await valid_source(db, version, item, table):
            if active:
                current = table.rendition_no
            if table.id == row.replacement:
                replacement = table.rendition_no
    return Correction(
        event=event,
        read_id=read.id,
        material_id=item.id,
        version_no=version.version_no,
        holding_id=holding,
        previous=prior.rendition_no,
        replacement=replacement,
        current=current,
    )
