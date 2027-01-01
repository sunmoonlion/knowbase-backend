"""The corrected object determines the evidence required of the recipient."""

from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.messaging.durable_tasks import enqueue_task

NOTIFY = "reading.correction.v1"

# A table change concerns the exact reading, never an unread holding.
_TABLE = """
          SELECT DISTINCT ON (coalesce(r.beneficiary,r.reader))
            r.id,coalesce(r.beneficiary,r.reader) AS owner,NULL::uuid AS holding
          FROM user_data_version v
          JOIN user_data_rendition t ON t.version_id=v.id
          JOIN user_data_read r ON r.item_id=v.item_id AND r.version_no=v.version_no
            AND r.sha256=v.sha256
          LEFT JOIN user_data_holding h ON h.id::text=r.reading->>'holding'
            AND h.subject=r.reader AND h.item_id=r.item_id AND h.ended_at IS NULL
            AND holding_covers(h.version_no,h.revoked_versions,r.version_no)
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
"""

# A publisher corrects the content itself. A version-specific reference
# qualifies even before it is opened. A delegated read belongs to the
# beneficiary, not the executor. Do not notify on checks or processing jobs.
_PUBLICATION = """
    SELECT DISTINCT ON (owner) id,owner,holding FROM (
        SELECT NULL::uuid AS id,h.subject AS owner,h.id AS holding,h.created_at AS at
          FROM user_data_version v JOIN user_data_holding h ON h.item_id=v.item_id
         WHERE v.id=:v AND h.basis='reference' AND h.version_no=v.version_no
           AND h.ended_at IS NULL
        UNION ALL
        SELECT r.id,r.beneficiary,NULL::uuid,r.at
          FROM user_data_version v JOIN user_data_read r
            ON r.item_id=v.item_id AND r.version_no=v.version_no AND r.sha256=v.sha256
          JOIN user_data_run_grant g ON g.id=r.grant_id
           AND g.beneficiary=r.beneficiary AND g.scope='content'
           AND g.revoked_at IS NULL AND g.expires_at>clock_timestamp()
         WHERE v.id=:v AND r.operation IN ('content','rendition')
    ) recipients ORDER BY owner,holding IS NULL,at DESC,holding,id
"""


async def corrected(
    db: AsyncSession,
    operation: UUID,
    version: UUID,
    prior: UUID,
    replacement: UUID | None,
    *,
    kind: Literal["table", "publication"],
) -> None:
    readers = _TABLE if kind == "table" else _PUBLICATION
    messages = await db.execute(
        text(
            "WITH readers AS ("
            + readers
            + """
        )
        INSERT INTO reading_correction(
          event,kind,operation,version_id,prior,replacement,
          read_id,holding_id,owner_subject,thread,revision)
        SELECT gen_random_uuid(),:kind,:op,:v,:prior,:new,r.id,r.holding,r.owner,
               coalesce(last.thread,gen_random_uuid()),coalesce(last.revision,0)+1
          FROM readers r LEFT JOIN LATERAL (
            SELECT thread,revision FROM reading_correction
            WHERE version_id=:v AND owner_subject=r.owner AND kind=:kind
            ORDER BY revision DESC LIMIT 1
          ) last ON true
        ON CONFLICT(version_id,owner_subject,kind,operation) DO NOTHING
        RETURNING event,thread
    """
        ),
        dict(op=operation, kind=kind, v=version, prior=prior, new=replacement),
    )
    for event, thread in messages:
        await enqueue_task(
            db,
            topic=NOTIFY,
            key=str(thread),
            payload={"event": str(event)},
            deduplication_key=f"{NOTIFY}:{event}",
        )
