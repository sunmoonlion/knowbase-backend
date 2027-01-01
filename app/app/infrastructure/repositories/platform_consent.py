"""Serialize a process scope, its grants and the handoff to KnowLab."""

import json
from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import exists, func, or_, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.authorizations import ACCESS_READS
from app.domain.platform_consent import (
    AffectedGrant,
    PlatformAction,
    PlatformPin,
    PlatformPreview,
    PlatformReceipt,
)
from app.domain.user_data import conflict, not_found
from app.domain.user_runs import RunGrant, denied
from app.infrastructure.models.user_data import (
    UserDataPlatformAccess as Access,
)
from app.infrastructure.models.user_data import (
    UserDataPlatformDecision as Decision,
)
from app.infrastructure.models.user_data import (
    UserDataRead as Read,
)
from app.infrastructure.models.user_data import (
    UserDataRunGrant as Grant,
)
from app.infrastructure.models.user_data import (
    UserDataRunGrantItem as Item,
)
from app.infrastructure.models.user_data import (
    UserDataUse as Source,
)


async def lock_scope(session: AsyncSession, subject: str) -> None:
    # A grant on a separate path can also change what the owner sees in the preview.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"kb-grants:{subject}"},
    )


async def sources(session: AsyncSession, subject: str, use: str) -> list[Source]:
    return list(
        await session.scalars(
            select(Source)
            .where(
                Source.subject == subject,
                Source.use == use,
                Source.withdrawn_at.is_(None),
            )
            .order_by(Source.id)
            .with_for_update()
        )
    )


async def require_source(session: AsyncSession, grant: RunGrant) -> None:
    if grant.platform_use is None:
        return
    rows = await sources(session, grant.beneficiary, grant.platform_use)
    allowed = {(str(r.item_id), r.version_no) for r in rows}
    if (
        not rows
        or any(
            (item.material_id, item.version_no) not in allowed
            or item.basis_ref != grant.platform_use
            for item in grant.items
            if item.basis == "platform"
        )
        or await session.get(Decision, (grant.beneficiary, grant.platform_use))
        is not None
    ):
        raise denied("outside_consent", "the process no longer covers this grant")


async def check_release(
    session: AsyncSession, key: UUID, subject: str, at: datetime
) -> Grant:
    row = await session.get(Grant, key, with_for_update=True)
    if not row or row.beneficiary != subject or row.revoked_at or row.expires_at <= at:
        raise denied("grant_inactive", "the grant is revoked or expired")
    if row.platform_use:
        # Never rely on an orphan grant, even if its revocation is missing.
        live = (
            Source.subject == subject,
            Source.use == row.platform_use,
            Source.withdrawn_at.is_(None),
        )
        missing = exists().where(
            Item.grant_id == key,
            Item.revoked_at.is_(None),
            Item.basis == "platform",
            ~exists()
            .where(
                *live,
                Source.item_id == Item.item_id,
                Source.version_no == Item.version_no,
            )
            .correlate(Item),
        )
        if not await session.scalar(
            select(
                exists().where(*live)
                & ~missing
                & ~exists().where(
                    Decision.subject == subject, Decision.use == row.platform_use
                )
            )
        ):
            raise denied("grant_inactive", "platform consent is no longer valid")
    return row


