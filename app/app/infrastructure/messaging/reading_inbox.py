"""Look up the original event first. Only a verified absence permits delivery."""

from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.reading_notice import (
    ENDPOINT,
    SCOPE,
    ReadingNotice,
    ReadingSource,
    ReadingStatus,
)
from app.infrastructure.external.downstream_service import DownstreamServiceClient
from app.infrastructure.external.relation_client import service_client
from app.infrastructure.messaging.durable_tasks import assert_execution_current
from app.infrastructure.repositories.correction_access import visible
from app.infrastructure.security.public_access import public_gate
from core.config import get_settings

_WAITING: dict[ReadingSource, str] = {
    "sharing": "knowledge_share",
    "contribution": "contribution_notice",
    "object_feedback": "graph_feedback_step",
}
_POINTER: dict[ReadingSource, str] = {
    "object_feedback": """
        SELECT s.notice AS state, s.feedback AS thread, s.revision,
               f.owner AS owner_subject,s.digest,NULL::uuid AS binding
          FROM graph_feedback_step s JOIN graph_feedback f ON f.id=s.feedback
         WHERE s.operation=:event AND s.assignment IS NOT NULL
    """,
    "correction": """
        SELECT state,thread,revision,owner_subject,digest,NULL::uuid AS binding
          FROM reading_correction WHERE event=:event
    """,
    "sharing": """
        SELECT notice AS state,share_id AS thread,revision,recipient AS owner_subject,
               digest,recipient_binding AS binding
          FROM knowledge_share WHERE operation=:event
    """,
    "contribution": """
        SELECT n.notice AS state,s.application AS thread,s.revision,
               p.author AS owner_subject,n.digest,NULL::uuid AS binding
          FROM contribution_notice n JOIN contribution_step s USING(operation)
          JOIN contribution_copy p ON p.id=s.copy_id
          WHERE n.operation=:event AND s.action IN ('return','reject','approve')
    """,
}
_CHANGED: dict[ReadingSource, str] = {
    # Further correspondence supersedes only an unsent reminder.
    "object_feedback": """
        SELECT 1 FROM graph_feedback_step s
         WHERE s.feedback=:thread AND s.revision=:n AND s.digest IS NULL
           AND EXISTS (SELECT FROM graph_feedback_step
                        WHERE feedback=:thread AND revision>:n)
    """,
    "correction": """
        SELECT 1 FROM reading_correction WHERE thread=:thread AND revision>:n
    """,
    "sharing": """
        SELECT 1 FROM current_share WHERE share_id=:thread AND
                (revision>:n OR (NOT ended AND expires_at<=clock_timestamp()))
    """,
    "contribution": """
        SELECT 1 FROM contribution_step WHERE application=:thread
          AND revision>:n AND action<>'save'
    """,
}

State = Literal["queued", "waiting", "outdated", "withdrawn", "received", "superseded"]


async def _save(
    db: AsyncSession,
    source: ReadingSource,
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
        else f"""
        UPDATE {_WAITING[source]} SET notice=:state,digest=coalesce(:digest,digest),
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


async def notify(
    db: AsyncSession, payload: dict[str, str], *, source: ReadingSource
) -> None:
    if set(payload) != {"event"} or not isinstance(payload["event"], str):
        raise ValueError("Invalid reading notice pointer")
    event = UUID(payload["event"])
    query = _POINTER[source]
    row = (await db.execute(text(query), dict(event=event))).one()
    if row.state != "queued":
        return
    await db.rollback()
    service = service_client("KNOWSERVICE_READING_NOTICE_SERVICE_", SCOPE, ENDPOINT)
    ack = await _lookup(service, event)
    expected = row.digest
    if ack.state == "absent":
        await assert_execution_current(db)
        changed = _CHANGED[source]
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
    if ack.state == "waiting" and source not in _WAITING:
        raise ValueError("Unexpected first visit receipt")
    if ack.event != event or ack.state == "absent" or ack.digest != expected:
        raise ValueError("Unconfirmed reading notice")
    await _save(db, source, event, ack.state)


async def check_waiting(db: AsyncSession) -> int:
    """Space out lookups before leaving the transaction. Never post on this path."""
    checked = 0
    for source, table in _WAITING.items():
        for _ in range(8):
            if not await _check_one(db, source, table):
                break
            checked += 1
    return checked


async def _check_one(db: AsyncSession, source: ReadingSource, table: str) -> bool:
    async with db.begin():
        row = (
            await db.execute(
                text(f"""
          UPDATE {table} SET check_after=clock_timestamp()+CASE
            WHEN decided_at>now()-interval '15 minutes' THEN interval '1 minute'
            WHEN decided_at>now()-interval '1 day' THEN interval '15 minutes'
            ELSE interval '6 hours' END
          WHERE operation=(
            SELECT operation FROM {table} WHERE notice='waiting'
              AND check_after<=now() ORDER BY check_after,operation
              LIMIT 1 FOR UPDATE SKIP LOCKED
          ) RETURNING operation,digest
        """)
            )
        ).one_or_none()
    if not row:
        return False
    event = row.operation
    service = service_client("KNOWSERVICE_READING_NOTICE_SERVICE_", SCOPE, ENDPOINT)
    ack = await _lookup(service, event)
    if ack.digest != row.digest or ack.state == "absent":
        raise ValueError("Unconfirmed reading notice")
    if ack.state != "waiting":
        async with db.begin():
            await _save(db, source, event, ack.state)
    return True
