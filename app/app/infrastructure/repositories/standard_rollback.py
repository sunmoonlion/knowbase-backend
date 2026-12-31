"""Withdraw one rule without rewinding subsequent independent publications."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.semantic_catalog import fingerprint
from app.domain.standard_policy import Policy
from app.domain.standard_release import Restoration, Rollback, Summary
from app.domain.statement_mapping import ACCOUNTS, Mapped
from app.domain.statement_quality import assessment
from app.domain.user_data import UserDataError, conflict
from app.domain.user_facts import RawFact, StandardFact
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.models.user_data import ApprovedReading
from app.infrastructure.repositories.reading_corrections import corrected
from app.infrastructure.repositories.standard_fields import (
    Item,
    Raw,
    Standard,
    Table,
    Version,
    source_row,
)
from app.infrastructure.repositories.standard_recalculation import valid_source
from app.infrastructure.repositories.statement_tables import advance, policy
from app.infrastructure.repositories.user_library import item_description


@dataclass(frozen=True)
class Choice:
    version: UUID
    current: UUID
    replacement: UUID | None
    digest: str
    display: Restoration


@dataclass(frozen=True)
class Plan:
    preview: Rollback
    choices: list[Choice]


async def rows(
    db: AsyncSession, table: Table, item: Item, version: Version
) -> tuple[list[RawFact], dict[int, str]]:
    records = (
        await db.scalars(
            select(Raw)
            .where(
                Raw.rendition_id == table.id,
                Raw.item_id == item.id,
                Raw.version_no == version.version_no,
            )
            .order_by(Raw.ordinal)
            .with_for_update(read=True)
        )
    ).all()
    if len(records) != table.detail.get("raw_rows") or any(
        r.ordinal != i for i, r in enumerate(records)
    ):
        return [], {}
    return [source_row(r) for r in records], {
        r.ordinal: r.mapping_issue for r in records if r.mapping_issue
    }


async def matches(
    db: AsyncSession, table: Table, item: Item, version: Version, expected: Mapped
) -> bool:
    stored = (
        await db.scalars(
            select(Standard)
            .where(
                Standard.rendition_id == table.id,
                Standard.item_id == item.id,
                Standard.version_no == version.version_no,
                Standard.subject_code == item.subject_code,
            )
            .with_for_update(read=True)
        )
    ).all()
    if len(stored) != len(expected.facts) or len(stored) != table.detail.get(
        "standard_rows"
    ):
        return False
    return {
        StandardFact(
            v.code,
            v.value,
            v.period_end,
            v.duration,
            v.consolidation,
            tuple(v.derived_from),
            v.rule,
            v.currency,
            v.page,
        )
        for v in stored
    } == set(expected.facts)


async def safe_table(
    db: AsyncSession, remaining: Policy, item: Item, version: Version, current: Table
) -> Table | None:
    if item.description_status != "checked" or current.detail.get("source_problems"):
        return None
    raw, _ = await rows(db, current, item, version)
    if not raw:
        return None
    try:
        expected = remaining.map(raw, item_description(item))
    except UserDataError:
        return None
    quality = assessment(raw, expected.facts)
    if not expected.facts or (
        quality["quality"] and quality["quality_passed"] is not True
    ):
        return None
    # Require the very same processing attempt. Do not borrow another grant,
    # edition, or disclosure just because it has an equal value.
    root = current.detail.get("source_reading", str(current.id))
    candidates = await db.scalars(
        select(Table)
        .join(ApprovedReading)
        .where(
            Table.version_id == version.id,
            Table.kind == "table",
            Table.status == "ready",
            Table.rendition_no <= current.rendition_no,
        )
        .order_by(Table.rendition_no.desc())
        .with_for_update(of=[Table, ApprovedReading])
    )
    for table in candidates:
        if (
            table.detail.get("source_reading", str(table.id)) != root
            or table.detail.get("account_digest") != ACCOUNTS.digest
            or table.detail.get("source_problems")
        ):
            continue
        candidate, issues = await rows(db, table, item, version)
        if (
            candidate == raw
            and issues == expected.issues
            and await matches(db, table, item, version, expected)
        ):
            return table
    return None


async def inspect(db: AsyncSession, summary: Summary, offset: int = 0) -> Plan:
    if summary.reversed_by:
        raise conflict("standard_changed", "The rule has already been withdrawn")
    original = await policy(db)
    remaining = Policy(
        original.base,
        tuple(e for e in original.rules if e.operation != summary.publication),
    )
    affected = await db.execute(
        select(Item, Version, Table)
        .select_from(Version)
        .join(Item, Item.id == Version.item_id)
        .join(Table, Table.version_id == Version.id)
        .join(ApprovedReading, ApprovedReading.rendition_id == Table.id)
        .where(
            Table.kind == "table",
            ApprovedReading.current,
            Table.detail.contains({"mapping_sources": [str(summary.publication)]}),
        )
        .order_by(Item.id, Version.id)
        .with_for_update(of=[Item, Version, ApprovedReading])
    )
    choices = []
    for item, version, table in affected:
        visible = (
            item.owner_subject == PUBLIC_OWNER
            and item.content_origin == "disclosure"
            and not (item.disabled_at or item.purged_at or item.deleted_at)
            and await valid_source(db, version, item, table)
        )
        safe = (
            await safe_table(db, remaining, item, version, table) if visible else None
        )
        entry = Restoration(
            name=item.name if visible else None,
            material=item.id if visible else None,
            version=version.version_no if visible else None,
            edition=table.rendition_no if visible else None,
            replacement=safe.rendition_no if safe else None,
            outcome="keep" if safe == table else "restore" if safe else "waiting",
        )
        stamp = fingerprint(
            [
                str(version.id),
                version.sha256,
                str(table.id),
                table.sha256,
                str(safe.id) if safe else None,
                entry.model_dump(mode="json"),
                item_description(item).as_dict() if visible else None,
            ]
        )
        choices.append(
            Choice(version.id, table.id, safe.id if safe else None, stamp, entry)
        )
    scope = fingerprint(
        [summary.model_dump(mode="json"), original.base, [c.digest for c in choices]]
    )
    return Plan(
        Rollback(
            publication=summary.publication,
            last=summary.last,
            base=original.base,
            scope=scope,
            items=[c.display for c in choices[offset : offset + 20]],
            more=len(choices) > offset + 20,
            restore=sum(c.display.outcome == "restore" for c in choices),
            waiting=sum(c.display.outcome == "waiting" for c in choices),
            keep=sum(c.display.outcome == "keep" for c in choices),
            pending=summary.pending,
            sent=summary.sent,
        ),
        choices,
    )


async def apply(db: AsyncSession, plan: Plan, operation: UUID) -> None:
    preview = plan.preview
    await advance(db, operation, preview.base)
    args = dict(pub=preview.publication, op=operation)
    await db.execute(
        text("""
        UPDATE standard_publication SET reversed_by=:op WHERE operation=:pub
    """),
        args,
    )
    await db.execute(
        text("""
        UPDATE standard_recalculation SET state='superseded',reason='rule_changed',
            completed_at=clock_timestamp() WHERE publication=:pub AND state='pending'
    """),
        args,
    )
    for c in plan.choices:
        values = dict(
            op=operation,
            version=c.version,
            prior=c.current,
            new=c.replacement,
            outcome=c.display.outcome,
        )
        await db.execute(
            text("""
            INSERT INTO standard_restoration(
                operation,version_id,prior,replacement,outcome)
            VALUES(:op,:version,:prior,:new,:outcome)
        """),
            values,
        )
        if c.current != c.replacement:
            await db.execute(
                text("""
                UPDATE approved_reading SET current=false WHERE rendition_id=:prior
            """),
                values,
            )
            if c.replacement:
                await db.execute(
                    text("""
                    UPDATE approved_reading SET current=true WHERE rendition_id=:new
                """),
                    values,
                )
            await corrected(db, operation, c.version, c.current, c.replacement)
