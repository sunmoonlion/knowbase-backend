"""Prepare a single owner-approved reading. No implicit grant for another kind."""

from uuid import uuid4

from app.domain.processing_order import ProcessingOrder, processing_rules
from app.domain.reading_orders import ProcessingChoice


async def choose(lib, owner, material_id, number, kind):
    items = await lib.processing_items(owner, material_id, number)
    item = next(i for i in items if i.kind == kind)
    return ProcessingChoice(operation=uuid4(), kind=kind, quote=item.quote)


async def claim(runs, material_id, kind="text", version=1, owner="alice"):
    order = next(
        p
        for p in await runs.pending_processing("knowfeed")
        if (p.owner, p.material_id, p.version_no, p.kind)
        == (owner, material_id, version, kind)
    )
    return await runs.issue_processing("knowfeed", order)


def incoming(
    material_id,
    version,
    origin,
    kind,
    *,
    owner="public:disclosure",
    media="application/pdf",
):
    return ProcessingOrder(
        owner=owner,
        material_id=material_id,
        version_no=version,
        handoff=origin.handoff,
        operation=uuid4(),
        kind=kind,
        rule=processing_rules(media)[kind],
    )


async def historical_revision(db, version, kind, value):
    """A newer governance revision for tests of existing pins. No upload grant reuse."""
    from datetime import UTC, datetime
    from uuid import UUID

    from sqlalchemy import update

    from app.domain.user_facts import batch_digest
    from app.domain.user_library import Rendition
    from app.domain.user_readings import Page, TextReading, pages_digest, text_digest
    from app.infrastructure.models.user_data import (
        ApprovedReading,
        UserDataFactRaw,
        UserDataPage,
        UserDataRendition,
        UserDataText,
    )

    key = uuid4()
    if kind == "text":
        body = UserDataText(rendition_id=key, body=value)
        digest = text_digest(TextReading(value))
    elif kind == "pages":
        body = UserDataPage(rendition_id=key, page=1, text=value)
        digest = pages_digest([Page(1, value)])
    else:
        body = UserDataFactRaw(
            id=uuid4(),
            rendition_id=key,
            item_id=UUID(version.material_id),
            version_no=version.version_no,
            ordinal=1,
            label=value.label,
            value=value.value,
            unit=value.unit,
            currency=value.currency,
        )
        digest = batch_digest([value], [])
    at = datetime.now(UTC)
    async with db() as session, session.begin():
        session.add(
            UserDataRendition(
                id=key,
                version_id=UUID(version.id),
                kind=kind,
                rendition_no=2,
                processor="knowfeed",
                processor_version="historical",
                status="ready",
                created_at=at,
                ready_at=at,
                sha256=digest,
                detail={},
            )
        )
        await session.flush()
        session.add(body)
        await session.execute(
            update(ApprovedReading)
            .where(
                ApprovedReading.version_id == UUID(version.id),
                ApprovedReading.kind == kind,
                ApprovedReading.current,
            )
            .values(current=False)
        )
        session.add(
            ApprovedReading(
                rendition_id=key,
                version_id=UUID(version.id),
                kind=kind,
                operation=uuid4(),
                current=True,
                approved_at=at,
            )
        )
    return Rendition(
        str(key),
        version.id,
        kind,
        2,
        "knowfeed",
        "historical",
        "ready",
        at,
        digest,
        current=True,
    )
