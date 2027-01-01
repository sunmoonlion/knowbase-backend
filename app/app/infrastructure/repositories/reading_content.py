"""Read the immutable text or page set within an existing transaction."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.fact_needs import FactKey
from app.domain.statement_quality import Review, delivery_review
from app.domain.user_readings import Page, TextReading, pages_digest, text_digest
from app.infrastructure.models.user_data import UserDataPage, UserDataText
from app.infrastructure.repositories.standard_fields import (
    Item,
    Table,
    Version,
    stored_rows,
    stored_values,
)
from app.infrastructure.repositories.standard_meanings import traces


async def body(db: AsyncSession, rendition: UUID) -> TextReading | None:
    row = await db.get(UserDataText, rendition)
    return TextReading(row.body, row.title, row.published_on) if row else None


async def pages(
    db: AsyncSession, rendition: UUID, first: int | None = None, last: int | None = None
) -> list[Page]:
    query = select(UserDataPage.page, UserDataPage.text).where(
        UserDataPage.rendition_id == rendition
    )
    if first is not None:
        query = query.where(UserDataPage.page >= first)
    if last is not None:
        query = query.where(UserDataPage.page <= last)
    rows = await db.execute(query.order_by(UserDataPage.page))
    return [Page(n, t) for n, t in rows]


async def review(
    db: AsyncSession,
    item: Item,
    version: Version,
    reading: Table,
    key: FactKey | None = None,
) -> Review:
    """Check the same evidence for supply receipts and task resolution."""
    if (
        not reading.sha256
        or reading.version_id != version.id
        or version.item_id != item.id
    ):
        return "evidence", ()
    if reading.kind == "table":
        raw, issues = await stored_rows(db, reading, item, version)
        values = await stored_values(db, reading, item, version)
        relevant = {
            v.rule
            for v in values
            if not key
            or (
                v.period_end == key.period_end
                and v.consolidation == key.consolidation
                and v.duration == key.duration
                and v.code in key.codes
            )
        }
        if any(not item.available for item in (await traces(db, relevant)).values()):
            return "mapping", ()
        return delivery_review(reading.detail, raw, values, issues, key)
    if reading.kind == "text":
        content = await body(db, reading.id)
        if content and text_digest(content) == reading.sha256:
            return None, ()
    if reading.kind == "pages":
        rows = await pages(db, reading.id)
        if rows and pages_digest(rows) == reading.sha256:
            return None, ()
    return "evidence", ()
