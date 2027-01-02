"""Check the accepted original and each requested reading without issuing an order."""

from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.fact_needs import FactKey
from app.domain.processing_order import (
    HandoffItem,
    HandoffResult,
    Kind,
    ReadingResult,
    processing_rules,
)
from app.domain.user_data import not_found
from app.domain.user_library import PUBLIC_OWNER, processing_use
from app.infrastructure.models.user_data import ApprovedReading
from app.infrastructure.repositories import reading_content, reading_orders
from app.infrastructure.repositories.restrictions import permitted_reading
from app.infrastructure.repositories.standard_fields import (
    Item,
    Table,
    Version,
)


async def accepted_original(
    db: AsyncSession,
    subject: str,
    handoff: UUID,
    digest: str,
    material_id: str,
    version_no: int,
    item_ref: str,
) -> tuple[UUID, UUID, str | None, str | None]:
    # A public reference is personal. A collected copy additionally needs the
    # same recipient line in the arrival evidence, even when the bytes match.
    match = (
        await db.execute(
            text("""
        SELECT v.id,h.id,i.subject_code,i.doc_type FROM knowledge_arrival a
        JOIN user_data_version v ON v.id=a.version_id AND v.sha256=a.sha256
        JOIN user_data_item i ON i.id=v.item_id AND a.owner=i.owner_subject
        JOIN user_data_holding h ON h.item_id=i.id AND h.subject=:subject
          AND h.ended_at IS NULL
          AND holding_covers(h.version_no,h.revoked_versions,v.version_no)
        WHERE a.handoff=:handoff AND a.decision<>'review' AND a.sha256=:sha
          AND i.id::text=:item AND v.version_no=:version
          AND i.disabled_at IS NULL AND i.deleted_at IS NULL AND i.purged_at IS NULL
          AND ((i.content_origin='disclosure' AND a.owner=:public
                AND h.basis='reference' AND h.ref=:ref AND h.version_no=v.version_no)
            OR (i.content_origin='collected' AND a.owner=:subject
                AND h.basis='collect' AND a.evidence#>>'{provenance,item_ref}'=:ref))
        FOR SHARE OF a,i,v,h
    """),
            dict(
                subject=subject,
                handoff=handoff,
                sha=digest,
                item=material_id,
                version=version_no,
                public=PUBLIC_OWNER,
                ref=item_ref,
            ),
        )
    ).first()
    if not match:
        raise not_found("handoff")
    return match[0], match[1], match[2], match[3]


async def check(db: AsyncSession, request: HandoffItem) -> HandoffResult:
    key = (
        FactKey.from_dict(request.facts.model_dump(mode="json")).checked()
        if request.facts
        else None
    )
    version_id, _, _, _ = await accepted_original(
        db,
        request.subject,
        request.handoff,
        request.sha256,
        request.material_id,
        request.version_no,
        request.item_ref,
    )
    version = await db.get(Version, version_id)
    item = await db.get(Item, version.item_id) if version else None
    if not version or not item or (key and key.subject != item.subject_code):
        raise not_found("handoff")
    readings = await inspect_readings(db, item, version, request.kinds, key)
    return HandoffResult(request=request.digest(), readings=readings)


async def inspect_readings(
    db: AsyncSession,
    item: Item,
    version: Version,
    kinds: tuple[Kind, ...],
    key: FactKey | None,
) -> dict[Kind, ReadingResult]:
    current = {
        r.kind: (r, op)
        for r, op in await db.execute(
            select(Table, ApprovedReading.operation)
            .join(ApprovedReading)
            .where(
                permitted_reading(),
                ApprovedReading.version_id == version.id,
                ApprovedReading.current,
                ApprovedReading.kind.in_(kinds),
                Table.status == "ready",
            )
            .with_for_update(read=True)
        )
    }
    result: dict[Kind, ReadingResult] = {}
    for kind in kinds:
        if kind not in current:
            result[kind] = await _missing(db, item, version, kind)
            continue
        table, operation = current[kind]
        reason, missing = await reading_content.review(db, item, version, table, key)
        result[kind] = ReadingResult(
            state="review" if reason else "ready",
            operation=operation,
            rule=table.processor_version,
            rendition_no=table.rendition_no,
            sha256=table.sha256,
            reason=reason,
            missing=missing,
        )
    return result


async def _missing(
    db: AsyncSession, item: Item, version: Version, kind: Kind
) -> ReadingResult:
    row = (
        await db.execute(
            text("""
        SELECT a.operation,r.rendition_no AS returned FROM reading_attempt a
        LEFT JOIN reading_return b ON b.source=a.operation
        LEFT JOIN user_data_rendition r ON r.id=a.rendition_id
          AND b.operation IS NOT NULL AND r.version_id=a.version_id
          AND r.kind=a.kind AND r.processor_version=a.rule
        WHERE a.version_id=:v AND a.kind=:k ORDER BY a.sequence DESC LIMIT 1
    """),
            dict(v=version.id, k=kind),
        )
    ).one_or_none()
    if row:
        operation: UUID = row.operation
        latest = await reading_orders.progress(db, operation, version=None)
        if row.returned and latest.status != "withdrawn":
            return ReadingResult(
                state="review",
                reason="source",
                operation=operation,
                rule=latest.rule,
                rendition_no=row.returned,
            )
        return ReadingResult(
            state=latest.status
            if latest.status in ("withdrawn", "failed")
            else "checking",
            operation=operation,
            rule=latest.rule,
        )
    if await reading_orders.blocked(db, version, kind):
        return ReadingResult(state="checking")
    rule = processing_rules(version.media_type).get(kind)
    if not rule:
        return ReadingResult(state="unsupported")
    if item.content_origin == "collected" and not await db.scalar(
        text("""
        SELECT id FROM user_data_use WHERE subject=:subject AND item_id=:item
        AND version_no=:version AND use=:ref AND withdrawn_at IS NULL FOR SHARE
    """),
        dict(
            subject=item.owner_subject,
            item=item.id,
            version=version.version_no,
            ref=processing_use(str(version.id)),
        ),
    ):
        return ReadingResult(state="withdrawn")
    return ReadingResult(state="missing", rule=rule)
