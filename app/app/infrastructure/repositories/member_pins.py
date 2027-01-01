"""Only original rows returned within the authorized version can carry a fact."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.library_reader import MemberPin, MemberSet, ReadingPage
from app.domain.user_data import not_found


async def pin_members(db: AsyncSession, version: UUID, page: ReadingPage) -> None:
    release = (
        await db.execute(
            text("""
        SELECT r.operation,r.policy,r.digest,r.receipt,c.label,
               r.mapping->'columns' AS slots
          FROM knowledge_arrival a
          JOIN data_case d ON d.source_id=a.id AND d.source_state='member_review'
          LEFT JOIN knowledge_member_review r
            ON r.version_id=a.version_id AND r.confirmed
          LEFT JOIN semantic_concept c
            ON c.source='knowbase.member' AND c.revision=r.policy
            AND c.code=r.receipt->>'kind'
         WHERE a.version_id=:version
    """),
            dict(version=version),
        )
    ).one_or_none()
    if not release:
        return
    if not release.operation:
        page.members = "pending"
        return
    receipt = release.receipt
    if receipt["sheet"] != page.sheet:
        return
    if not release.label:
        raise not_found("member")
    lower, upper = (
        await db.execute(
            text("""
        SELECT min(observed_at),max(observed_at) FROM knowledge_member
        WHERE version_id=:version
    """),
            dict(version=version),
        )
    ).one()
    page.members = MemberSet(
        value_column=release.slots["value"],
        unit_column=release.slots["unit"],
        kind=receipt["kind"],
        label=release.label,
        policy=release.policy,
        digest=release.digest,
        total=receipt["total"],
        empty=receipt["empty"],
        omitted=receipt["omitted"],
        first=lower,
        last=upper,
    )
    positions = {row.number: row for row in page.rows}
    pins = await db.execute(
        text("""
        SELECT m.id,m.fact_id,m.position, m.observed_at,
             m.evidence->>'value' AS value,m.evidence->>'unit' AS unit,
             m.previous IS NOT NULL AND m.evidence->'value' IS DISTINCT FROM
                 p.evidence->'value' AS corrected
          FROM knowledge_member m LEFT JOIN knowledge_member p ON p.id=m.previous
         WHERE m.version_id=:version AND m.sheet=:sheet AND m.operation=:op
           AND m.position=ANY(CAST(:positions AS int[]))
    """),
        dict(
            version=version,
            sheet=page.sheet,
            op=release.operation,
            positions=list(positions),
        ),
    )
    for pin in pins:
        row = positions[pin.position]
        value, unit = page.members.value_column, page.members.unit_column
        if (
            max(value, unit) >= len(row.values)
            or value == unit
            or row.values[value] != (pin.value or "")
            or row.values[unit] != pin.unit
        ):
            raise not_found("member")
        row.member = MemberPin(
            id=pin.id,
            fact=pin.fact_id,
            observed_at=pin.observed_at,
            empty=pin.value is None,
            corrected=pin.corrected,
        )
    if any(r.member is None for r in positions.values()):
        raise not_found("member")
