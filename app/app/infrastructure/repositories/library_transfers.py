"""Keep an item receipt and the keys of all possible temporary objects recoverable."""

import hashlib
from datetime import datetime
from uuid import UUID

from sqlalchemy import Integer, cast, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.user_data import UserObjects
from app.domain.library_intake import BATCH_LIMIT, PART, RETENTION, Manifest, Transfer
from app.domain.user_data import check_size, conflict, kind_of, not_found, refused
from app.domain.user_library import version_object_key
from app.infrastructure.models.library_intake import UploadItem as Row


def _expired(row: Row, now: datetime) -> bool:
    return row.state in ("transferring", "ready") and row.expires_at <= now


def progress(row: Row, now: datetime) -> Transfer:
    file = Manifest.model_validate(row.manifest)
    state = "expired" if _expired(row, now) else row.state
    missing = (
        [i for i in range(file.count) if str(i) not in row.parts]
        if state == "transferring"
        else []
    )
    received = sum(
        min(PART, file.size - i * PART)
        for i in range(file.count)
        if str(i) in row.parts
    )
    return Transfer.model_validate(
        {
            **row.manifest,
            "item": row.item,
            "batch": row.batch,
            "state": state,
            "received": received,
            "missing": missing,
            "expires_at": row.expires_at,
            "receipt": row.receipt,
        }
    )


async def lookup(db: AsyncSession, subject: str, batch: UUID, item: UUID) -> Row:
    row = await db.scalar(
        select(Row).filter_by(subject=subject, batch=batch, item=item).with_for_update()
    )
    if not row:
        raise not_found("upload")
    return row


async def recent(db: AsyncSession, subject: str) -> list[UUID]:
    return list(
        await db.scalars(
            select(Row.batch)
            .where(Row.subject == subject)
            .group_by(Row.batch)
            .order_by(func.max(Row.created_at).desc(), Row.batch)
            .limit(30)
        )
    )


async def read_batch(
    db: AsyncSession, subject: str, batch: UUID, now: datetime
) -> list[Transfer]:
    result = await db.scalars(
        select(Row)
        .filter_by(subject=subject, batch=batch)
        .order_by(Row.created_at, Row.id)
        .with_for_update(read=True)
    )
    files = [progress(row, now) for row in result]
    if not files:
        raise not_found("upload")
    return files


async def reserve(
    db: AsyncSession,
    subject: str,
    batch: UUID,
    item: UUID,
    file: Manifest,
    now: datetime,
) -> Transfer:
    async with db.begin():
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:owner, 0))"),
            {"owner": "kb-inbox:" + subject},
        )
        existing = await db.scalar(select(Row).filter_by(subject=subject, item=item))
        if existing:
            if existing.batch != batch or existing.manifest != file.model_dump():
                raise conflict("upload_changed", "review the original transfer")
            return progress(existing, now)
        count, used, active = (
            await db.execute(
                select(
                    func.count().filter(Row.batch == batch),
                    func.sum(cast(Row.manifest["size"].astext, Integer)).filter(
                        Row.state.in_(("transferring", "ready")), Row.expires_at > now
                    ),
                    func.count().filter(
                        Row.state.in_(("transferring", "ready")), Row.expires_at > now
                    ),
                ).where(Row.subject == subject)
            )
        ).one()
        if count >= BATCH_LIMIT or active >= BATCH_LIMIT * 5:
            raise refused(
                "upload_limit", "finish pending transfers or start a new batch"
            )
        check_size(file.size, used or 0)
        row = Row(
            subject=subject,
            batch=batch,
            item=item,
            manifest=file.model_dump(),
            parts={},
            state="transferring",
            created_at=now,
            expires_at=now + RETENTION,
            cleaned=False,
        )
        db.add(row)
        return progress(row, now)


def root(prefix: str, row: Row) -> str:
    # The object namespace is server generated and unique even for two equal files.
    return version_object_key(prefix, row.subject, str(row.id), 1)


def require_open(row: Row, now: datetime) -> None:
    if _expired(row, now) or row.state not in ("ready", "transferring"):
        raise conflict("upload_closed", "review the current transfer status")


async def withdraw(
    db: AsyncSession, subject: str, batch: UUID, item: UUID, now: datetime
) -> Transfer:
    async with db.begin():
        row = await lookup(db, subject, batch, item)
        if row.state != "removed":
            require_open(row, now)
            row.state = "removed"
        return progress(row, now)


async def assembled(row: Row, store: UserObjects, prefix: str) -> bytes:
    file = Manifest.model_validate(row.manifest)
    chunks = []
    for index in range(file.count):
        part = await store.get(f"{root(prefix, row)}/parts/{index}")
        if hashlib.sha256(part).hexdigest() != row.parts.get(str(index)):
            raise conflict("part_changed", "stop and verify the staged file")
        chunks.append(part)
    content = b"".join(chunks)
    if len(content) != file.size or hashlib.sha256(content).hexdigest() != file.sha256:
        raise conflict("upload_mismatch", "file differs from the original selection")
    kind_of(file.name, content)
    return content


async def receive(
    db: AsyncSession,
    subject: str,
    batch: UUID,
    item: UUID,
    index: int,
    content: bytes,
    now: datetime,
    store: UserObjects,
    prefix: str,
) -> Transfer:
    async with db.begin():
        row = await lookup(db, subject, batch, item)
        require_open(row, now)
        file = Manifest.model_validate(row.manifest)
        if not 0 <= index < file.count or len(content) != min(
            PART, file.size - index * PART
        ):
            raise refused("part_invalid", "incorrect range")
        sha = hashlib.sha256(content).hexdigest()
        if prior := row.parts.get(str(index)):
            if prior != sha:
                raise conflict(
                    "part_changed", "choose the original file or start a separate item"
                )
            return progress(row, now)
        await store.put(
            f"{root(prefix, row)}/parts/{index}", content, "application/octet-stream"
        )
        row.parts = {**row.parts, str(index): sha}
        if len(row.parts) == file.count:
            await assembled(row, store, prefix)
            row.state = "ready"
        return progress(row, now)


async def clean(
    db: AsyncSession, now: datetime, store: UserObjects, prefix: str, limit: int = 20
) -> int:
    # Reservations precede PUT. Clean even a chunk whose acknowledgement did not arrive.
    done = 0
    for _ in range(limit):
        async with db.begin():
            row = await db.scalar(
                select(Row)
                .where(
                    ~Row.cleaned,
                    or_(Row.expires_at <= now, Row.state.in_(("removed", "saved"))),
                )
                .order_by(Row.expires_at, Row.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if row is None:
                break
            if _expired(row, now):
                row.state = "expired"
            for i in range(Manifest.model_validate(row.manifest).count):
                await store.delete(f"{root(prefix, row)}/parts/{i}")
            if not row.receipt or row.receipt["action"] == "reference":
                await store.delete(f"{root(prefix, row)}/original")
            row.cleaned = True
            done += 1
    return done
