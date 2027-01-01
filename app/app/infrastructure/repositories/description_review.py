"""Compare before approving a personal edit. Nothing can reassign a source here."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import exists, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.upload_preparation import UploadPreparation
from app.domain.description_review import (
    Approval,
    Comparison,
    Difference,
    Proposal,
    Receipt,
)
from app.domain.original_evidence import Origin
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import conflict, not_found, refused
from app.domain.user_library import Description
from app.infrastructure.models.knowledge_arrival import KnowledgeArrival
from app.infrastructure.models.user_data import UserDataHolding as Holding
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.models.user_data import UserDataMaterialLog as Log
from app.infrastructure.models.user_data import UserDataVersion as Version
from app.infrastructure.repositories.knowledge_arrivals import policies
from app.infrastructure.repositories.user_library import (
    description_affiliations,
    item_description,
    store_description,
)


async def _owned(
    db: AsyncSession, owner: str, material: UUID, *, write: bool = False
) -> Item:
    row = await db.scalar(
        select(Item)
        .where(
            Item.id == material,
            Item.owner_subject == owner,
            Item.deleted_at.is_(None),
            Item.purged_at.is_(None),
            Item.disabled_at.is_(None),
            exists().where(
                Holding.item_id == Item.id,
                Holding.subject == owner,
                Holding.version_no.is_(None),
                Holding.ended_at.is_(None),
            ),
        )
        .with_for_update(read=not write)
    )
    if not row:
        raise not_found()
    return row


async def _sources(db: AsyncSession, item: Item) -> dict[str, str]:
    if item.content_origin != "collected":
        return {}
    rows = await db.scalars(
        select(KnowledgeArrival)
        .join(Version, Version.id == KnowledgeArrival.version_id)
        .where(
            Version.item_id == item.id,
            KnowledgeArrival.owner == item.owner_subject,
            KnowledgeArrival.decision.in_(("new", "correction", "legacy")),
        )
    )
    labels: dict[str, str] = {}
    for event in rows:
        if event.decision == "legacy":
            labels[str(event.id)] = "history"
            continue
        origin = Origin.model_validate(event.evidence["origin"])
        if origin.kind != "response":
            rule = (await policies(db, event.policy)).rules.get(origin.kind)
            if not rule:
                raise conflict("identity_policy_unavailable", "Check the original rule")
            labels[str(event.id)] = f"{rule.label} · {event.policy}"
    return labels


async def _compare(
    db: AsyncSession,
    item: Item,
    request: Proposal,
) -> tuple[Comparison, Description, dict[str, list[str]]]:
    if (
        item.current_version != request.version
        or item.description_revision != request.revision
    ):
        raise conflict(
            "description_changed", "Check the current version and description"
        )
    after = UploadPreparation.description(
        request.description.values(), item.media_type, request.description.confirm
    )
    affiliations = await description_affiliations(db, item, after)
    before = item_description(item).as_dict()
    fields = after.as_dict()
    differences = [
        Difference.model_validate(dict(field=k, before=before[k], after=fields[k]))
        for k in (
            "doc_type",
            "subject",
            "period_start",
            "period_end",
            "edition",
            "disclosed_on",
        )
        if before[k] != fields[k]
    ]
    sources = await _sources(db, item)
    # Bind the actual members, including changes that keep both counts constant.
    impacts = (
        await db.execute(
            text("""
        WITH affected AS (
            SELECT 'use' AS kind,id FROM user_data_use
             WHERE item_id=:item AND subject=:owner AND withdrawn_at IS NULL
            UNION ALL
            SELECT 'fact',id FROM user_data_fact WHERE item_id=:item
        )
        SELECT count(*) FILTER(WHERE kind='use') AS uses,
               count(*) FILTER(WHERE kind='fact') AS facts,
               encode(sha256(convert_to(string_agg(kind||id::text,',' ORDER BY id),
                            'UTF8')),'hex') AS members
        FROM affected
    """),
            dict(item=item.id, owner=item.owner_subject),
        )
    ).one()
    digest = fingerprint(
        [
            str(item.id),
            item.current_version,
            item.sha256,
            item.description_revision,
            before,
            fields,
            sources,
            impacts.members,
        ]
    )
    view = Comparison(
        material_id=item.id,
        version=item.current_version,
        revision=item.description_revision,
        digest=digest,
        differences=differences,
        uses=impacts.uses,
        facts=impacts.facts,
        rule=" / ".join(sorted(set(sources.values()))) or None,
        blocked=("origin" if sources else "facts" if impacts.facts else None)
        if differences
        else None,
    )
    return view, after, affiliations


async def preview(
    db: AsyncSession, owner: str, material: UUID, request: Proposal
) -> Comparison:
    view, _, _ = await _compare(db, await _owned(db, owner, material), request)
    return view


async def receipt(
    db: AsyncSession, owner: str, material: UUID, operation: UUID
) -> Receipt:
    await _owned(db, owner, material)
    record = await db.get(Log, operation)
    if (
        not record
        or record.actor != owner
        or record.item_id != material
        or not record.review
    ):
        raise not_found("receipt")
    return Receipt.model_validate(record.review)


async def approve(
    db: AsyncSession, owner: str, material: UUID, request: Approval, now: datetime
) -> Receipt:
    if not request.operation.int:
        raise refused("invalid_operation", "An operation is required")
    await db.execute(
        select(func.pg_advisory_xact_lock(4914, func.hashtext(str(request.operation))))
    )
    item = await _owned(db, owner, material, write=True)
    original = await db.get(Log, request.operation)
    signature = fingerprint(request.model_dump(mode="json"))
    if original:
        if (
            original.actor != owner
            or original.item_id != material
            or not original.review
            or original.review.get("signature") != signature
        ):
            raise conflict("description_operation", "Operation already used")
        return Receipt.model_validate(original.review)
    view, after, affiliations = await _compare(db, item, request)
    if view.digest != request.digest or view.blocked:
        raise conflict(
            "description_changed", "Check the classification and original evidence"
        )
    if view.differences and not request.reason:
        raise refused("description_reason", "Explain the changed identity fields")
    result = Receipt(
        **view.model_dump(exclude={"revision"}),
        revision=view.revision + 1,
        operation=request.operation,
        confirmed=request.description.confirm,
        reason=request.reason,
        decided_at=now,
    )
    db.add(
        Log(
            id=result.operation,
            item_id=material,
            actor=owner,
            at=now,
            what="description",
            before=item_description(item).as_dict(),
            after=after.as_dict(),
            review={**result.model_dump(mode="json"), "signature": signature},
        )
    )
    item.description_revision = result.revision
    item.affiliations = affiliations
    store_description(item, after)
    await db.commit()
    return result
