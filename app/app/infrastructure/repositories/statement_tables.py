"""The only path storing a table and its raw and standardized observations."""

import uuid

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.chart_of_accounts import CHART_VERSION
from app.domain.standard_policy import Effective, Policy, revision
from app.domain.standard_trial import Draft
from app.domain.statement_mapping import RULE, Mapped
from app.domain.user_data import not_found
from app.domain.user_facts import RawFact
from app.domain.user_library import PUBLIC_OWNER, Rendition
from app.infrastructure.models.user_data import (
    UserDataFact,
    UserDataFactRaw,
    UserDataItem,
    UserDataRendition,
    UserDataVersion,
)
from app.infrastructure.repositories import standard_meanings


async def current_rule(db: AsyncSession) -> str:
    head = await db.scalar(
        text("SELECT operation FROM standard_revision_log ORDER BY serial DESC LIMIT 1")
    )
    return revision(head) if head else RULE


async def advance(db: AsyncSession, operation: uuid.UUID, previous: str) -> None:
    await db.execute(
        text("""
        INSERT INTO standard_revision_log(operation,previous) VALUES(:op,:previous)
    """),
        dict(op=operation, previous=previous),
    )


async def policy(db: AsyncSession) -> Policy:
    rows = await db.execute(
        text("""
        SELECT p.operation,w.receipt
        FROM standard_publication p JOIN standard_work w ON w.operation=p.change
        JOIN standard_revision_log l ON l.operation=p.operation
        WHERE p.reversed_by IS NULL ORDER BY l.serial
    """)
    )
    entries: list[Effective] = []
    items = rows.all()
    if items:
        live = await standard_meanings.active(db)
        for operation, receipt in items:
            draft = Draft.model_validate(receipt)
            entries.append(
                Effective(
                    operation,
                    draft.rule,
                    standard_meanings.valid(live, draft.rule, draft.meaning),
                )
            )
    return Policy(await current_rule(db), tuple(entries))


async def for_item(db: AsyncSession, item: UserDataItem) -> Policy:
    if item.owner_subject == PUBLIC_OWNER and item.content_origin == "disclosure":
        return await policy(db)
    return Policy()


async def lock_policy(db: AsyncSession, *, writing: bool = False) -> None:
    # Writers of drafts/releases take the exclusive counterpart before reading
    # the affected set. No arriving or recomputed table can cross that boundary.
    await db.execute(text("SELECT pg_advisory_xact_lock_shared(4909,3)"))
    await db.execute(
        text(
            "SELECT pg_advisory_xact_lock(4912,1)"
            if writing
            else "SELECT pg_advisory_xact_lock_shared(4912,1)"
        )
    )


async def insert_reading(
    session: AsyncSession, rendition: Rendition
) -> UserDataRendition:
    vid = uuid.UUID(rendition.version_id)
    version = await session.get(UserDataVersion, vid, with_for_update=True)
    if version is None:
        raise not_found("version")
    latest = await session.scalar(
        select(func.max(UserDataRendition.rendition_no)).where(
            UserDataRendition.version_id == vid,
            UserDataRendition.kind == rendition.kind,
        )
    )
    row = UserDataRendition(
        id=uuid.UUID(rendition.id),
        version_id=vid,
        kind=rendition.kind,
        rendition_no=(latest or 0) + 1,
        processor=rendition.processor,
        processor_version=rendition.processor_version,
        status=rendition.status,
        sha256=rendition.sha256,
        detail=dict(rendition.detail),
        created_at=rendition.created_at,
        ready_at=rendition.ready_at,
    )
    session.add(row)
    await session.flush()

    return row


async def save_rows(
    session: AsyncSession,
    row: UserDataRendition,
    item: uuid.UUID,
    version_no: int,
    subject_code: str | None,
    raw: list[RawFact],
    mapped: Mapped,
) -> None:
    session.add_all(
        UserDataFactRaw(
            id=uuid.uuid4(),
            rendition_id=row.id,
            item_id=item,
            version_no=version_no,
            ordinal=n,
            label=r.label,
            value=r.value,
            unit=r.unit,
            unit_source=r.unit_source,
            label_parts=[list(part) for part in r.label_parts] or None,
            mapping_issue=mapped.issues.get(n),
            currency=r.currency,
            period_end=r.period_end,
            duration=r.duration,
            consolidation=r.consolidation,
            statement_label=r.statement_label,
            page=r.page,
            row_no=r.row_no,
            sheet=r.sheet,
            cell=r.cell,
        )
        for n, r in enumerate(raw)
    )
    session.add_all(
        UserDataFact(
            id=uuid.uuid4(),
            rendition_id=row.id,
            item_id=item,
            version_no=version_no,
            subject_code=subject_code,
            chart_version=CHART_VERSION,
            code=f.code,
            value=f.value,
            currency=f.currency,
            period_end=f.period_end,
            duration=f.duration,
            consolidation=f.consolidation,
            derived_from=list(f.derived_from),
            rule=f.rule,
            page=f.page,
        )
        for f in mapped.facts
    )
    await session.flush()
