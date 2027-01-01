"""Read and control a published batch without replaying a delivery or a disclosure."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.domain.security import Principal
from app.domain.semantic_catalog import fingerprint
from app.domain.standard_policy import revision
from app.domain.standard_release import (
    Calculation,
    Control,
    ControlReceipt,
    Progress,
    Publications,
    Release,
    Summary,
)
from app.domain.standard_trial import Draft
from app.domain.user_data import conflict
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.repositories import standard_meanings
from app.infrastructure.repositories import standard_rollback as rollback
from app.infrastructure.repositories import standard_work as work
from app.infrastructure.repositories.standard_batches import CALCULATE, request_batch
from app.infrastructure.repositories.standard_reviews import (
    verify_current,
    verify_parties,
)
from app.infrastructure.repositories.statement_tables import lock_policy

TOTALS = """
    SELECT p.operation AS publication,w.receipt->>'revision' AS revision,
        COALESCE(p.last_control,p.operation) AS last,p.paused,p.reversed_by,
        count(*) FILTER (WHERE r.state='pending') AS pending,
        count(*) FILTER (WHERE r.state='sent') AS sent,
        count(*) FILTER (WHERE r.state='applied') AS applied,
        count(*) FILTER (WHERE r.state='failed') AS failed,
        count(*) FILTER (WHERE r.state='superseded') AS superseded
    FROM standard_publication p JOIN standard_work w ON w.operation=p.operation
    JOIN standard_revision_log l ON l.operation=p.operation
    JOIN standard_recalculation r ON r.publication=p.operation
"""


async def publications(db: AsyncSession, actor: Principal, offset: int) -> Publications:
    granted = (await work.authority(db, actor)).can_publish
    rows = (
        (
            await db.execute(
                text(
                    TOTALS
                    + """
        GROUP BY p.operation,w.operation,l.serial
        ORDER BY l.serial DESC LIMIT 21 OFFSET :offset
    """
                ),
                dict(offset=offset),
            )
        )
        .mappings()
        .all()
    )
    return Publications(
        items=[Summary(**r, can_control=granted) for r in rows[:20]],
        more=len(rows) > 20,
    )


async def summary(db: AsyncSession, actor: Principal, publication: UUID) -> Summary:
    granted = (await work.authority(db, actor)).can_publish
    row = (
        (
            await db.execute(
                text(
                    TOTALS
                    + """
        WHERE p.operation=:op GROUP BY p.operation,w.operation
    """
                ),
                dict(op=publication),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        raise NotFoundError()
    return Summary(**row, can_control=granted)


# Keep the attempt number for investigation even when the original can no longer
# be inspected. A missing delivery receipt is never evidence of failure.
TASKS = """
    SELECT r.id,r.reading,r.state,r.message AS attempt,r.reason,
        i.id AS material,i.subject_code AS subject,i.name,
        CASE WHEN i.id IS NOT NULL THEN v.version_no END AS version,
        CASE WHEN i.id IS NOT NULL THEN prior.rendition_no END AS edition,
        CASE WHEN i.id IS NOT NULL THEN revised.rendition_no END AS result,
        (r.state='failed' AND i.id IS NOT NULL AND a.current IS TRUE
         AND EXISTS(SELECT 1 FROM inbox_message m WHERE m.message_id=r.message
                    AND m.consumer=:consumer)) AS can_retry
    FROM standard_recalculation r
    LEFT JOIN user_data_version v ON v.id=r.version_id
    LEFT JOIN user_data_item i ON i.id=v.item_id AND i.content_origin='disclosure'
       AND i.owner_subject=:owner AND i.deleted_at IS NULL AND i.purged_at IS NULL
       AND i.disabled_at IS NULL
    LEFT JOIN user_data_rendition prior ON prior.id=r.prior
    LEFT JOIN user_data_rendition revised ON revised.id=r.result
    LEFT JOIN approved_reading a ON a.rendition_id=r.prior
    WHERE r.publication=:op
