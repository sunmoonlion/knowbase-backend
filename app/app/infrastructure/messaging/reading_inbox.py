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
from app.infrastructure.external.relation_client import service_client
from app.infrastructure.messaging.durable_tasks import assert_execution_current
from app.infrastructure.repositories.correction_access import visible
from app.infrastructure.security.public_access import public_gate
from core.config import get_settings


async def _finish(
    db: AsyncSession,
    event: UUID,
    state: Literal["outdated", "withdrawn", "received", "superseded"],
) -> None:
    await db.execute(
        text("""
        UPDATE reading_correction SET state=:state,confirmed_at=clock_timestamp()
        WHERE event=:event AND state='queued'
    """),
        dict(event=event, state=state),
    )


async def notify(db: AsyncSession, payload: dict[str, str]) -> None:
    if set(payload) != {"event"} or not isinstance(payload["event"], str):
        raise ValueError("Invalid correction pointer")
    event = UUID(payload["event"])
    args = dict(event=event)
    row = (
        await db.execute(
            text("""
        SELECT * FROM reading_correction WHERE event=:event
    """),
            args,
        )
    ).one()
    if row.state != "queued":
        return
    await db.rollback()
    service = service_client("KNOWSERVICE_READING_NOTICE_SERVICE_", SCOPE, ENDPOINT)
    ack = ReadingStatus.model_validate(
        await service.request_json(
            "GET", f"{ENDPOINT}/{event}", operation_id=str(event)
        )
    )
    if ack.event != event:
        raise ValueError("Different correction receipt")
    expected = row.digest
    if ack.state == "absent":
        await assert_execution_current(db)
        if await db.scalar(
            text("""
            SELECT 1 FROM reading_correction WHERE thread=:thread AND revision>:n
        """),
            dict(thread=row.thread, n=row.revision),
        ):
            await _finish(db, event, "outdated")
            return
        access = await visible(
            db, row.owner_subject, event, public_gate(get_settings()), sending=True
        )
        if not access:
            await _finish(db, event, "withdrawn")
            return
        actor = (
            await db.execute(
                text("""
            SELECT issuer,organization FROM auth_user
            WHERE subject=:owner AND surface='web' AND active FOR SHARE
        """),
                dict(owner=row.owner_subject),
            )
        ).one_or_none()
        if not actor:
            raise ValueError("Unverified recipient")
        data = ReadingNotice(
            contract="reading-notice/v1",
            source="correction",
            event=event,
            subject=row.thread,
            version=row.revision,
            owner=row.owner_subject,
            issuer=actor.issuer,
            organization=actor.organization,
        )
        if expected and expected != data.digest():
            raise ValueError("Different recipient")
        expected = data.digest()
        await db.execute(
            text("""
            UPDATE reading_correction SET digest=:digest
            WHERE event=:event AND state='queued'
        """),
            args | dict(digest=expected),
        )
        # Pin the digest under the delivery lease before crossing the network.
        await db.commit()
        ack = ReadingStatus.model_validate(
            await service.request_json(
                "POST",
                ENDPOINT,
                operation_id=str(event),
                json_body=data.model_dump(mode="json"),
            )
        )
    if ack.event != event or ack.state == "absent" or ack.digest != expected:
        raise ValueError("Unconfirmed correction")
    await _finish(db, event, ack.state)
