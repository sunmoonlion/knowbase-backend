"""Locate the original intake, never a file with similar content."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import AppException, NotFoundError
from app.domain.library_intake import Supplement
from app.domain.processing_order import SourceReturn


async def source_returns(
    db: AsyncSession, after: int, limit: int
) -> list[SourceReturn]:
    rows = await db.execute(
        text("""
        SELECT b.sequence,b.operation,b.source,h.handoff,v.item_id AS material_id,
               v.version_no,v.sha256,a.kind,a.rule,b.field,b.problem,b.location,e.reason
          FROM reading_return b
          JOIN data_case_event e ON e.operation=b.operation AND e.kind='returned'
          JOIN reading_attempt a ON a.operation=b.source AND a.arrival=b.arrival
          JOIN knowledge_arrival h ON h.id=b.arrival AND h.version_id=a.version_id
          JOIN user_data_version v ON v.id=a.version_id AND v.sha256=h.sha256
          JOIN user_data_item i ON i.id=v.item_id AND i.owner_subject=h.owner
         WHERE b.sequence>:after AND h.decision<>'review' AND b.reply IS NULL
           AND i.content_origin IN ('disclosure','collected')
           AND i.disabled_at IS NULL AND i.deleted_at IS NULL AND i.purged_at IS NULL
         ORDER BY b.sequence LIMIT :limit
    """),
        dict(after=after, limit=limit),
    )
    return [SourceReturn.model_validate(row) for row in rows.mappings()]


async def supplement(
    db: AsyncSession,
    subject: str,
    batch: UUID,
    item: UUID,
    request: UUID,
    payload: Supplement,
) -> Supplement:
    row = (
        await db.execute(
            text("""
        SELECT c.id,b.reply FROM reading_return b
        JOIN library_upload f ON f.id=b.upload AND f.state='saved'
        JOIN data_case_event e ON e.operation=b.operation
        JOIN data_case c ON c.id=e.case_id AND c.source_state='reading_quality'
        WHERE b.operation=:request AND f.subject=:subject AND f.batch=:batch
          AND f.item=:item
        FOR UPDATE OF c,b
    """),
            dict(request=request, subject=subject, batch=batch, item=item),
        )
    ).one_or_none()
    if not row:
        raise NotFoundError()
    if row.reply:
        if (
            row.reply == payload.operation
            and await db.scalar(
                text("SELECT reason FROM data_case_event WHERE operation=:op"),
                dict(op=row.reply),
            )
            == payload.answer
        ):
            return payload
        raise AppException("operation_conflict", 409)
    # Lock the case before the item, just as in a staff decision.
    if not await db.scalar(
        text("""
        SELECT 1 FROM open_upload_return
         WHERE operation=:request AND subject=:subject FOR SHARE
    """),
        dict(request=request, subject=subject),
    ):
        raise AppException("reading_changed", 409)
    try:
        await db.execute(
            text("""
          WITH updated AS (
            UPDATE data_case SET revision=revision+1 WHERE id=:case
             RETURNING id,revision,duty
          ) INSERT INTO data_case_event
            (case_id,revision,duty,kind,operation,reason)
            SELECT id,revision,duty,'supplemented',:operation,:answer FROM updated
        """),
            dict(case=row.id, operation=payload.operation, answer=payload.answer),
        )
        await db.execute(
            text("""
          UPDATE reading_return SET reply=:reply WHERE operation=:request
        """),
            dict(reply=payload.operation, request=request),
        )
        await db.commit()
        return payload
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise AppException("operation_conflict", 409) from None
        raise
