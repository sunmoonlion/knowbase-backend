"""Per-reading authorization and settlement, in the version's transaction."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.processing_order import (
    FACTS_VERSION,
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
from app.infrastructure.repositories.restrictions import require_allowed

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
               v.version_no, a.operation, a.kind, a.rule, h.handoff
          FROM reading_attempt a
          JOIN user_data_version v ON v.id=a.version_id
          JOIN user_data_item i ON i.id=v.item_id
          LEFT JOIN user_data_use u ON u.id=a.basis
          LEFT JOIN knowledge_arrival h ON h.id=a.arrival
         WHERE a.grant_id IS NULL AND a.withdrawn_at IS NULL
           AND NOT EXISTS(SELECT FROM edition_limit l WHERE l.edition=v.id
             AND ((l.facet='reading' AND l.value=a.kind)
              OR (l.facet='purpose' AND l.value='processing')))
           AND (a.kind <> 'table' OR a.rule = :table_rule)
           AND ((i.content_origin='upload' AND a.arrival IS NULL)
             OR (a.review IS NOT NULL AND i.content_origin IN ('disclosure','collected')
              AND h.owner=i.owner_subject AND h.version_id=v.id AND h.sha256=v.sha256
              AND h.decision <> 'review'))
           AND ((i.content_origin='disclosure' AND a.basis IS NULL)
             OR (u.subject=i.owner_subject AND u.item_id=v.item_id
              AND u.version_no=v.version_no AND u.withdrawn_at IS NULL))
           AND i.deleted_at IS NULL AND i.disabled_at IS NULL AND i.purged_at IS NULL
         ORDER BY a.created_at,a.operation LIMIT :n
    """),
        {"n": limit, "table_rule": FACTS_VERSION},
    )
    return [ProcessingOrder.model_validate(row) for row in rows.mappings()]


async def preview(
    db: AsyncSession, owner: str, version: ContentVersion, *, personal: bool = True
) -> list[ProcessingItem]:
    rows = await db.execute(
        text("""
       SELECT r.kind,r.id,r.detail,r.rendition_no,r.status,r.created_at,
              r.processor_version
         FROM approved_reading p JOIN user_data_rendition r ON r.id=p.rendition_id
        WHERE p.version_id=:v AND p.current AND r.status='ready'
    """),
        {"v": UUID(version.id)},
    )
    receipts = {r.kind: r for r in rows}
    rows = await db.execute(
        text("""
       SELECT DISTINCT ON (a.kind) a.*,u.withdrawn_at AS revoked,
              r.id,r.detail,r.rendition_no,r.status,r.processor_version,
              r.created_at AS recorded,
              EXISTS(SELECT FROM reading_return b WHERE b.source=a.operation
                     AND b.reply IS NULL) AS returned
         FROM reading_attempt a JOIN user_data_use u ON u.id=a.basis
         LEFT JOIN user_data_rendition r ON r.id=a.rendition_id
           AND r.version_id=a.version_id AND r.kind=a.kind
           AND r.processor_version=a.rule
        WHERE a.version_id=:v
        ORDER BY a.kind, a.sequence DESC
    """),
        {"v": UUID(version.id)},
    )
    attempts = {r.kind: r for r in rows}
    unresolved = set(
        await db.scalars(
            text("""
        SELECT DISTINCT r.kind FROM user_data_rendition r
        WHERE r.version_id=:v AND NOT EXISTS(
            SELECT FROM reading_attempt a WHERE a.rendition_id=r.id
            AND a.version_id=r.version_id AND a.kind=r.kind
            AND a.rule=r.processor_version)
    """),
            {"v": UUID(version.id)},
        )
    )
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
    limits = set(
        (
            await db.execute(
                text("""
      SELECT facet,value FROM edition_limit WHERE edition=:v
    """),
                dict(v=UUID(version.id)),
            )
        ).tuples()
    )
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
                ("unconfirmed" if a.grant_id or a.rule != rule else "queued")
                if item.can_withdraw
                else "withdrawn"
            )
        elif a and a.returned:
            item.status = "unconfirmed"
            item.reason = "source_return"
        elif r:
            item.rendition_no = r.rendition_no
            item.updated_at = r.created_at
            item.rule = r.processor_version
            item.status = "ready"
        elif (
            a
            and a.status == "failed"
            and a.kind not in unresolved
            and source
            and a.basis == source.id
            and a.rule == rule
        ):
            item.rendition_no = a.rendition_no
            item.updated_at = a.recorded
            item.status = "failed"
            item.reason = str(a.detail.get("reason", ""))[:500]
        elif (
            a
            or kind in unresolved
            or (source and not (source.scope or {}).get("by_reading"))
        ):
            item.status = "unconfirmed"
        if ("reading", kind) in limits or (
            ("purpose", "processing") in limits and item.status != "ready"
        ):
            item.status = "restricted"
            item.reason = None
            item.rendition_no = None
            item.can_withdraw = False
        if not personal and item.status == "available":
            continue
        if personal and item.status in ("available", "failed"):
            item.fee_minor = 0
            item.quote = sha256(
                (
                    f"{owner}:{version.id}:{kind}:{rule}:0:"
                    f"{source.id if source else '-'}:{a.rendition_id if a else '-'}"
                ).encode()
            ).hexdigest()
        result.append(item)
    return result


