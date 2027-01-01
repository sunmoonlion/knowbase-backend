"""Plan a bounded set of table recalculations in the same transaction as publication."""

from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.standard_release import Release, Target
from app.infrastructure.messaging.durable_tasks import enqueue_task
from app.infrastructure.repositories.standard_recalculation import Task, recalculate
from app.infrastructure.repositories.statement_tables import (
    advance,
    lock_policy,
    policy,
)

DISPATCH = "standard.dispatch.v1"
CALCULATE = "standard.recalculate.v1"


async def request_batch(db: AsyncSession, publication: UUID, after: UUID) -> None:
    await enqueue_task(
        db,
        topic=DISPATCH,
        key=str(publication),
        payload={"publication": str(publication)},
        deduplication_key=f"{DISPATCH}:{publication}:{after}",
    )


async def plan(
    db: AsyncSession, release: Release, change: UUID, items: list[Target]
) -> None:
    await advance(db, release.operation, release.base)
    await db.execute(
        text("""
        INSERT INTO standard_publication(operation,change,review)
        VALUES(:op,:change,:review)
    """),
        dict(
            op=release.operation,
            change=change,
            review=release.review,
        ),
    )
    await db.execute(
        text("""
        INSERT INTO standard_recalculation(
            id,publication,version_id,reading,prior,
            original_digest,table_digest,description_digest,rows_digest)
        VALUES(:id,:publication,:version,'table',:prior,:original,:table,:description,:rows)
    """),
        [
            dict(
                id=uuid4(),
                publication=release.operation,
                version=t.version_id,
                prior=t.rendition_id,
                original=t.item.original_digest,
                table=t.item.table_digest,
                description=t.description,
                rows=t.rows_digest,
            )
            for t in items
        ],
    )
    await request_batch(db, release.operation, release.operation)


BATCH_SIZE = 8


async def dispatch(db: AsyncSession, payload: dict[str, str]) -> None:
    await lock_policy(db)
    publication = UUID(payload["publication"])
    if not await db.scalar(
        text("""
        SELECT operation FROM standard_publication
         WHERE operation=:p AND NOT paused AND reversed_by IS NULL FOR UPDATE
    """),
        dict(p=publication),
    ):
        return
    if await db.scalar(
        text("""
        SELECT 1 FROM standard_recalculation WHERE publication=:p AND state='sent'
    """),
        dict(p=publication),
    ):
        return
    current = await policy(db)
    if not any(e.operation == publication and e.available for e in current.rules):
        await db.execute(
            text("""
            UPDATE standard_recalculation SET state='superseded',
               reason='rule_changed',completed_at=clock_timestamp()
             WHERE publication=:p AND state='pending'
        """),
            dict(p=publication),
        )
        return
    batch = await db.execute(
        text("""
        SELECT id,version_id,retry FROM standard_recalculation
            WHERE publication=:p AND state='pending'
            ORDER BY id LIMIT :limit FOR UPDATE
    """),
        dict(p=publication, limit=BATCH_SIZE),
    )
    for row in batch:
        message = await enqueue_task(
            db,
            topic=CALCULATE,
            key=str(row.version_id),
            payload={"id": str(row.id)},
            deduplication_key=f"{CALCULATE}:{row.id}:{row.retry or publication}",
        )
        await db.execute(
            text("""
            UPDATE standard_recalculation SET state='sent',message=:m WHERE id=:id
        """),
            dict(m=message, id=row.id),
        )


async def calculate(db: AsyncSession, payload: dict[str, str]) -> None:
    lease = db.info["delivery_lease"]
    await lock_policy(db)
    row = (
        (
            await db.execute(
                text("""
        SELECT id,publication,version_id,prior,original_digest,table_digest,
               description_digest,rows_digest
        FROM standard_recalculation
        WHERE id=:id AND message=:message AND state='sent' FOR UPDATE
    """),
                dict(id=UUID(payload["id"]), message=lease.message_id),
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return
    task = Task(**row)
    outcome = await recalculate(db, task)
    await db.execute(
        text("""
        UPDATE standard_recalculation
           SET state=:state,reason=:reason,result=:result,completed_at=clock_timestamp()
         WHERE id=:id
    """),
        dict(
            state=outcome.state,
            reason=outcome.reason,
            result=outcome.result,
            id=task.id,
        ),
    )
    # Serialize the end of each group so only the last terminal item requests
    # more work. Failures in other editions do not roll back successful ones.
    active = await db.scalar(
        text("""
        SELECT NOT paused FROM standard_publication WHERE operation=:p FOR UPDATE
    """),
        dict(p=task.publication),
    )
    ready = await db.scalar(
        text("""
        SELECT EXISTS(SELECT FROM standard_recalculation
                    WHERE publication=:p AND state='pending')
           AND NOT EXISTS(SELECT FROM standard_recalculation
                    WHERE publication=:p AND state='sent')
    """),
        dict(p=task.publication),
    )
    if active and ready:
        await request_batch(db, task.publication, lease.message_id)
