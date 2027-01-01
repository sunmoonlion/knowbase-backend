"""Only the actual reader can follow a correction. A notice never grants access."""

from datetime import UTC, datetime
from typing import Literal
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


class Link(BaseModel):
    event: UUID
    material_id: UUID
    version_no: int
    holding_id: UUID | None


class TableCorrection(Link):
    kind: Literal["table"] = "table"
    read_id: UUID
    previous: int
    replacement: int | None
    current: int | None


class HeldVersion(BaseModel):
    version_no: int
    holding_id: UUID


class PublicationCorrection(Link):
    kind: Literal["publication"] = "publication"
    read_id: UUID | None
    revised: HeldVersion | None


Correction = TableCorrection | PublicationCorrection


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


async def _publication(
    db: AsyncSession, subject: str, event: UUID, gate: PublicGate
) -> PublicationCorrection | None:
    # Reconnect both immutable decisions. Never derive the replacement from
    # the current version number, or assume possession of the corrected file.
    pair = (
        await db.execute(
            text("""
        SELECT v.item_id,v.version_no,v.sha256,c.holding_id,c.read_id,
               revised.version_no AS newer,revised.sha256 AS digest
          FROM reading_correction c
          JOIN knowledge_arrival a ON a.id=c.prior AND a.version_id=c.version_id
          JOIN knowledge_arrival b ON b.id=c.replacement AND b.prior=a.id
            AND b.handoff=c.operation AND b.decision='correction'
            AND b.realm=a.realm AND b.owner=a.owner
            AND b.business_key=a.business_key AND b.source_key=a.source_key
          JOIN user_data_version v ON v.id=a.version_id AND v.sha256=a.sha256
          JOIN user_data_version revised ON revised.id=b.version_id
            AND revised.sha256=b.sha256 AND revised.item_id=v.item_id
            AND revised.version_no=v.version_no+1
         WHERE c.event=:event AND a.decision IN ('new','correction')
           AND a.realm='disclosure' AND a.owner=:public
    """),
            dict(event=event, public=PUBLIC_OWNER),
        )
    ).one_or_none()
    if not pair:
        return None
    pins = [(pair.item_id, n) for n in (pair.version_no, pair.newer)]
    held = await lock_materials(db, subject, pins)
    item = await db.get(Item, pair.item_id, with_for_update=True)
    if (
        not item
        or item.owner_subject != PUBLIC_OWNER
        or item.content_origin != "disclosure"
        or item.deleted_at
        or item.disabled_at
        or item.purged_at
    ):
        return None
    if pair.holding_id:
        if not any(
            h.id == pair.holding_id
            and h.version_no == pair.version_no
            and h.sha256 == pair.sha256
            for h in held
        ):
            return None
    else:
        read = await db.get(Read, pair.read_id)
        if (
            not read
            or not read.grant_id
            or read.operation not in ("content", "rendition")
            or read.item_id != pair.item_id
            or read.version_no != pair.version_no
            or read.sha256 != pair.sha256
            or not await _authorized(db, subject, read, gate, None)
        ):
            return None
    revised = next(
        (
            HeldVersion(version_no=h.version_no, holding_id=h.id)
            for h in held
            if h.version_no == pair.newer and h.sha256 == pair.digest
        ),
        None,
    )
    return PublicationCorrection(
        event=event,
        material_id=pair.item_id,
        version_no=pair.version_no,
        holding_id=pair.holding_id,
        read_id=pair.read_id,
        revised=revised,
    )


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
    if row.kind == "publication":
        return await _publication(db, subject, event, gate)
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
    return TableCorrection(
        event=event,
        read_id=read.id,
        material_id=item.id,
        version_no=version.version_no,
        holding_id=holding,
        previous=prior.rendition_no,
        replacement=replacement,
        current=current,
    )
