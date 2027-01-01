"""Look up the original event first. Only a verified absence permits delivery."""

from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.reading_notice import (
    ENDPOINT,
    SCOPE,
    ReadingNotice,
    ReadingStatus,
)
from app.infrastructure.external.downstream_service import DownstreamServiceClient
from app.infrastructure.external.relation_client import service_client
from app.infrastructure.messaging.durable_tasks import assert_execution_current
from app.infrastructure.repositories.correction_access import visible
from app.infrastructure.security.public_access import public_gate
from core.config import get_settings

Source = Literal["correction", "sharing"]
State = Literal["queued", "waiting", "outdated", "withdrawn", "received", "superseded"]


async def _save(
    db: AsyncSession,
    source: Source,
    event: UUID,
    state: State,
    digest: str | None = None,
) -> None:
    statement = (
        """
        UPDATE reading_correction SET state=:state,digest=coalesce(:digest,digest),
          confirmed_at=CASE WHEN :state<>'queued' THEN clock_timestamp() END
        WHERE event=:event AND state='queued'
          AND (:state<>'queued' OR digest IS NULL) RETURNING event
    """
        if source == "correction"
        else """
        UPDATE knowledge_share SET notice=:state,digest=coalesce(:digest,digest),
          check_after=CASE WHEN :state='waiting'
                       THEN clock_timestamp()+interval '1 minute' END,
          confirmed_at=CASE WHEN :state NOT IN ('queued','waiting')
                        THEN clock_timestamp() END
        WHERE operation=:event AND (notice='queued' OR
               (notice='waiting' AND :state IN ('received','superseded')))
          AND (:state<>'queued' OR digest IS NULL) RETURNING operation
    """
    )
    if not await db.scalar(
        text(statement), dict(event=event, state=state, digest=digest)
    ):
        raise ValueError("Delivery has changed")


async def _lookup(service: DownstreamServiceClient, event: UUID) -> ReadingStatus:
    ack = ReadingStatus.model_validate(
        await service.request_json(
            "GET", f"{ENDPOINT}/{event}", operation_id=str(event)
        )
    )
    if ack.event != event:
        raise ValueError("Different notice receipt")
    return ack


async def notify(db: AsyncSession, payload: dict[str, str], *, source: Source) -> None:
    if set(payload) != {"event"} or not isinstance(payload["event"], str):
        raise ValueError("Invalid reading notice pointer")
    event = UUID(payload["event"])
    query = (
        """
        SELECT state,thread,revision,owner_subject,digest,NULL::uuid AS binding
          FROM reading_correction WHERE event=:event
    """
        if source == "correction"
        else """
        SELECT notice AS state,share_id AS thread,revision,recipient AS owner_subject,
               digest,recipient_binding AS binding
          FROM knowledge_share WHERE operation=:event
    """
    )
    row = (await db.execute(text(query), dict(event=event))).one()
    if row.state != "queued":
        return
    await db.rollback()
    service = service_client("KNOWSERVICE_READING_NOTICE_SERVICE_", SCOPE, ENDPOINT)
    ack = await _lookup(service, event)
    expected = row.digest
    if ack.state == "absent":
        await assert_execution_current(db)
        changed = (
            """
            SELECT 1 FROM reading_correction WHERE thread=:thread AND revision>:n
        """
            if source == "correction"
            else """
            SELECT 1 FROM current_share WHERE share_id=:thread AND
                (revision>:n OR (NOT ended AND expires_at<=clock_timestamp()))
        """
        )
        if await db.scalar(text(changed), dict(thread=row.thread, n=row.revision)):
            await _save(db, source, event, "outdated")
            return
        if expected:
            raise ValueError("Awaiting confirmation of original delivery")
        if source == "correction" and not await visible(
            db, row.owner_subject, event, public_gate(get_settings()), sending=True
        ):
            await _save(db, source, event, "withdrawn")
            return
        actor = (
            await db.execute(
                text("""
            SELECT issuer,organization FROM auth_user
            WHERE subject=:owner AND surface='web' AND active
             AND (CAST(:binding AS uuid) IS NULL OR id=:binding) FOR SHARE
        """),
                dict(owner=row.owner_subject, binding=row.binding),
            )
        ).one_or_none()
        if not actor:
            raise ValueError("Unverified recipient")
        data = ReadingNotice(
            contract="reading-notice/v1",
            source=source,
            event=event,
            subject=row.thread,
            version=row.revision,
            owner=row.owner_subject,
            issuer=actor.issuer,
            organization=actor.organization,
        )
        expected = data.digest()
        await _save(db, source, event, "queued", expected)
        # A committed digest changes retries to receipt lookup only.
        await db.commit()
        ack = ReadingStatus.model_validate(
            await service.request_json(
                "POST",
                ENDPOINT,
                operation_id=str(event),
                json_body=data.model_dump(mode="json"),
            )
        )
    if ack.state == "waiting" and source != "sharing":
        raise ValueError("Only sharing may wait for a first visit")
    if ack.event != event or ack.state == "absent" or ack.digest != expected:
        raise ValueError("Unconfirmed reading notice")
    await _save(db, source, event, ack.state)


async def check_waiting(db: AsyncSession) -> int:
    """Space out lookups before leaving the transaction. Never post on this path."""
    checked = 0
    for _ in range(8):
        async with db.begin():
            row = (
                await db.execute(
                    text("""
              UPDATE knowledge_share SET check_after=clock_timestamp()+CASE
                WHEN decided_at>now()-interval '15 minutes' THEN interval '1 minute'
                WHEN decided_at>now()-interval '1 day' THEN interval '15 minutes'
                ELSE interval '6 hours' END
              WHERE operation=(
                SELECT operation FROM knowledge_share WHERE notice='waiting'
                  AND check_after<=now() ORDER BY check_after,operation
                  LIMIT 1 FOR UPDATE SKIP LOCKED
              ) RETURNING operation,digest
            """)
                )
            ).one_or_none()
        if not row:
            break
        event = row.operation
        service = service_client("KNOWSERVICE_READING_NOTICE_SERVICE_", SCOPE, ENDPOINT)
        ack = await _lookup(service, event)
        if ack.digest != row.digest or ack.state == "absent":
            raise ValueError("Unconfirmed reading notice")
        if ack.state != "waiting":
            async with db.begin():
                await _save(db, "sharing", event, ack.state)
        checked += 1
    return checked
