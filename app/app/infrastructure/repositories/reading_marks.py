"""A read receipt proves the original coordinates. It cannot restore a lost holding."""

from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    NotFoundError,
    ValidationError,
)
from app.domain.library_reader import ReadingPin
from app.domain.reading_marks import Anchor, Decision, Edit, Locate, Mark, MarkReceipt
from app.infrastructure.models.reading_mark import ReadingMarkRecord as Record
from app.infrastructure.models.user_data import UserDataRead
from app.infrastructure.repositories.library_search import lock_materials


async def list_for(
    db: AsyncSession, subject: str, item_id: UUID, version_no: int
) -> list[Mark]:
    rows = await db.scalars(
        select(Record)
        .filter_by(subject=subject, item_id=item_id, version_no=version_no)
        .where(Record.anchor.is_not(None))
        .order_by(Record.mark_id)
    )
    return [
        Mark.model_validate(
            dict(**row.anchor, mark_id=row.mark_id, revision=row.revision)
        )
        for row in rows
        if row.anchor
    ]


async def receipt(db: AsyncSession, subject: str, operation: UUID) -> MarkReceipt:
    row = await db.get(Record, (subject, operation))
    if not row:
        raise NotFoundError()
    return MarkReceipt.model_validate(row)


async def _locate(
    db: AsyncSession, subject: str, req: Locate
) -> tuple[UUID, int, UUID, Anchor]:
    event = await db.get(UserDataRead, req.read_id)
    if (
        not event
        or event.reader != subject
        or not event.reading
        or not event.version_no
    ):
        raise NotFoundError()
    scope = event.reading
    held = await lock_materials(db, subject, [(event.item_id, event.version_no)])
    if not any(
        str(h.id) == scope.get("holding") and h.sha256 == event.sha256 for h in held
    ):
        raise NotFoundError()
    numbers = scope.get("returned")
    lengths = scope.get("lengths")
    if not isinstance(numbers, list) or req.number not in numbers:
        raise ValidationError(code="locator_invalid")
    if req.end is not None and (
        not isinstance(lengths, list)
        or len(lengths) != len(numbers)
        or req.end > lengths[numbers.index(req.number)]
    ):
        raise ValidationError(code="locator_invalid")
    pin = (
        ReadingPin.model_validate(scope["rendition"])
        if scope.get("rendition")
        else None
    )
    point = Anchor(
        kind=req.action,
        sha256=event.sha256,
        rendition=pin,
        sheet=int(str(scope["sheet"])),
        number=req.number,
        start=req.start,
        end=req.end,
        note=req.note,
    )
    key = uuid4()
    if req.action == "position":
        source = pin.model_dump_json() if pin else "source"
        key = uuid5(
            NAMESPACE_URL,
            f"reading:{event.item_id}/{event.version_no}/{source}/{point.sheet}",
        )
    return event.item_id, event.version_no, key, point


async def save(db: AsyncSession, subject: str, req: Decision) -> MarkReceipt:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
        {"key": "kb-marks:" + subject},
    )
    digest = sha256(req.model_dump_json().encode()).hexdigest()
    replay = await db.get(Record, (subject, req.operation))
    if replay:
        if replay.digest != digest:
            raise ConcurrencyConflictError(code="operation_changed")
        return MarkReceipt.model_validate(replay)
    if isinstance(req, Locate):
        item, version, key, point = await _locate(db, subject, req)
    else:
        key = req.mark_id
    old = await db.scalar(
        select(Record)
        .filter_by(subject=subject, mark_id=key)
        .where(Record.anchor.is_not(None))
    )
    if (old.revision if old else 0) != req.expected:
        raise ConcurrencyConflictError(code="mark_changed")
    if not isinstance(req, Locate):
        if not old or not old.anchor:
            raise NotFoundError()
        item, version = old.item_id, old.version_no
        point = Anchor.model_validate(old.anchor)
        if isinstance(req, Edit):
            if point.kind != "highlight":
                raise ValidationError()
            point.note = req.note
        elif point.kind == "position":
            raise ValidationError()
    if old:
        old.anchor = None
    record = Record(
        subject=subject,
        operation=req.operation,
        digest=digest,
        item_id=item,
        version_no=version,
        mark_id=key,
        revision=req.expected + 1,
        action=req.action,
        anchor=None if req.action == "remove" else point.model_dump(mode="json"),
    )
    db.add(record)
    result = MarkReceipt.model_validate(record)
    await db.commit()
    return result