async def snapshot(
    session: AsyncSession,
    subject: str,
    use: str,
    at: datetime,
    *,
    closing: bool = False,
) -> PlatformPreview:
    scopes = await sources(session, subject, use)
    if not scopes and not closing:
        raise not_found("platform_consent")
    pins = [
        PlatformPin(material_id=r.item_id, version_no=r.version_no)
        for r in scopes
        if r.item_id is not None and r.version_no is not None
    ]
    if len(pins) != sum(r.item_id is not None for r in scopes):
        raise conflict("source_unverified", "check the original material versions")
    same_version = exists().where(
        Item.grant_id == Grant.id,
        Item.revoked_at.is_(None),
        tuple_(Item.item_id, Item.version_no).in_(
            [(p.material_id, p.version_no) for p in pins]
        ),
    )
    grants = list(
        await session.scalars(
            select(Grant)
            .where(
                Grant.beneficiary == subject,
                or_(
                    Grant.platform_use == use,
                    same_version & Grant.revoked_at.is_(None) & (Grant.expires_at > at),
                ),
            )
            .order_by(Grant.id)
            .with_for_update()
        )
    )
    affected = [g.id for g in grants if g.platform_use == use]
    stop: list[AffectedGrant] = []
    independent: list[AffectedGrant] = []
    for g in grants:
        if g.revoked_at is None and g.expires_at > at:
            group = stop if g.platform_use == use else independent
            group.append(
                AffectedGrant(
                    grant_id=g.id,
                    revision=g.revision,
                    executor_app=g.executor_app,
                    ref=g.ref,
                    reader_role=g.reader_role,
                    expires_at=g.expires_at,
                )
            )
    released = int(
        await session.scalar(
            select(func.count()).where(
                Read.grant_id.in_(affected), Read.operation.in_(ACCESS_READS)
            )
        )
        or 0
    )
    in_flight = list(
        await session.scalars(
            select(Access.id)
            .where(Access.grant_id.in_(affected), Access.finished_at.is_(None))
            .order_by(Access.id)
            .with_for_update()
        )
    )
    revision = uuid5(
        NAMESPACE_URL,
        json.dumps(
            [subject, use, [(r.id, r.item_id, r.version_no) for r in scopes]],
            default=str,
        ),
    )
    preview_id = uuid5(
        revision,
        json.dumps(
            [
                [g.model_dump(mode="json") for g in stop],
                [g.model_dump(mode="json") for g in independent],
                released,
                in_flight,
            ],
            sort_keys=True,
            default=str,
        ),
    )
    _, app, kind, ref = use.split(":", 3)
    return PlatformPreview(
        app=app,
        kind=kind,
        ref=ref,
        revision=revision,
        preview_id=preview_id,
        items=pins,
        stop=stop,
        independent=independent,
        released=released,
        in_flight=len(in_flight),
    )


def receipt(row: Decision) -> PlatformReceipt:
    return PlatformReceipt(
        operation_id=row.operation_id,
        preview=PlatformPreview.model_validate(row.preview),
        effective_at=row.effective_at,
        synced_at=row.synced_at,
    )


async def close(
    session: AsyncSession,
    subject: str,
    use: str,
    at: datetime,
    reason: str,
    action: PlatformAction | None,
) -> PlatformReceipt:
    await lock_scope(session, subject)
    existing = await session.get(Decision, (subject, use), with_for_update=True)
    if existing:
        result = receipt(existing)
        if action is None:
            existing.synced_at = existing.synced_at or at
        elif (
            existing.reason != "withdrawn"
            or result.operation_id != action.operation_id
            or result.preview.revision != action.revision
            or result.preview.preview_id != action.preview_id
        ):
            raise conflict("decision_conflict", "process already ended")
        return receipt(existing)
    if action and await session.scalar(
        select(Decision.operation_id).where(
            Decision.subject == subject, Decision.operation_id == action.operation_id
        )
    ):
        raise conflict("decision_conflict", "operation already used")
    preview = await snapshot(session, subject, use, at, closing=action is None)
    if action and (
        preview.revision != action.revision or preview.preview_id != action.preview_id
    ):
        raise conflict(
            "preview_changed", "check the updated scope and dependent grants"
        )
    await session.execute(
        update(Source)
        .where(
            Source.subject == subject, Source.use == use, Source.withdrawn_at.is_(None)
        )
        .values(withdrawn_at=at)
    )
    await session.execute(
        update(Grant)
        .where(
            Grant.beneficiary == subject,
            Grant.platform_use == use,
            Grant.revoked_at.is_(None),
        )
        .values(revoked_at=at, revoke_reason=reason)
    )
    row = Decision(
        subject=subject,
        use=use,
        operation_id=action.operation_id if action else uuid4(),
        preview=preview.model_dump(mode="json"),
        reason=reason,
        effective_at=at,
        synced_at=None if action else at,
    )
    session.add(row)
    await session.flush()
    return receipt(row)
