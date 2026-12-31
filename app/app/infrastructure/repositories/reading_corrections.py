"""Queue corrections under the original approval lock, never from an inferred use."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.messaging.durable_tasks import enqueue_task

NOTIFY = "reading.correction.v1"


async def corrected(
    db: AsyncSession,
    operation: UUID,
    version: UUID,
    prior: UUID,
    replacement: UUID | None,
) -> None:
    # A holding or a delegation by itself is not evidence of a read. Choose
    # the recipient by the original receipt, never by the app or reader role.
    messages = await db.execute(
        text("""
        WITH readers AS (
          SELECT DISTINCT ON (coalesce(r.beneficiary,r.reader))
            r.id,coalesce(r.beneficiary,r.reader) AS owner
          FROM user_data_version v
          JOIN user_data_rendition t ON t.version_id=v.id
          JOIN user_data_read r ON r.item_id=v.item_id AND r.version_no=v.version_no
            AND r.sha256=v.sha256
          LEFT JOIN user_data_holding h ON h.id::text=r.reading->>'holding'
            AND h.subject=r.reader AND h.item_id=r.item_id AND h.ended_at IS NULL
            AND (h.version_no IS NULL OR h.version_no=r.version_no)
          LEFT JOIN user_data_run_grant g ON g.id=r.grant_id
            AND g.beneficiary=r.beneficiary AND g.scope='content'
            AND g.revoked_at IS NULL AND g.expires_at>clock_timestamp()
          WHERE v.id=:v AND t.id=:prior AND t.kind='table'
            AND r.operation='rendition' AND r.reading->'rendition'->>'kind'='table'
            AND r.reading->'rendition'->>'rendition_no'=t.rendition_no::text
            AND r.reading->'rendition'->>'sha256'=t.sha256
            AND r.reading->'ids'->>0 IS NOT NULL
            AND ((r.grant_id IS NULL AND r.beneficiary IS NULL AND h.id IS NOT NULL)
              OR g.id IS NOT NULL)
          ORDER BY coalesce(r.beneficiary,r.reader),r.grant_id IS NOT NULL,
                   r.at DESC,r.id
        )
        INSERT INTO reading_correction(
          event,operation,version_id,prior,replacement,read_id,owner_subject,thread,revision)
        SELECT gen_random_uuid(),:op,:v,:prior,:new,r.id,r.owner,
               coalesce(last.thread,gen_random_uuid()),coalesce(last.revision,0)+1
          FROM readers r LEFT JOIN LATERAL (
            SELECT thread,revision FROM reading_correction
            WHERE version_id=:v AND owner_subject=r.owner ORDER BY revision DESC LIMIT 1
          ) last ON true
        ON CONFLICT(version_id,owner_subject,operation) DO NOTHING
        RETURNING event,thread
    """),
        dict(op=operation, v=version, prior=prior, new=replacement),
    )
    for event, thread in messages:
        await enqueue_task(
            db,
            topic=NOTIFY,
            key=str(thread),
            payload={"event": str(event)},
            deduplication_key=f"{NOTIFY}:{event}",
        )
