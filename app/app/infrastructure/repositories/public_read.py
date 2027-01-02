"""Two checks around storage I/O. A lookup never replays the delivered bytes."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import Select, func, select

from app.application.dto import governed_editions as m
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.models.user_data import (
    ApprovedReading,
)
from app.infrastructure.models.user_data import (
    UserDataItem as Item,
)
from app.infrastructure.models.user_data import (
    UserDataRead as Read,
)
from app.infrastructure.models.user_data import (
    UserDataRendition as Rendition,
)
from app.infrastructure.models.user_data import (
    UserDataVersion as Version,
)
from app.infrastructure.repositories.evidence_fields import Piece
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.repositories.restrictions import public_original


def _actor(a: Assigned) -> str:
    a.actor_scope()
    if a.duty != "knowbase.intake":
        raise ForbiddenError()
    return "staff:" + str(a.operator.actor_id)


def _permitted(key: UUID) -> Select[tuple[Version]]:
    return (
        select(Version)
        .join(Item, Item.id == Version.item_id)
        .where(Version.id == key, public_original(lock=True))
        .with_for_update(read=True)
    )


async def permitted(a: Assigned, key: UUID) -> bool:
    _actor(a)
    return await a.db.scalar(_permitted(key)) is not None


async def authorize(a: Assigned, key: UUID, cmd: m.Open) -> Version:
    _actor(a)
    await a.db.execute(
        select(func.pg_advisory_xact_lock(4915, func.hashtext(str(cmd.operation))))
    )
    if await a.db.get(Read, cmd.operation):
        raise AppException("read_already_recorded", 409)
    v = await a.db.scalar(_permitted(key))
    if not v:
        raise NotFoundError()
    if cmd.field == "original":
        if cmd.pin != key:
            raise NotFoundError()
    elif not await a.db.scalar(
        select(Rendition.id)
        .join(ApprovedReading)
        .where(
            Rendition.id == cmd.pin,
            Rendition.version_id == key,
            Rendition.kind == cmd.field,
            Rendition.status == "ready",
            ApprovedReading.current,
        )
        .with_for_update(read=True)
    ):
        raise NotFoundError()
    return v


async def deliver(a: Assigned, key: UUID, cmd: m.Open, item: Piece) -> m.Delivery:
    async with a.db.begin():
        v = await authorize(a, key, cmd)
        receipt = m.Delivery(
            **cmd.model_dump(),
            edition=key,
            at=datetime.now(UTC),
            size=item.size,
            more=item.more,
        )
        a.db.add(
            Read(
                id=cmd.operation,
                reader=_actor(a),
                reader_role="intake",
                app="knowbase",
                at=receipt.at,
                item_id=v.item_id,
                sha256=v.sha256,
                version_no=v.version_no,
                owner_subject=PUBLIC_OWNER,
                operation="content" if cmd.field == "original" else "rendition",
                reading={
                    "governance": receipt.model_dump(mode="json", exclude={"content"})
                },
            )
        )
        return receipt.model_copy(update={"content": item.content})


async def proof(a: Assigned, op: UUID) -> m.Delivery:
    evidence = await a.db.scalar(
        select(Read.reading).where(
            Read.id == op,
            Read.reader == _actor(a),
            Read.owner_subject == PUBLIC_OWNER,
            Read.reader_role == "intake",
        )
    )
    if not evidence or not evidence.get("governance"):
        raise NotFoundError()
    return m.Delivery.model_validate(evidence["governance"])