async def lock_version(db: AsyncSession, owner: str, version: ContentVersion) -> str:
    item = await db.get(UserDataItem, UUID(version.material_id), with_for_update=True)
    if (
        not item
        or item.owner_subject != owner
        or item.deleted_at
        or item.purged_at
        or item.disabled_at
        or item.content_origin not in ("upload", "collected")
    ):
        raise not_found()
    await db.get(UserDataVersion, UUID(version.id), with_for_update=True)
    return item.content_origin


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
    await require_allowed(db, UUID(version.id), kind=request.kind, purpose="processing")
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
        SELECT i.owner_subject AS owner,v.item_id::text AS material_id,
          v.version_no,h.handoff,
          a.operation,a.kind,a.rule,
          CASE WHEN r.status IN ('ready','failed') THEN r.status
               WHEN a.withdrawn_at IS NOT NULL OR u.withdrawn_at IS NOT NULL
                    OR (g.revoked_at IS NOT NULL
                        AND g.revoke_reason IS DISTINCT FROM 'released')
                    OR i.disabled_at IS NOT NULL OR i.purged_at IS NOT NULL
                    OR i.deleted_at IS NOT NULL
                    THEN 'withdrawn'
               WHEN a.kind='table' AND a.rule<>:table_rule THEN 'unconfirmed'
               WHEN a.grant_id IS NULL THEN 'queued' ELSE 'unconfirmed' END AS status
        FROM reading_attempt a JOIN user_data_version v ON v.id=a.version_id
        JOIN user_data_item i ON i.id=v.item_id
        LEFT JOIN user_data_use u ON u.id=a.basis
        LEFT JOIN knowledge_arrival h ON h.id=a.arrival
        LEFT JOIN user_data_run_grant g ON g.id=a.grant_id
        LEFT JOIN user_data_rendition r ON r.id=a.rendition_id
        WHERE a.operation=:op AND (CAST(:v AS uuid) IS NULL OR v.id=:v)
    """),
                dict(
                    op=operation,
                    v=UUID(version.id) if version else None,
                    table_rule=FACTS_VERSION,
                ),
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
    await withdraw_attempt(db, UUID(version.id), operation, at)
    return await receipt(db, version, operation)


async def withdraw_delivery(
    db: AsyncSession, order: ProcessingOrder, at: datetime
) -> ProcessingProgress:
    # The service can cancel its own supplied reading only, never an upload.
    info = await progress(db, order.operation)
    if (
        order.handoff is None
        or info.model_dump(exclude={"status"}) != order.model_dump()
    ):
        raise not_found("attempt")
    vid = await db.scalar(
        text("""
        SELECT v.id FROM user_data_version v JOIN user_data_item i ON i.id=v.item_id
         WHERE i.id=:i AND v.version_no=:n AND i.owner_subject=:s FOR UPDATE OF i
    """),
        dict(i=UUID(order.material_id), n=order.version_no, s=order.owner),
    )
    if not vid:
        raise not_found("attempt")
    await withdraw_attempt(db, vid, order.operation, at)
    return await progress(db, order.operation)


async def withdraw_attempt(
    db: AsyncSession, vid: UUID, operation: UUID, at: datetime
) -> None:
    row = (
        await db.execute(
            text("""
        UPDATE reading_attempt SET withdrawn_at=COALESCE(withdrawn_at,:at)
        WHERE operation=:op AND version_id=:v AND rendition_id IS NULL
        RETURNING grant_id
    """),
            dict(at=at, op=operation, v=vid),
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


async def blocked(db: AsyncSession, version: UserDataVersion, kind: str) -> bool:
    return bool(
        await db.scalar(
            text("""
        SELECT EXISTS (
            SELECT FROM edition_limit l JOIN user_data_version v ON v.id=l.edition
             WHERE v.item_id=:i AND v.version_no=:n
               AND ((l.facet='reading' AND l.value=:kind)
                 OR (l.facet='purpose' AND l.value='processing'))
        ) OR EXISTS (
            SELECT FROM user_data_run_grant_item x
            JOIN user_data_run_grant g ON g.id=x.grant_id
            WHERE x.item_id=:i AND x.version_no=:n AND g.process='processing'
              AND NOT EXISTS (SELECT FROM reading_attempt a WHERE a.grant_id=g.id)
        ) OR EXISTS (
            SELECT FROM user_data_rendition r WHERE r.version_id=:v
              AND r.kind=:kind AND r.status IN ('ready','pending')
        )
    """),
            dict(i=version.item_id, n=version.version_no, v=version.id, kind=kind),
        )
    )


async def _record_arrival(
    db: AsyncSession,
    grant: RunGrant,
    order: ProcessingOrder,
    material: UserDataItem,
    version: UserDataVersion,
) -> None:
    # A service identity alone cannot place an order. The handoff must have
    # delivered this exact copy. Never turn legacy, unobserved work into a retry.
    arrival = await db.scalar(
        text("""
        SELECT id FROM knowledge_arrival WHERE handoff=:handoff AND owner=:owner
          AND version_id=:v AND decision <> 'review' AND sha256=:sha FOR SHARE
    """),
        dict(
            handoff=order.handoff, owner=order.owner, v=version.id, sha=version.sha256
        ),
    )
    if not arrival:
        raise denied("outside_consent", "check the delivery receipt")
    # A reviewer may queue a new operation only on a proven failure. A handoff
    # on its own never authorizes a second order.
    if await db.scalar(
        text("""
        SELECT 1 FROM reading_attempt
         WHERE operation=:op AND arrival=:arrival AND review IS NOT NULL
           AND version_id=:v AND kind=:kind AND rule=:rule
    """),
        dict(
            op=order.operation,
            arrival=arrival,
            v=version.id,
            kind=order.kind,
            rule=order.rule,
        ),
    ):
        return
    basis = None
    if material.content_origin == "collected":
        basis = await db.scalar(
            text("""
            SELECT id FROM user_data_use WHERE subject=:owner AND item_id=:i
             AND version_no=:n AND use=:ref
          AND withdrawn_at IS NULL FOR SHARE
        """),
            dict(
                owner=order.owner,
                i=version.item_id,
                n=order.version_no,
                ref=grant.items[0].basis_ref,
            ),
        )
        if not basis:
            raise denied("grant_inactive", "processing consent was withdrawn")
    if await blocked(db, version, order.kind) or not await db.scalar(
        text("""
        INSERT INTO reading_attempt
            (operation,version_id,basis,arrival,kind,rule,quote,created_at)
        VALUES (:op,:v,:basis,:arrival,:kind,:rule,'delivery',:at)
        ON CONFLICT DO NOTHING RETURNING operation
    """),
        dict(
            op=order.operation,
            v=version.id,
            basis=basis,
            arrival=arrival,
            kind=order.kind,
            rule=order.rule,
            at=grant.issued_at,
        ),
    ):
        raise conflict("processing_changed", "check the original reading")


async def claim(db: AsyncSession, grant: RunGrant, order: ProcessingOrder) -> None:
    item = grant.items[0]
    material = await db.get(UserDataItem, UUID(item.material_id), with_for_update=True)
    if (
        not material
        or material.deleted_at
        or material.disabled_at
        or material.purged_at
    ):
        raise not_found()
    version = await db.scalar(
        select(UserDataVersion)
        .where(
            UserDataVersion.item_id == material.id,
            UserDataVersion.version_no == item.version_no,
        )
        .with_for_update()
    )
    if (
        not version
        or order.owner != material.owner_subject
        or (order.owner, order.material_id, order.version_no)
        != (grant.beneficiary, item.material_id, item.version_no)
        or processing_rules(version.media_type).get(order.kind) != order.rule
    ):
        raise conflict("processing_changed", "check version, reading and rule")
    if material.content_origin in ("collected", "disclosure") and order.handoff:
        await _record_arrival(db, grant, order, material, version)
    elif material.content_origin != "upload" or order.handoff is not None:
        raise denied("outside_consent", "check the source of this reading")
    # One transition for all three sources, under the version and authority locks.
    row = (
        await db.execute(
            text("""
        SELECT a.basis, a.arrival FROM reading_attempt a
         WHERE a.operation=:op AND a.version_id=:v AND a.kind=:kind AND a.rule=:rule
           AND a.grant_id IS NULL AND a.withdrawn_at IS NULL FOR UPDATE
    """),
            dict(op=order.operation, v=version.id, kind=order.kind, rule=order.rule),
        )
    ).first()
    if not row or bool(row.arrival) != bool(order.handoff):
        raise conflict("processing_changed", "check the original attempt")
    if row.basis and not await db.scalar(
        text("""
        SELECT id FROM user_data_use WHERE id=:id AND subject=:owner
          AND item_id=:i AND version_no=:n AND use=:ref
          AND withdrawn_at IS NULL FOR SHARE
    """),
        dict(
            id=row.basis,
            owner=order.owner,
            i=version.item_id,
            n=order.version_no,
            ref=item.basis_ref,
        ),
    ):
        raise denied("grant_inactive", "processing consent was withdrawn")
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
         WHERE g.id=:g AND g.process='processing' AND v.id=:v AND x.revoked_at IS NULL
          AND i.deleted_at IS NULL AND i.disabled_at IS NULL AND i.purged_at IS NULL
         FOR UPDATE OF g
    """),
            dict(g=grant_id, v=version_id),
        )
    ).first()
    if not row or row.revoked_at or row.expires_at <= at:
        raise denied("grant_inactive", "processing grant is no longer active")
    a = (
        await db.execute(
            text("""
        SELECT a.kind,a.rule,a.rendition_id,a.basis,a.arrival FROM reading_attempt a
         WHERE a.grant_id=:g AND a.version_id=:v AND a.withdrawn_at IS NULL
         FOR UPDATE
    """),
            dict(g=grant_id, v=version_id),
        )
    ).first()
    if a:
        await require_allowed(db, version_id, kind=a.kind, purpose="processing")
    if (
        a
        and a.basis
        and not await db.scalar(
            text("""
        SELECT id FROM user_data_use WHERE id=:basis AND subject=:s
          AND use=:ref
          AND withdrawn_at IS NULL FOR SHARE
    """),
            dict(basis=a.basis, s=row.beneficiary, ref=row.basis_ref),
        )
    ):
        raise denied("grant_inactive", "processing consent was withdrawn")
    if (
        a
        and a.arrival
        and not await db.scalar(
            text("""
        SELECT id FROM knowledge_arrival WHERE id=:id AND owner=:s
          AND version_id=:v AND decision <> 'review' FOR SHARE
    """),
            dict(id=a.arrival, s=row.beneficiary, v=version_id),
        )
    ):
        raise denied("grant_inactive", "the delivery is no longer active")
    if not a or (a.rendition_id and not rendition):
        raise denied("grant_inactive", "check the original processing attempt")
    if rendition:
        if (a.kind == "table" and a.rule != FACTS_VERSION) or (a.kind, a.rule) != (
            rendition.kind,
            rendition.processor_version,
        ):
            raise denied("outside_consent", "this reading or rule was not authorized")
        if a.rendition_id:
            saved = await db.get(UserDataRendition, a.rendition_id)
            # 只比对原交件。新发布的映射或质检不能改写首次回执。
            same = saved is not None and saved.status == rendition.status
            if saved and saved.kind == "table" and saved.status == "ready":
                source = rendition.detail.get("source_digest")
                same = (
                    same
                    and bool(source)
                    and source == saved.detail.get("source_digest")
                )
            elif saved:
                same = (
                    same
                    and saved.sha256 == rendition.sha256
                    and saved.detail == rendition.detail
                )
            if not same:
                raise conflict(
                    "processing_changed", "a different result was already recorded"
                )
            return saved
    return None
