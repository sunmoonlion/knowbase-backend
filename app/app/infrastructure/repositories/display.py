"""Read and change exact application candidates under the same lock as issuance."""

import json
from datetime import datetime
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.display import (
    DisplayDecision,
    DisplayPreview,
    DisplayReceipt,
    DisplayRequest,
)
from app.domain.platform_consent import AffectedGrant
from app.domain.user_data import conflict, not_found
from app.infrastructure.models.user_data import (
    UserDataDisplayDecision as Decision,
)
from app.infrastructure.models.user_data import (
    UserDataHolding as Holding,
)
from app.infrastructure.models.user_data import (
    UserDataItem as Item,
)
from app.infrastructure.models.user_data import (
    UserDataRunGrant as Grant,
)
from app.infrastructure.models.user_data import (
    UserDataRunGrantItem as Pin,
)
from app.infrastructure.models.user_data import (
    UserDataUse as Use,
)
from app.infrastructure.models.user_data import (
    UserDataVersion as Version,
)
from app.infrastructure.repositories.platform_consent import lock_scope


async def impact(
    session: AsyncSession, subject: str, request: DisplayRequest, at: datetime
) -> DisplayPreview:
    pins = [(t.material_id, t.version_no) for t in request.targets]
    keys = sorted({k for k, _ in pins})
    items = list(
        await session.scalars(
            select(Item.id)
            .where(
                Item.id.in_(keys), Item.disabled_at.is_(None), Item.purged_at.is_(None)
            )
            .order_by(Item.id)
            .with_for_update()
        )
    )
    if items != keys:
        raise not_found()
    held = (
        await session.execute(
            select(Version.item_id, Version.version_no, Version.sha256, Holding.id)
            .join(Holding, Holding.item_id == Version.item_id)
            .where(
                Holding.subject == subject,
                Holding.ended_at.is_(None),
                or_(
                    Holding.version_no.is_(None),
                    Holding.version_no == Version.version_no,
                ),
                tuple_(Version.item_id, Version.version_no).in_(pins),
            )
            .order_by(Version.item_id, Version.version_no, Holding.id)
            .with_for_update()
        )
    ).all()
    if {(v.item_id, v.version_no) for v in held} != set(pins):
        raise not_found()
    app = f"app:{request.app}"
    rows = list(
        await session.scalars(
            select(Use)
            .where(
                Use.subject == subject,
                Use.use == app,
                tuple_(Use.item_id, Use.version_no).in_(pins),
            )
            .order_by(Use.id)
            .with_for_update()
        )
    )
    live = {(r.item_id, r.version_no) for r in rows if r.withdrawn_at is None}
    changes = [
        t
        for t in request.targets
        if ((t.material_id, t.version_no) in live) != request.visible
    ]
    grants = await session.scalars(
        select(Grant)
        .where(
            Grant.beneficiary == subject,
            Grant.revoked_at.is_(None),
            Grant.expires_at > at,
            Grant.id.in_(
                select(Pin.grant_id).where(
                    tuple_(Pin.item_id, Pin.version_no).in_(pins)
                )
            ),
        )
        .order_by(Grant.id)
        .with_for_update()
    )
    independent = [
        AffectedGrant(
            grant_id=g.id,
            revision=g.revision,
            executor_app=g.executor_app,
            ref=g.ref,
            reader_role=g.reader_role,
            expires_at=g.expires_at,
        )
        for g in grants
    ]
    revision = uuid5(
        NAMESPACE_URL,
        json.dumps(
            [
                subject,
                request.model_dump(mode="json"),
                [tuple(v) for v in held],
                [(r.id, r.withdrawn_at) for r in rows],
            ],
            default=str,
            sort_keys=True,
        ),
    )
    preview_id = uuid5(
        revision,
        json.dumps([g.model_dump(mode="json") for g in independent], sort_keys=True),
    )
    return DisplayPreview(
        request=request,
        changes=changes,
        revision=revision,
        preview_id=preview_id,
        unchanged_grants=independent,
    )


def receipt(row: Decision) -> DisplayReceipt:
    return DisplayReceipt(
        operation_id=row.operation_id,
        preview=DisplayPreview.model_validate(row.preview),
        effective_at=row.effective_at,
    )


async def decide(
    session: AsyncSession, subject: str, action: DisplayDecision, at: datetime
) -> DisplayReceipt:
    await lock_scope(session, subject)
    saved = await session.get(Decision, (subject, action.operation_id))
    if saved:
        prior = receipt(saved)
        if (
            prior.preview.request != action.request
            or prior.preview.preview_id != action.preview_id
            or prior.preview.revision != action.revision
        ):
            raise conflict("decision_conflict", "operation already used")
        return prior
    current = await impact(session, subject, action.request, at)
    if current.revision != action.revision or current.preview_id != action.preview_id:
        raise conflict("preview_changed", "review the current display scope")
    use = f"app:{action.request.app}"
    for t in current.changes:
        if action.request.visible:
            session.add(
                Use(
                    id=uuid4(),
                    use=use,
                    subject=subject,
                    item_id=t.material_id,
                    version_no=t.version_no,
                    created_at=at,
                    created_via="user",
                    scope={"operation_id": str(action.operation_id)},
                )
            )
        else:
            row = (
                await session.scalars(
                    select(Use).where(
                        Use.subject == subject,
                        Use.item_id == t.material_id,
                        Use.version_no == t.version_no,
                        Use.use == use,
                        Use.withdrawn_at.is_(None),
                    )
                )
            ).one()
            row.withdrawn_at = at
    row = Decision(
        subject=subject,
        operation_id=action.operation_id,
        preview=current.model_dump(mode="json"),
        effective_at=at,
    )
    session.add(row)
    await session.flush()
    return receipt(row)