"""


async def published_draft(db: AsyncSession, publication: UUID) -> Draft:
    data = await db.scalar(
        text("""
        SELECT w.receipt FROM standard_publication p JOIN standard_work w
        ON w.operation=p.change WHERE p.operation=:op
    """),
        dict(op=publication),
    )
    if not data:
        raise NotFoundError()
    return Draft.model_validate(data)


async def progress(
    db: AsyncSession, actor: Principal, publication: UUID, offset: int
) -> Progress:
    # Match the displayed counters and items, including under concurrent dispatch.
    await work.authority(db, actor)
    # Readers and workers both take the source before the batch row.
    change = await published_draft(db, publication)
    try:
        await work.source(db, actor, change.row)
    except NotFoundError:
        change = None
    await db.execute(
        text("""
        SELECT operation FROM standard_publication WHERE operation=:op FOR SHARE
    """),
        dict(op=publication),
    )
    current = await summary(db, actor, publication)
    rows = (
        (
            await db.execute(
                text(
                    TASKS
                    + """
        ORDER BY r.id LIMIT 21 OFFSET :offset
    """
                ),
                dict(
                    offset=offset,
                    op=publication,
                    owner=PUBLIC_OWNER,
                    consumer=CALCULATE,
                ),
            )
        )
        .mappings()
        .all()
    )
    items = [Calculation.model_validate(r) for r in rows[:20]]
    available = bool(
        change
        and not current.reversed_by
        and standard_meanings.valid(
            await standard_meanings.active(db), change.rule, change.meaning
        )
    )
    if not available or current.paused or not current.can_control:
        items = [r.model_copy(update=dict(can_retry=False)) for r in items]
    return Progress(
        **current.model_dump(),
        items=items,
        more=len(rows) > 20,
        rule=change.rule if change else None,
        meaning=change.meaning if change else None,
        available=available,
        row=change.row if change else None,
    )


async def preview(
    db: AsyncSession, actor: Principal, publication: UUID, offset: int
) -> rollback.Rollback:
    await lock_policy(db)
    now = await summary(db, actor, publication)
    if not now.can_control:
        raise ForbiddenError()
    return (await rollback.inspect(db, now, offset)).preview


async def validate(
    db: AsyncSession, actor: Principal, cmd: Control
) -> tuple[Release, str | None]:
    current = await summary(db, actor, cmd.publication)
    if not current.can_control:
        raise ForbiddenError()
    failed_reason = None
    if current.reversed_by or current.last != cmd.expected:
        raise conflict("standard_changed", "The batch has changed")
    if cmd.action in ("resume", "retry"):
        await standard_meanings.verify(db, await published_draft(db, cmd.publication))
    if cmd.action == "retry":
        row = (
            await db.execute(
                text(TASKS + " AND r.message=:failure"),
                dict(
                    op=cmd.publication,
                    owner=PUBLIC_OWNER,
                    consumer=CALCULATE,
                    failure=cmd.failure,
                ),
            )
        ).one_or_none()
        if not row or not row.can_retry or current.paused:
            raise conflict("standard_retry", "Only an observed failure may be retried")
        failed_reason = row.reason
    elif cmd.action != "rollback" and (
        current.paused != (cmd.action == "resume") or not current.pending
    ):
        raise conflict("standard_changed", "Check the remaining unsent work")
    data = await db.scalar(
        text("SELECT receipt FROM standard_work WHERE operation=:op"),
        dict(op=cmd.publication),
    )
    return Release.model_validate(data), failed_reason


async def control(db: AsyncSession, actor: Principal, cmd: Control) -> ControlReceipt:
    digest = fingerprint(cmd.model_dump(mode="json"))

    async def prior() -> ControlReceipt | None:
        if not (await work.authority(db, actor)).can_publish:
            raise ForbiddenError()
        saved = await work.receipt(db, actor, cmd.operation, request=digest)
        if saved is not None and not isinstance(saved, ControlReceipt):
            raise conflict(
                "standard_operation", "The request differs from its original"
            )
        return saved

    await lock_policy(db)
    if saved := await prior():
        return saved
    release, _ = await validate(db, actor, cmd)
    verification = await verify_parties(db, actor, release, "publish")
    await lock_policy(db, writing=True)
    if saved := await prior():
        return saved
    release, reason = await validate(db, actor, cmd)
    await verify_current(db, actor, release, "publish", verification)
    plan = None
    if cmd.action == "rollback":
        plan = await rollback.inspect(db, await summary(db, actor, cmd.publication))
        if plan.preview.scope != cmd.scope:
            raise conflict("standard_changed", "Review the current rollback scope")
    result = ControlReceipt(
        **cmd.model_dump(),
        draft=release.draft,
        version=release.version,
        failed_reason=reason,
        restore=plan.preview.restore if plan else 0,
        waiting=plan.preview.waiting if plan else 0,
        keep=plan.preview.keep if plan else 0,
        revision=revision(cmd.operation) if plan else None,
    )
    await work.record(db, actor, result, release.row, digest, verification)
    args = dict(op=cmd.publication, last=cmd.operation, paused=cmd.action == "pause")
    await db.execute(
        text("""
        UPDATE standard_publication SET last_control=:last,paused=:paused
        WHERE operation=:op
    """),
        args,
    )
    if cmd.action == "retry":
        await db.execute(
            text("""
            UPDATE standard_recalculation SET retry=:last,state='pending',
                reason=NULL,message=NULL,completed_at=NULL
            WHERE publication=:op AND message=:failure AND state='failed'
        """),
            dict(**args, failure=cmd.failure),
        )
    if plan:
        await rollback.apply(db, plan, cmd.operation)
    if cmd.action in ("resume", "retry"):
        await request_batch(db, cmd.publication, cmd.operation)
    await db.commit()
    return result
