"""Confirm a specific delivery before clearing that edition in KnowBase."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import AppException, NotFoundError
from app.domain.processing_order import CopyCheck, CopyReceipt
from app.infrastructure.repositories.clearance_steps import (
    CURRENT_APPROVAL,
    DEADLINE,
    lock_supply,
    mark,
)

_CHECK = f"""
 SELECT s.operation,s.record,s.edition,s.source AS arrival,
        t.version_no,c.item_id AS material_id,t.digest,
        h.owner,h.handoff,h.origin_revision,
        a.revision,a.at AS requested
 FROM disposal_step s
 JOIN disposal_case c ON c.id=s.record
 JOIN disposal_target t USING(record,edition)
 JOIN knowledge_arrival h ON h.id=s.source AND h.version_id=t.edition
 JOIN disposal_action a ON a.record=c.id AND a.state='clearing' AND a.kind<>'resume'
 {CURRENT_APPROVAL}
 WHERE s.part='supply' AND h.realm<>'disclosure'
   AND h.owner=c.subject AND h.sha256=t.digest AND h.origin_revision IS NOT NULL
"""


async def pending(db: AsyncSession, after: UUID, limit: int) -> list[CopyCheck]:
    rows = await db.execute(
        text(
            _CHECK
            + f"""
      AND c.state='clearing' AND s.state='waiting'
      AND (c.kind<>'special' OR {DEADLINE}>clock_timestamp())
      AND s.operation>:after ORDER BY s.operation LIMIT :limit
    """
        ),
        dict(after=after, limit=limit),
    )
    return [CopyCheck.model_validate(row) for row in rows.mappings()]


async def receipt(db: AsyncSession, operation: UUID) -> CopyReceipt | None:
    row = (
        await db.execute(
            text("""
      SELECT s.state,s.tag FROM disposal_step s
        WHERE s.operation=:op AND s.part='supply'
    """),
            dict(op=operation),
        )
    ).one_or_none()
    if not row:
        raise NotFoundError()
    if row.state == "stopped":
        raise AppException("disposal_changed", 409)
    return CopyReceipt.model_validate_json(row.tag) if row.tag else None


async def confirm(
    db: AsyncSession, operation: UUID, proof: CopyReceipt, now: datetime
) -> CopyReceipt:
    async with db.begin():
        job = await lock_supply(db, operation)
        prior = await receipt(db, operation)
        if prior is not None and prior == proof:
            return prior
        row = (
            (
                await db.execute(
                    text(
                        _CHECK
                        + """
            AND (c.state='clearing' OR
                 (c.kind='special' AND c.state IN ('held','review','approved')))
            AND s.state='waiting' AND s.operation=:op
        """
                    ),
                    dict(op=operation),
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            not job
            or not row
            or prior
            or CopyCheck.model_validate(row) != proof.check
            or proof.observed > now
            or (proof.keep_until and proof.keep_until <= now)
        ):
            raise AppException("disposal_changed", 409)
        await mark(
            db,
            job,
            proof.state,
            "supply_retention" if proof.keep_until else "supply_absence",
            now,
            tag=proof.model_dump_json(),
        )
        return proof
