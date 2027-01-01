"""Recalculate a pinned public table without processing the original again."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.semantic_catalog import fingerprint
from app.domain.standard_policy import revision
from app.domain.statement_mapping import ACCOUNTS, printed_key
from app.domain.user_data import UserDataError
from app.domain.user_library import PUBLIC_OWNER, Rendition
from app.infrastructure.models.user_data import ApprovedReading
from app.infrastructure.repositories.reading_corrections import corrected
from app.infrastructure.repositories.standard_fields import (
    Evidence,
    Item,
    Raw,
    Table,
    Version,
)
from app.infrastructure.repositories.standard_work import original
from app.infrastructure.repositories.statement_tables import (
    insert_reading,
    policy,
    save_rows,
)
from app.infrastructure.repositories.user_library import item_description


@dataclass(frozen=True)
class Task:
    id: UUID
    publication: UUID
    version_id: UUID
    prior: UUID
    original_digest: str
    table_digest: str
    description_digest: str
    rows_digest: str


@dataclass(frozen=True)
class Outcome:
    state: str
    reason: str | None = None
    result: UUID | None = None


async def valid_source(
    db: AsyncSession, version: Version, item: Item, table: Table
) -> bool:
    root = table.detail.get("source_reading", str(table.id))
    # The processing grant normally ends on delivery. Re-evaluate the actual
    # disclosure basis rather than asking the provider for another grant.
    return bool(
        await db.scalar(
            text("""
        SELECT a.operation FROM reading_attempt a JOIN knowledge_arrival h
          ON h.id=a.arrival AND h.version_id=a.version_id
        JOIN user_data_run_grant g ON g.id=a.grant_id
        WHERE a.version_id=:v AND a.rendition_id::text=:root
          AND a.kind=:kind AND a.withdrawn_at IS NULL
          AND h.owner=:owner AND h.decision<>'review' AND h.sha256=:original
          AND (g.revoked_at IS NULL OR g.revoke_reason='released')
        FOR SHARE OF a,h,g
    """),
            dict(
                v=version.id,
                root=root,
                kind=table.kind,
                owner=item.owner_subject,
                original=version.sha256,
            ),
        )
    )


async def recalculate(db: AsyncSession, task: Task) -> Outcome:
    source = (
        await db.execute(
            select(Item, Version, Table, ApprovedReading)
            .select_from(Version)
            .join(Item, Item.id == Version.item_id)
            .join(Table, Table.version_id == Version.id)
            .join(ApprovedReading, ApprovedReading.rendition_id == Table.id)
            .where(
                Version.id == task.version_id,
                Table.kind == "table",
                Table.status == "ready",
                Item.owner_subject == PUBLIC_OWNER,
                Item.content_origin == "disclosure",
                Item.disabled_at.is_(None),
                Item.purged_at.is_(None),
                Item.deleted_at.is_(None),
                ApprovedReading.current,
            )
            .with_for_update(of=[Item, Version, ApprovedReading])
        )
    ).one_or_none()
    if not source:
        return Outcome("failed", "unavailable")
    item, version, table, approval = source
    if approval.rendition_id != task.prior:
        return Outcome("superseded", "edition_changed")
    doc = item_description(item)
    if (
        item.description_status != "checked"
        or table.sha256 != task.table_digest
        or version.sha256 != task.original_digest
        or fingerprint(doc.as_dict()) != task.description_digest
        or table.detail.get("account_digest") != ACCOUNTS.digest
        or not await valid_source(db, version, item, table)
    ):
        return Outcome("failed", "source_changed")
    if table.detail.get("source_problems"):
        return Outcome("failed", "source_quality")
    first = await db.scalar(
        select(Raw).where(Raw.rendition_id == table.id, Raw.ordinal == 0)
    )
    if not first:
        return Outcome("failed", "original_rows")
    current = await policy(db)
    entry = next((r for r in current.rules if r.operation == task.publication), None)
    if not entry or not entry.available:
        return Outcome("superseded", "rule_changed")
    now = datetime.now(UTC)
    template = Rendition(
        id=str(uuid4()),
        version_id=str(version.id),
        kind="table",
        rendition_no=0,
        processor="knowbase",
        processor_version="standard-recalculation-1",
        status="ready",
        created_at=now,
        ready_at=now,
        detail=dict(
            source_digest=table.detail.get("source_digest"),
            source_reading=table.detail.get("source_reading", str(table.id)),
            source_problems=[],
            previous_reading=str(table.id),
            publication=str(task.publication),
        ),
    )
    try:
        raw = await original(db, Evidence(first, table, item, version))
        if (
            len(raw) != table.detail.get("raw_rows")
            or fingerprint([r.as_dict() for r in raw]) != task.rows_digest
        ):
            return Outcome("failed", "original_rows")
        result, mapped = current.render(template, raw, doc)
    except UserDataError as error:
        return Outcome("failed", error.code)
    if result.detail["quality"] and result.detail["quality_passed"] is not True:
        return Outcome("failed", "balance")
    key = entry.rule.keys()[0]
    anchors = {
        n
        for n, r in enumerate(raw)
        if entry.rule.applies(r, doc) and printed_key(r) == key
    }
    covered = {
        v.derived_from[0] for v in mapped.facts if v.rule == revision(task.publication)
    }
    if not anchors or not anchors.issubset(covered):
        return Outcome("failed", "mapping")
    new = await insert_reading(db, result)
    await save_rows(
        db, new, item.id, version.version_no, item.subject_code, raw, mapped
    )
    approval.current = False
    await db.flush()
    db.add(
        ApprovedReading(
            rendition_id=new.id,
            version_id=version.id,
            kind="table",
            operation=task.id,
            current=True,
            approved_at=now,
        )
    )
    await db.flush()
    await corrected(db, task.id, version.id, table.id, new.id, kind="table")
    return Outcome("applied", result=new.id)
