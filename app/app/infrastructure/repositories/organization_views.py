"""Owner-only recovery. A receipt never authorizes another delivery of text."""

from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.library_organization import (
    Automatic,
    Decision,
    Overview,
    Receipt,
    Setting,
    Work,
)
from app.domain.organization_delivery import (
    Candidates,
    Excerpt,
    Offer,
    Order,
    OrganizationUsage,
    Result,
)
from app.domain.user_data import UserDataError, conflict, not_found
from app.infrastructure.repositories.organization_source import resolve, selection_of


async def receipt(
    db: AsyncSession, owner: str, operation: UUID, signature: str | None = None
) -> Receipt | None:
    row = (
        (
            await db.execute(
                text("""
        SELECT * FROM organization_action WHERE operation=:op AND owner=:owner
    """),
                dict(op=operation, owner=owner),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        if signature:
            return None
        raise not_found("operation")
    if signature and row["signature"] != signature:
        raise conflict("operation_changed", "Check the original operation")
    return Receipt.model_validate({k: row[k] for k in Receipt.model_fields})


async def setting(db: AsyncSession, owner: str) -> tuple[int, Setting | None]:
    row = (
        await db.execute(
            text("""
       SELECT revision,scope,price,active_from,ceiling,
          (SELECT COALESCE(sum(w.held),0) FROM organization_work w
            WHERE w.owner=s.owner AND w.setting=s.revision) AS held
       FROM organization_setting s WHERE owner=:owner AND ended_at IS NULL
    """),
            dict(owner=owner),
        )
    ).one_or_none()
    if not row or not row.scope:
        return (row.revision if row else 0), None
    return row.revision, Setting(
        scope=Automatic.model_validate(row.scope),
        since=row.active_from,
        price=Offer.model_validate(row.price),
        ceiling=str(row.ceiling),
        held=str(row.held),
    )


def metered(result: Result) -> OrganizationUsage:
    return OrganizationUsage.model_validate(
        result.model_dump(include=set(OrganizationUsage.model_fields))
    )


async def reading_bills(
    db: AsyncSession, owner: str, receipts: list[UUID]
) -> dict[UUID, dict[str, str]]:
    """Only a confirmed charge on the original personal turn is navigable."""
    if not receipts:
        return {}
    rows = await db.execute(
        text("""
        SELECT w.read_id,w.id,w.task_id,w.setting,w.result
        FROM organization_work w
        JOIN user_data_read r ON r.id=w.read_id AND r.beneficiary=w.owner
        JOIN user_data_version v ON v.id=w.version_id AND v.item_id=r.item_id
          AND v.version_no=r.version_no AND v.sha256=r.sha256
        WHERE w.owner=:owner AND w.read_id=ANY(CAST(:ids AS uuid[]))
          AND r.reading->>'operation'=w.id::text AND r.reading->>'task'=w.task_id::text
          AND w.result->>'billing_reference' IS NOT NULL
        """),
        dict(owner=owner, ids=receipts),
    )
    bills: dict[UUID, dict[str, str]] = {}
    for receipt_id, operation, task, setting_no, raw in rows:
        try:
            usage = OrganizationUsage.model_validate(raw)
        except ValidationError:
            # A cleared or inconsistent receipt cannot establish a charge.
            continue
        if (
            usage.operation_id == operation
            and usage.task_id == task
            and usage.revision == (setting_no or 0)
            and usage.billing_reference
        ):
            bills[receipt_id] = dict(
                currency=usage.currency, billing_reference=str(usage.billing_reference)
            )
    return bills


async def _one(db: AsyncSession, owner: str, row: RowMapping, detail: bool) -> Work:
    order = Order.model_validate(row["request"]) if row["request"] else None
    result = OrganizationUsage.model_validate(row["result"]) if row["result"] else None
    decisions: list[Decision] = []
    evidence: dict[int, str] = {}
    candidates = None
    current = False
    if detail and order and row["candidates"] and row["revoked_at"] is None:
        try:
            source = await resolve(
                db, owner, selection_of(order.pin), holding=row["holding_id"]
            )
        except UserDataError:
            source = None
        if (
            source
            and source.pin.reading == order.pin.reading
            and source.pin.digest == order.pin.digest
            and source.pin.excerpt == order.pin.excerpt
        ):
            current = source.pin == order.pin
            lines = Excerpt(receipt=row["read_id"], text=source.body).lines(order.pin)
            candidates = Candidates.model_validate(row["candidates"])
            evidence = {item.line: lines[item.line] for item in candidates.items}
            decisions = [
                Decision.model_validate(r)
                for r in (
                    await db.execute(
                        text("""
                SELECT position,adopted FROM organization_action
                WHERE work=:id AND owner=:owner AND position IS NOT NULL
                   ORDER BY position
            """),
                        dict(id=row["id"], owner=owner),
                    )
                ).mappings()
            ]
    return Work(
        id=row["id"],
        material=row["material"],
        name=row["name"],
        held=str(row["held"]),
        read_id=row["read_id"],
        version=row["version_no"],
        created=row["created_at"],
        setting=row["setting"],
        state=row["state"],
        reason=row["reason"],
        withdrawn=row["revoked_at"] is not None,
        task=row["task_id"],
        pin=order.pin if order else None,
        price=Offer.model_validate(row["price"]) if row["price"] else None,
        result=result,
        candidates=candidates,
        revision=await revision(db, owner, row["version_id"]) if detail else None,
        current=current,
        evidence=evidence,
        decisions=decisions,
    )


async def revision(db: AsyncSession, owner: str, version: UUID) -> int:
    return int(
        await db.scalar(
            text("""
        SELECT count(*) FROM organization_action a
           JOIN organization_work w ON a.work=w.id
         WHERE w.owner=:owner AND w.version_id=:v AND a.position IS NOT NULL
    """),
            dict(owner=owner, v=version),
        )
        or 0
    )


async def overview(
    db: AsyncSession,
    owner: str,
    *,
    work: UUID | None = None,
    after: UUID | None = None,
) -> Overview:
    number, active = await setting(db, owner)
    rows = (
        (
            await db.execute(
                text("""
        SELECT w.*,v.item_id AS material,v.version_no,
          CASE WHEN h.ended_at IS NULL AND i.disabled_at IS NULL
             AND i.deleted_at IS NULL AND i.purged_at IS NULL THEN i.name END AS name
          FROM organization_work w JOIN user_data_version v ON v.id=w.version_id
          JOIN user_data_item i ON i.id=v.item_id
          JOIN user_data_holding h ON h.id=w.holding_id
         WHERE w.owner=:owner AND (CAST(:id AS uuid) IS NULL OR w.id=:id)
           AND (CAST(:after AS uuid) IS NULL OR (w.created_at,w.id)<(
              SELECT created_at,id FROM organization_work
                 WHERE owner=:owner AND id=:after))
         ORDER BY w.created_at DESC,w.id DESC LIMIT 21
    """),
                dict(
                    id=work,
                    owner=owner,
                    after=after,
                ),
            )
        )
        .mappings()
        .all()
    )
    if work and not rows:
        raise not_found("organization")
    return Overview(
        automatic=active,
        revision=number,
        more=len(rows) > 20,
        orders=[await _one(db, owner, row, work is not None) for row in rows[:20]],
    )
