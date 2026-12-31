"""Per-reading authorization and settlement, in the version's transaction."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.processing_order import (
    ProcessingOrder,
    ProcessingProgress,
    processing_rules,
)
from app.domain.reading_orders import ProcessingChoice, ProcessingItem
from app.domain.user_data import conflict, not_found, refused
from app.domain.user_library import ContentVersion, Rendition, Use, processing_use
from app.domain.user_runs import RunGrant, denied
from app.infrastructure.models.user_data import (
    UserDataItem,
    UserDataRendition,
    UserDataVersion,
)

_INSERT = text("""
    INSERT INTO reading_attempt(operation,version_id,basis,kind,rule,quote,created_at)
    VALUES (:operation,:version,:basis,:kind,:rule,:quote,:now)
    ON CONFLICT DO NOTHING RETURNING operation
""")


async def enqueue_upload(db: AsyncSession, version: ContentVersion, basis: Use) -> None:
    """Upload checkbox covers only the free text and page extractions."""
    if basis.use != processing_use(version.id):
        return
    await db.flush()
    rules = processing_rules(version.media_type)
    if not rules:
        raise refused("processing_unavailable", "no reading is offered for this format")
    for kind, rule in rules.items():
        if kind != "table":
            await db.execute(
                _INSERT,
                dict(
                    operation=uuid4(),
                    version=UUID(version.id),
                    basis=UUID(basis.id),
                    kind=kind,
                    rule=rule,
                    quote="upload",
                    now=basis.created_at,
                ),
            )


async def pending(db: AsyncSession, limit: int) -> list[ProcessingOrder]:
    rows = await db.execute(
        text("""
        SELECT i.owner_subject AS owner, v.item_id::text AS material_id,
               v.version_no, a.operation, a.kind, a.rule
          FROM reading_attempt a JOIN user_data_use u ON u.id=a.basis
          JOIN user_data_version v ON v.id=a.version_id
          JOIN user_data_item i ON i.id=v.item_id
         WHERE a.grant_id IS NULL AND a.withdrawn_at IS NULL AND u.withdrawn_at IS NULL
           AND i.content_origin='upload' AND i.owner_subject=u.subject
           AND u.item_id=v.item_id AND u.version_no=v.version_no
           AND i.deleted_at IS NULL AND i.disabled_at IS NULL AND i.purged_at IS NULL
         ORDER BY a.created_at,a.operation LIMIT :n
    """),
        {"n": limit},
    )
    return [ProcessingOrder.model_validate(row) for row in rows.mappings()]


async def preview(
    db: AsyncSession, owner: str, version: ContentVersion
) -> list[ProcessingItem]:
    rows = await db.execute(
        text("""
       SELECT DISTINCT ON (r.kind) r.kind,r.id,r.detail,r.rendition_no,r.status,
              r.created_at,r.processor_version
         FROM user_data_rendition r WHERE r.version_id=:v AND r.processor='knowfeed'
        ORDER BY r.kind,r.rendition_no DESC
    """),
        {"v": UUID(version.id)},
    )
    receipts = {r.kind: r for r in rows}
    rows = await db.execute(
        text("""
       SELECT DISTINCT ON (a.kind) a.*,u.withdrawn_at AS revoked
         FROM reading_attempt a JOIN user_data_use u ON u.id=a.basis
        WHERE a.version_id=:v
        ORDER BY a.kind, a.sequence DESC
    """),
        {"v": UUID(version.id)},
    )
    attempts = {r.kind: r for r in rows}
    source = (
        await db.execute(
            text("""
       SELECT id,scope FROM user_data_use WHERE subject=:owner AND item_id=:i
          AND use=:use AND withdrawn_at IS NULL FOR UPDATE
    """),
            dict(
                owner=owner, i=UUID(version.material_id), use=processing_use(version.id)
            ),
        )
    ).first()
    result = []
    for kind, rule in processing_rules(version.media_type).items():
        r, a = receipts.get(kind), attempts.get(kind)
        item = ProcessingItem(kind=kind, rule=rule, status="available")
        if a:
            item.operation = a.operation
            item.updated_at = a.withdrawn_at or a.revoked or a.created_at
        if a and not a.rendition_id:
            item.rule = a.rule
            item.can_withdraw = not (a.withdrawn_at or a.revoked)
            item.status = (
                ("unconfirmed" if a.grant_id else "queued")
                if item.can_withdraw
                else "withdrawn"
            )
        elif r:
            item.rendition_no = r.rendition_no
            item.updated_at = r.created_at
            item.rule = r.processor_version
            if r.status == "ready":
                item.status = "ready"
            elif (
                r.status == "failed"
                and source
                and a
                and a.rendition_id == r.id
                and a.basis == source.id
                and a.rule == rule
            ):
                item.status = "failed"
                item.reason = str(r.detail.get("reason", ""))[:500]
            else:
                item.status = "unconfirmed"
        elif source and not (source.scope or {}).get("by_reading"):
            item.status = "unconfirmed"
        if item.status in ("available", "failed"):
            item.fee_minor = 0
            item.quote = sha256(
                (
                    f"{owner}:{version.id}:{kind}:{rule}:0:"
                    f"{source.id if source else '-'}:{r.id if r else '-'}"
                ).encode()
            ).hexdigest()
        result.append(item)
    return result


async def lock_version(db: AsyncSession, owner: str, version: ContentVersion) -> None:
    item = await db.get(UserDataItem, UUID(version.material_id), with_for_update=True)
    if (
        not item
        or item.owner_subject != owner
        or item.deleted_at
        or item.purged_at
        or item.disabled_at
        or item.content_origin != "upload"
    ):
        raise not_found()
    await db.get(UserDataVersion, UUID(version.id), with_for_update=True)


async def consent(
    db: AsyncSession,
    version: ContentVersion,
    request: ProcessingChoice,
    source: Use,
    ensure_use: Callable[[AsyncSession, Use], Awaitable[Use]],
) -> ProcessingItem:
    values = dict(
        operation=request.operation,
        version=UUID(version.id),
        basis=UUID(source.id),
        kind=request.kind,
        quote=request.quote,
        now=source.created_at,
    )
    rule = processing_rules(version.media_type).get(request.kind)
    current = next(
        (
            i
            for i in await preview(db, source.subject, version)
            if i.kind == request.kind
        ),
        None,
    )
    if not current or not rule:
        raise refused("processing_unavailable", "this reading is unavailable")
    if await db.scalar(
        text("""
        SELECT 1 FROM reading_attempt WHERE operation=:operation
          AND version_id=:version AND kind=:kind AND quote=:quote
    """),
        values,
    ):
        return await receipt(db, version, request.operation)
    if current.quote != request.quote:
        raise conflict("processing_changed", "review the current processing item")
    basis = await ensure_use(db, source)
    await db.flush()
    values["basis"] = UUID(basis.id)
    if not await db.scalar(_INSERT, {**values, "rule": rule}):
        raise conflict("processing_changed", "check the original attempt")
    return ProcessingItem(
        kind=request.kind,
        rule=rule,
        status="queued",
        can_withdraw=True,
        operation=request.operation,
        updated_at=source.created_at,
    )


async def progress(
    db: AsyncSession, operation: UUID, version: ContentVersion | None = None
) -> ProcessingProgress:
    row = (
        (
            await db.execute(
                text("""
        SELECT u.subject AS owner,v.item_id::text AS material_id,v.version_no,
          a.operation,a.kind,a.rule,
          CASE WHEN r.status IN ('ready','failed') THEN r.status
               WHEN a.withdrawn_at IS NOT NULL OR u.withdrawn_at IS NOT NULL
                    THEN 'withdrawn'
               WHEN a.grant_id IS NULL THEN 'queued' ELSE 'unconfirmed' END AS status
        FROM reading_attempt a JOIN user_data_version v ON v.id=a.version_id
        JOIN user_data_use u ON u.id=a.basis
        LEFT JOIN user_data_rendition r ON r.id=a.rendition_id
        WHERE a.operation=:op AND (CAST(:v AS uuid) IS NULL OR v.id=:v)
    """),
                dict(op=operation, v=UUID(version.id) if version else None),
            )
        )
        .mappings()
        .first()
    )
    if not row:
        raise not_found("attempt")
    return ProcessingProgress.model_validate(row)


async def receipt(
    db: AsyncSession, version: ContentVersion, operation: UUID
) -> ProcessingItem:
    info = await progress(db, operation, version)
    row = (
        await db.execute(
            text("""
        SELECT COALESCE(r.created_at,a.withdrawn_at,a.created_at) AS updated_at,
               r.rendition_no, r.detail->>'reason' AS reason
          FROM reading_attempt a LEFT JOIN user_data_rendition r ON r.id=a.rendition_id
         WHERE a.operation=:op
    """),
            dict(op=operation),
        )
    ).one()
    return ProcessingItem(
        kind=info.kind,
        rule=info.rule,
        operation=operation,
        status=info.status,
        can_withdraw=info.status in ("queued", "unconfirmed"),
        updated_at=row.updated_at,
        rendition_no=row.rendition_no,
        reason=row.reason,
    )


async def withdraw(
    db: AsyncSession, version: ContentVersion, operation: UUID, at: datetime
) -> ProcessingItem:
    row = (
        await db.execute(
            text("""
        UPDATE reading_attempt SET withdrawn_at=COALESCE(withdrawn_at,:at)
        WHERE operation=:op AND version_id=:v AND rendition_id IS NULL
        RETURNING grant_id
    """),
            dict(at=at, op=operation, v=UUID(version.id)),
        )
    ).first()
    if row and row.grant_id:
        await db.execute(
            text("""
            UPDATE user_data_run_grant
               SET revoked_at=:at,revoke_reason='processing_withdrawn'
             WHERE id=:g AND revoked_at IS NULL
        """),
            dict(at=at, g=row.grant_id),
        )
    return await receipt(db, version, operation)


async def claim(
    db: AsyncSession, grant: RunGrant, order: ProcessingOrder | None
) -> None:
    item = grant.items[0]
    material = await db.get(UserDataItem, UUID(item.material_id), with_for_update=True)
    if (
        not material
        or material.deleted_at
        or material.disabled_at
        or material.purged_at
    ):
        raise not_found()
    if material.content_origin != "upload":
        if order is not None or material.content_origin not in (
            "collected",
            "disclosure",
        ):
            raise denied("outside_consent", "not an upload attempt")
        return
    if not order:
        raise refused("processing_order_required", "claim the selected reading")
    row = (
        await db.execute(
            text("""
        SELECT a.kind,a.rule,v.media_type FROM reading_attempt a
          JOIN user_data_version v ON v.id=a.version_id
          JOIN user_data_use u ON u.id=a.basis
         WHERE a.operation=:op AND a.grant_id IS NULL AND a.withdrawn_at IS NULL
           AND v.item_id=:item AND v.version_no=:n
           AND u.withdrawn_at IS NULL AND u.subject=:owner AND u.use=:ref
           AND u.item_id=v.item_id AND u.version_no=v.version_no FOR UPDATE OF a,u
    """),
            dict(
                op=order.operation,
                item=material.id,
                n=item.version_no,
                owner=grant.beneficiary,
                ref=item.basis_ref,
            ),
        )
    ).first()
    if (
        not row
        or (order.owner, order.material_id, order.version_no, order.kind, order.rule)
        != (grant.beneficiary, item.material_id, item.version_no, row.kind, row.rule)
        or processing_rules(row.media_type).get(order.kind) != row.rule
    ):
        raise conflict("processing_changed", "check the original attempt")
    await db.execute(
        text("UPDATE reading_attempt SET grant_id=:g WHERE operation=:op"),
        dict(g=UUID(grant.id), op=order.operation),
    )


async def require_live(
    db: AsyncSession,
    grant_id: UUID,
    version_id: UUID,
    at: datetime,
    rendition: Rendition | None = None,
) -> UserDataRendition | None:
    await db.execute(
        text("""
        SELECT i.id FROM user_data_item i JOIN user_data_version v ON v.item_id=i.id
        WHERE v.id=:v FOR UPDATE OF i
    """),
        dict(v=version_id),
    )
    row = (
        await db.execute(
            text("""
        SELECT i.content_origin,g.beneficiary,g.revoked_at,g.expires_at,x.basis_ref
          FROM user_data_run_grant g JOIN user_data_run_grant_item x ON x.grant_id=g.id
          JOIN user_data_item i ON i.id=x.item_id JOIN user_data_version v
            ON v.item_id=i.id AND v.version_no=x.version_no
         WHERE g.id=:g AND g.process='processing' AND v.id=:v
          AND i.deleted_at IS NULL AND i.disabled_at IS NULL AND i.purged_at IS NULL
         FOR UPDATE OF g
    """),
            dict(g=grant_id, v=version_id),
        )
    ).first()
    if not row or row.revoked_at or row.expires_at <= at:
        raise denied("grant_inactive", "processing grant is no longer active")
    if row.content_origin == "disclosure":
        return
    if row.content_origin == "collected":
        if not await db.scalar(
            text("""
            SELECT 1 FROM user_data_use WHERE subject=:s AND use=:ref
              AND withdrawn_at IS NULL FOR SHARE
        """),
            dict(s=row.beneficiary, ref=row.basis_ref),
        ):
            raise denied("grant_inactive", "processing consent was withdrawn")
        return
    a = (
        await db.execute(
            text("""
        SELECT a.kind,a.rule,a.rendition_id FROM reading_attempt a
          JOIN user_data_use u ON u.id=a.basis WHERE a.grant_id=:g AND a.version_id=:v
           AND a.withdrawn_at IS NULL AND u.withdrawn_at IS NULL FOR UPDATE OF a,u
    """),
            dict(g=grant_id, v=version_id),
        )
    ).first()
    if not a or (a.rendition_id and not rendition):
        raise denied("grant_inactive", "check the original processing attempt")
    if rendition:
        if (a.kind, a.rule) != (rendition.kind, rendition.processor_version):
            raise denied("outside_consent", "this reading or rule was not authorized")
        if a.rendition_id:
            saved = await db.get(UserDataRendition, a.rendition_id)
            if not saved or (saved.sha256, saved.status, saved.detail) != (
                rendition.sha256,
                rendition.status,
                rendition.detail,
            ):
                raise conflict(
                    "processing_changed", "a different result was already recorded"
                )
            return saved
    return None
