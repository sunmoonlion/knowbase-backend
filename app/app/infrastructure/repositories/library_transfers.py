"""Keep an item receipt and the keys of all possible temporary objects recoverable."""

import hashlib
from datetime import datetime
from uuid import UUID

from sqlalchemy import Integer, Select, cast, exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.user_data import UserObjects
from app.application.upload_preparation import UploadPreparation
from app.domain.library_intake import (
    BATCH_LIMIT,
    PART,
    RETENTION,
    Manifest,
    RecentBatch,
    Transfer,
    UploadRequest,
)
from app.domain.user_data import (
    UserDataError,
    check_size,
    conflict,
    kind_of,
    not_found,
    refused,
)
from app.domain.user_library import version_object_key
from app.infrastructure.models.library_intake import UploadItem as Row
from app.infrastructure.models.user_data import UserDataHolding as Holding
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.models.user_data import UserDataVersion as Version


def _expired(row: Row, now: datetime) -> bool:
    return row.state in ("transferring", "ready") and row.expires_at <= now


def progress(
    row: Row, now: datetime, observed: dict[str, str] | None = None
) -> Transfer:
    parts = row.parts if observed is None else observed
    file = Manifest.model_validate(row.manifest)
    state = "expired" if _expired(row, now) else row.state
    if state == "transferring" and len(parts) == file.count:
        state = "ready"
    missing = (
        [i for i in range(file.count) if str(i) not in parts]
        if state == "transferring"
        else []
    )
    received = sum(
        min(PART, file.size - i * PART) for i in range(file.count) if str(i) in parts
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


async def recent(db: AsyncSession, subject: str) -> list[RecentBatch]:
    rows = await db.execute(
        text("""
        WITH batches AS (
           SELECT f.batch,count(r.operation) AS pending,max(f.created_at) AS latest
             FROM library_upload f
             LEFT JOIN open_upload_return r ON r.upload=f.id
            WHERE f.subject=:subject GROUP BY f.batch
        ), ordered AS (
           SELECT *,row_number() OVER (ORDER BY latest DESC,batch) AS rank FROM batches
        )
        SELECT batch,pending FROM ordered WHERE rank<=30 OR pending>0
          ORDER BY (pending>0) DESC,rank
    """),
        dict(subject=subject),
    )
    return [RecentBatch.model_validate(row) for row in rows.mappings()]


async def read_batch(
    db: AsyncSession, subject: str, batch: UUID, service: UploadPreparation
) -> list[Transfer]:
    result = await db.scalars(
        select(Row)
        .filter_by(subject=subject, batch=batch)
        .order_by(Row.created_at, Row.id)
        .with_for_update(read=True)
    )
    files = [await _check(row, service) for row in result]
    if not files:
        raise not_found("upload")
    requests = await db.execute(
        text("""
        SELECT f.item,b.operation,b.source,a.kind,e.reason,
               o.operation IS NOT NULL AS pending,
            CASE WHEN s.operation IS NOT NULL THEN
                jsonb_build_object('operation',s.operation,'answer',s.reason)
            END AS reply
          FROM library_upload f JOIN reading_return b ON b.upload=f.id
          JOIN reading_attempt a ON a.operation=b.source
          JOIN data_case_event e ON e.operation=b.operation
          LEFT JOIN data_case_event s ON s.operation=b.reply
          LEFT JOIN open_upload_return o ON o.operation=b.operation
         WHERE f.subject=:subject AND f.batch=:batch ORDER BY b.sequence
    """),
        dict(subject=subject, batch=batch),
    )
    by_id = {r.item: r for r in files}
    for entry in requests.mappings():
        by_id[entry["item"]].returns.append(UploadRequest.model_validate(entry))
    return files


async def _check(row: Row, service: UploadPreparation) -> Transfer:
    now = service.now()
    result = progress(row, now)
    if result.state != "transferring":
        return result
    try:
        parts = await observed_parts(row, service)
        checked = progress(row, now, parts)
        if checked.state == "ready":
            await assembled(row, service, parts)
        return checked
    except UserDataError as exc:
        if exc.code in ("storage_failed", "storage_missing"):
            result.state = "unconfirmed"
        elif exc.code in (
            "part_changed",
            "upload_mismatch",
            "content_mismatch",
            "not_utf8",
            "type_not_allowed",
        ):
            result.state = "invalid"
        else:
            raise
        result.missing = []
        return result


def visible_versions(subject: str) -> Select[tuple[Item, Version]]:
    held = exists().where(
        Holding.subject == subject,
        Holding.item_id == Item.id,
        Holding.ended_at.is_(None),
        or_(Holding.version_no.is_(None), Holding.version_no == Version.version_no),
    )
    return (
        select(Item, Version)
        .join_from(Item, Version, Version.item_id == Item.id)
        .where(
            held,
            Item.deleted_at.is_(None),
            Item.disabled_at.is_(None),
            Item.purged_at.is_(None),
        )
    )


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
        manifest = file.model_dump(mode="json", exclude_none=True)
        if existing:
            if existing.batch != batch or existing.manifest != manifest:
                raise conflict("upload_changed", "review the original transfer")
            return progress(existing, now)
        if file.base:
            source = visible_versions(subject).where(
                Item.owner_subject == subject,
                Item.id == file.base.material_id,
                Version.version_no == file.base.version_no,
            )
            origin = await db.scalar(source.with_only_columns(Item.content_origin))
            if origin == "output":
                raise refused("output_immutable", "outputs are not revised")
            if origin != "upload":
                raise not_found()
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
            manifest=manifest,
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


async def observed_parts(
    row: Row, service: UploadPreparation, incoming: int | None = None
) -> dict[str, str]:
    """Check the original keys under the item lock. A failed GET is not absence."""
    file = Manifest.model_validate(row.manifest)
    parts = dict(row.parts)
    gap = False
    for i in range(file.count):
        if str(i) in parts or (gap and i != incoming):
            continue
        try:
            content = await service.objects.get(
                f"{root(service.prefix, row)}/parts/{i}"
            )
        except UserDataError as exc:
            if exc.code != "storage_missing":
                raise
            # The web client sends consecutive parts. Also check any specifically
            # requested part before allowing a PUT out of order.
            gap = True
            continue
        if len(content) != min(PART, file.size - i * PART):
            raise conflict("part_changed", "check the staged part")
        parts[str(i)] = hashlib.sha256(content).hexdigest()
    return parts


async def assembled(
    row: Row, service: UploadPreparation, parts: dict[str, str]
) -> bytes:
    file = Manifest.model_validate(row.manifest)
    if len(parts) != file.count:
        raise conflict("upload_incomplete", "read the missing ranges")
    chunks = []
    for index in range(file.count):
        part = await service.objects.get(f"{root(service.prefix, row)}/parts/{index}")
        if hashlib.sha256(part).hexdigest() != parts.get(str(index)):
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
    service: UploadPreparation,
) -> Transfer:
    now = service.now()
    async with db.begin():
        row = await lookup(db, subject, batch, item)
        require_open(row, now)
        file = Manifest.model_validate(row.manifest)
        if not 0 <= index < file.count or len(content) != min(
            PART, file.size - index * PART
        ):
            raise refused("part_invalid", "incorrect range")
        sha = hashlib.sha256(content).hexdigest()
        parts = await observed_parts(row, service, index)
        if prior := parts.get(str(index)):
            if prior != sha:
                raise conflict(
                    "part_changed", "choose the original file or start a separate item"
                )
        else:
            await service.objects.put(
                f"{root(service.prefix, row)}/parts/{index}",
                content,
                "application/octet-stream",
            )
            parts[str(index)] = sha
        row.parts = parts
        if len(parts) == file.count:
            await assembled(row, service, parts)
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
