"""Pin the actual rows released to a task, including explicit historical references."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.user_data import conflict, not_found
from app.domain.user_facts import FactRow


async def evidence(
    db: AsyncSession,
    grant: UUID,
    subject: str,
    material: UUID,
    version: int,
    sha256: str,
    facts: tuple[FactRow, ...],
) -> dict[str, object]:
    first = facts[0]
    args = dict(
        g=grant, s=subject, k=material, v=version, sha=sha256, n=first.rendition_no
    )
    pin = (
        await db.execute(
            text("""
      SELECT t.sha256, p.current, gi.basis
      FROM user_data_run_grant_item gi
      JOIN user_data_item i ON i.id=gi.item_id
      JOIN user_data_version v ON v.item_id=i.id AND v.version_no=gi.version_no
      JOIN user_data_rendition t ON t.version_id=v.id
      JOIN approved_reading p ON p.rendition_id=t.id
      WHERE gi.grant_id=:g AND gi.item_id=:k AND gi.version_no=:v AND v.sha256=:sha
        AND t.rendition_no=:n AND t.kind='table' AND t.status='ready'
        AND i.disabled_at IS NULL AND i.purged_at IS NULL AND i.deleted_at IS NULL
      FOR SHARE OF i,v,p,t
    """),
            args,
        )
    ).one_or_none()
    if not pin or pin.current != (first.reading_status == "current"):
        raise conflict("reading_changed", "Verify the approved table again")
    data: dict[str, object] = dict(
        kind="run_facts",
        layer=first.layer,
        rendition=dict(
            kind="table", rendition_no=first.rendition_no, sha256=pin.sha256
        ),
        ids=[fact.ref for fact in facts],
    )
    if pin.basis == "reference":
        holding = await db.scalar(
            text("""
            SELECT id FROM user_data_holding
            WHERE subject=:s AND item_id=:k AND basis='reference' AND ended_at IS NULL
              AND holding_covers(version_no,revoked_versions,:v)
            ORDER BY created_at,id LIMIT 1 FOR SHARE
        """),
            args,
        )
        if not holding:
            raise not_found("reference")
        data["holding"] = str(holding)
    return data
