"""Share the original position checks with bookmarks. Never resolve a nearby version."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from pydantic import ValidationError as InvalidPin
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    NotFoundError,
    ValidationError,
)
from app.domain.library_reader import ReadingPin
from app.domain.reading_reference import (
    Coordinates,
    FactPin,
    ReadingOffer,
    ReadingReference,
    ReferenceReceipt,
)
from app.infrastructure.models.reading_reference import ReadingOfferRecord as Record
from app.infrastructure.models.user_data import (
    ApprovedReading,
    UserDataFact,
    UserDataFactRaw,
    UserDataRead,
    UserDataRendition,
    UserDataVersion,
)
from app.infrastructure.repositories.library_search import lock_materials
from app.infrastructure.repositories.restrictions import permitted_reading


async def position(db: AsyncSession, subject: str, req: Coordinates) -> UserDataRead:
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
    if not isinstance(numbers, list) or req.number not in numbers:
        raise ValidationError(code="locator_invalid")
    if "members" in scope:
        members = scope["members"]
        if not isinstance(members, dict) or not await db.scalar(
            text("""
           SELECT 1 FROM knowledge_member m
           JOIN user_data_version v ON v.id=m.version_id
           WHERE v.item_id=:item AND v.version_no=:version AND m.sheet=:sheet
             AND m.position=:row AND CAST(m.id AS text)=:member
        """),
            dict(
                item=event.item_id,
                version=event.version_no,
                sheet=scope.get("sheet"),
                row=req.number,
                member=members.get(str(req.number)),
            ),
        ):
            raise NotFoundError()
    lengths = scope.get("lengths")
    if req.end is not None and (
        not isinstance(lengths, list)
        or len(lengths) != len(numbers)
        or req.end > lengths[numbers.index(req.number)]
    ):
        raise ValidationError(code="locator_invalid")
    return event


def source_pin(scope: dict[str, object]) -> ReadingPin | None:
    if scope.get("kind") not in ("lines", "pages", "table"):
        raise ValidationError(code="locator_invalid")
    return (
        ReadingPin.model_validate(scope["rendition"])
        if scope.get("rendition")
        else None
    )


def _selection(
    scope: dict[str, object], req: ReadingOffer
) -> ReadingPin | FactPin | None:
    if scope.get("kind") != "facts":
        if req.row_id is not None:
            raise ValidationError(code="locator_invalid")
        return source_pin(scope)
    # Only the original response binds the displayed number to an immutable row.
    ids, numbers, revision = (
        scope.get("ids"),
        scope.get("returned"),
        scope.get("rendition"),
    )
    if (
        not req.row_id
        or req.start is not None
        or not isinstance(ids, list)
        or not isinstance(numbers, list)
        or len(ids) != len(numbers)
        or numbers.count(req.number) != 1
        or ids[numbers.index(req.number)] != str(req.row_id)
    ):
        raise ValidationError(code="locator_invalid")
    if not isinstance(revision, dict):
        raise NotFoundError()
    try:
        return FactPin.model_validate(
            {**revision, "row_id": req.row_id, "layer": scope.get("layer")}
        )
    except InvalidPin as exc:
        raise NotFoundError() from exc


async def _resolve(db: AsyncSession, subject: str, record: Record) -> ReadingReference:
    req = ReadingOffer.model_validate(record.point)
    event = await position(db, subject, req)
    assert event.version_no and event.reading
    pin = _selection(event.reading, req)
    if pin:
        check = (
            select(UserDataRendition.id)
            .join(ApprovedReading)
            .join(UserDataVersion, UserDataVersion.id == UserDataRendition.version_id)
            .where(
                UserDataVersion.item_id == event.item_id,
                UserDataVersion.version_no == event.version_no,
                UserDataVersion.sha256 == event.sha256,
                permitted_reading(),
                UserDataRendition.kind == pin.kind,
                UserDataRendition.rendition_no == pin.rendition_no,
                UserDataRendition.sha256 == pin.sha256,
                UserDataRendition.status == "ready",
            )
            .with_for_update(read=True)
        )
        if isinstance(pin, FactPin):
            fact = UserDataFact if pin.layer == "standard" else UserDataFactRaw
            check = check.join(fact, fact.rendition_id == UserDataRendition.id).where(
                fact.id == pin.row_id,
                fact.item_id == event.item_id,
                fact.version_no == event.version_no,
            )
        if not await db.scalar(check):
            raise NotFoundError()
    if record.withdrawn_at or record.expires_at <= datetime.now(UTC):
        raise NotFoundError()
    kind = event.reading.get("kind")
    sheet = event.reading.get("sheet")
    if kind not in ("lines", "table", "pages", "facts"):
        raise NotFoundError()
    if kind == "facts":
        if sheet is not None:
            raise NotFoundError()
    elif type(sheet) is not int:
        raise NotFoundError()
    return ReadingReference(
        reference=record.reference,
        purpose=req.purpose,
        material_id=event.item_id,
        version_no=event.version_no,
        sha256=event.sha256,
        rendition=pin,
        kind=kind,
        sheet=sheet,
        number=req.number,
        start=req.start,
        end=req.end,
        expires_at=record.expires_at,
    )


async def issue(db: AsyncSession, subject: str, req: ReadingOffer) -> ReferenceReceipt:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:id,0))"),
        {"id": "kb-reading:" + subject + ":" + str(req.operation)},
    )
    point = req.model_dump(mode="json")
    row = await db.get(Record, (subject, req.operation))
    if row:
        if ReadingOffer.model_validate(row.point) != req:
            raise ConcurrencyConflictError(code="reading_operation_changed")
        return ReferenceReceipt.model_validate(row)
    row = Record(
        subject=subject,
        operation=req.operation,
        reference=uuid4(),
        point=point,
        expires_at=datetime.now(UTC) + timedelta(minutes=15),
    )
    await _resolve(db, subject, row)
    receipt = ReferenceReceipt.model_validate(row)
    db.add(row)
    await db.commit()
    return receipt


async def receipt(
    db: AsyncSession, subject: str, operation: UUID, *, withdraw: bool = False
) -> ReferenceReceipt:
    row = await db.get(Record, (subject, operation), with_for_update=withdraw)
    if not row:
        raise NotFoundError()
    if withdraw and not row.withdrawn_at:
        row.withdrawn_at = datetime.now(UTC)
        await db.commit()
    return ReferenceReceipt.model_validate(row)


async def resolve(db: AsyncSession, subject: str, reference: UUID) -> ReadingReference:
    record = await db.scalar(
        select(Record)
        .filter_by(subject=subject, reference=reference)
        .with_for_update(read=True)
    )
    if record is None:
        raise NotFoundError()
    return await _resolve(db, subject, record)
