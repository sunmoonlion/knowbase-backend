"""Two checks around storage I/O. A lookup never replays the delivered bytes."""

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import governed_editions as m
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.semantic_catalog import fingerprint
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.models.user_data import (
    UserDataItem as Item,
)
from app.infrastructure.models.user_data import (
    UserDataRead as Read,
)
from app.infrastructure.models.user_data import (
    UserDataVersion as Version,
)
from app.infrastructure.repositories import object_access
from app.infrastructure.repositories.evidence_fields import Piece
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.repositories.object_citations import current_reading
from app.infrastructure.repositories.object_evidence import evidence
from app.infrastructure.repositories.restrictions import public_original


@dataclass(frozen=True)
class Citation:
    domain: str
    assignment: UUID
    arrival: UUID


def _actor(a: Assigned, domain: str | None = None) -> str:
    a.actor_scope()
    if a.duty != ("knowbase.knowledge" if domain else "knowbase.intake"):
        raise ForbiddenError()
    return "staff:" + str(a.operator.actor_id)


async def _check_source(a: Assigned, key: UUID, scope: Citation) -> None:
    await object_access.assigned(a.db, a.operator, scope.domain, scope.assignment)
    source = evidence(scope.domain, lock=True)
    if not await a.db.scalar(
        select(source.c.arrival).where(
            source.c.edition == key, source.c.arrival == scope.arrival
        )
    ):
        raise NotFoundError()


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


async def authorize(
    a: Assigned, key: UUID, cmd: m.Open, scope: Citation | None = None
) -> Version:
    _actor(a, scope.domain if scope else None)
    if scope:
        await _check_source(a, key, scope)
    return await authorize_read(a.db, key, cmd)


async def authorize_read(db: AsyncSession, key: UUID, cmd: m.Open) -> Version:
    await db.execute(
        select(func.pg_advisory_xact_lock(4915, func.hashtext(str(cmd.operation))))
    )
    if await db.get(Read, cmd.operation):
        raise AppException("read_already_recorded", 409)
    v = await db.scalar(_permitted(key))
    if not v:
        raise NotFoundError()
    if cmd.field == "original":
        if cmd.pin != key:
            raise NotFoundError()
    elif not await db.scalar(
        current_reading(key, cmd.pin, cmd.field).with_for_update(read=True)
    ):
        raise NotFoundError()
    return v


async def deliver(
    a: Assigned, key: UUID, cmd: m.Open, item: Piece, scope: Citation | None = None
) -> m.Delivery:
    async with a.db.begin():
        v = await authorize(a, key, cmd, scope)
        receipt = m.Delivery(
            **cmd.model_dump(),
            edition=key,
            at=datetime.now(UTC),
            size=item.size,
            more=item.more,
        )
        record = {"governance": receipt.model_dump(mode="json", exclude={"content"})}
        if scope:
            rows = (
                [r["ordinal"] for r in json.loads(item.content)]
                if cmd.field == "table"
                else []
            )
            record["citation"] = {
                **{k: str(v) for k, v in asdict(scope).items()},
                "lines": list(range(1, len(rows) + 1))
                if rows
                else [
                    n for n, s in enumerate(item.content.splitlines(), 1) if s.strip()
                ],
                "rows": rows,
                "digest": fingerprint(item.content),
            }
        a.db.add(
            Read(
                id=cmd.operation,
                reader=_actor(a, scope.domain if scope else None),
                reader_role="knowledge" if scope else "intake",
                app="knowbase",
                at=receipt.at,
                item_id=v.item_id,
                sha256=v.sha256,
                version_no=v.version_no,
                owner_subject=PUBLIC_OWNER,
                operation="content" if cmd.field == "original" else "rendition",
                reading=record,
            )
        )
        return receipt.model_copy(update={"content": item.content})


async def proof(a: Assigned, op: UUID, domain: str | None = None) -> m.Delivery:
    actor = _actor(a, domain)
    query = select(Read.reading).where(
        Read.id == op,
        Read.reader == actor,
        Read.owner_subject == PUBLIC_OWNER,
        Read.reader_role == ("knowledge" if domain else "intake"),
    )
    if domain:
        await object_access.assigned(a.db, a.operator, domain, receipt=True)
        query = query.where(Read.reading["citation"]["domain"].astext == domain)
    evidence = await a.db.scalar(query)
    if not evidence or not evidence.get("governance"):
        raise NotFoundError()
    return m.Delivery.model_validate(evidence["governance"])
