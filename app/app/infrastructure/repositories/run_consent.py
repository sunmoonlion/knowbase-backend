"""Serialize changes to one signed item with issuance, release and actual delivery."""

from collections.abc import Callable
from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.run_consent import ReadWithdrawal, RunTarget, RunUse
from app.domain.user_data import Owner, conflict, not_found
from app.domain.user_runs import USER_PROCESSES, RunGrant, denied
from app.infrastructure.models.user_data import (
    UserDataRunGrant as Grant,
)
from app.infrastructure.models.user_data import (
    UserDataRunGrantItem as Item,
)
from app.infrastructure.models.user_data import (
    UserDataSession as Session,
)
from app.infrastructure.repositories.platform_consent import lock_scope


async def require_session(db: AsyncSession, grant: RunGrant) -> None:
    """Hold the registered session until commit. Auto-issue is for first use only."""
    row = await db.get(Session, UUID(grant.ref), with_for_update=True)
    if (
        not row
        or row.subject != grant.beneficiary
        or row.executor_app != grant.executor_app
        or row.ended_at
        or grant.expires_at > row.expires_at
    ):
        raise denied("session_ended", "The data session is no longer available")
    if grant.issued_by == grant.beneficiary:
        return
    previous = await db.scalar(
        select(Grant.id)
        .join(Item, Item.grant_id == Grant.id)
        .where(
            Grant.ref == grant.ref,
            Grant.executor_app == grant.executor_app,
            Grant.process == "session",
            Item.item_id == UUID(grant.items[0].material_id),
        )
        .limit(1)
    )
    if previous:
        raise denied(
            "grant_required", "Check the original session grant or ask the owner"
        )


async def _inspect(
    db: AsyncSession, target: RunTarget, grant: Grant, item: Item, now: datetime
) -> RunUse:
    counts = (
        await db.execute(
            text("""
        SELECT
          (SELECT count(*) FROM user_data_read
            WHERE grant_id=:grant_id AND item_id=:material_id
              AND version_no=:version_no) AS delivered,
          (SELECT array_agg(id ORDER BY id) FROM user_data_run_access
            WHERE grant_id=:grant_id AND item_id=:material_id AND version_no=:version_no
              AND finished_at IS NULL) AS pending,
          (SELECT count(*) FROM user_data_run_grant_item
            WHERE grant_id=:grant_id AND revoked_at IS NULL
              AND (item_id,version_no)<>(:material_id,:version_no)) AS others,
          (SELECT array_agg(g.id ORDER BY g.id) FROM user_data_run_grant g
             JOIN user_data_run_grant_item i ON i.grant_id=g.id
            WHERE g.beneficiary=:owner AND g.id<>:grant_id AND g.revoked_at IS NULL
              AND NOT g.method_only AND g.platform_use IS NULL AND g.expires_at>:at
              AND g.process IN ('delegation','session','incubation')
              AND i.item_id=:material_id AND i.version_no=:version_no
              AND i.revoked_at IS NULL) AS separate
    """),
            dict(**target.model_dump(), owner=grant.beneficiary, at=now),
        )
    ).one()
    ended = item.revoked_at or grant.revoked_at
    proof = uuid5(
        NAMESPACE_URL,
        f"run-item:{target.model_dump_json()}:{grant.revision}:{tuple(counts)}",
    )
    return RunUse.model_validate(
        dict(
            **target.model_dump(),
            reference=grant.ref,
            revision=grant.revision,
            process=grant.process,
            scope=grant.scope,
            expires_at=grant.expires_at,
            state="revoked"
            if ended
            else "expired"
            if grant.expires_at <= now
            else "active",
            revoked_at=ended,
            withdrawal_id=None,
            preview_id=proof,
            in_flight=len(counts.pending or []),
            released=counts.delivered,
            other_items=counts.others,
            independent=len(counts.separate or []),
        )
    )


async def run_use(
    db: AsyncSession,
    owner: Owner,
    target: RunTarget,
    decision: ReadWithdrawal | None,
    clock: Callable[[], datetime],
) -> RunUse:
    await lock_scope(db, owner.subject)
    grant = await db.scalar(
        select(Grant)
        .where(
            Grant.id == target.grant_id,
            Grant.beneficiary == owner.subject,
            Grant.executor_app == owner.app,
            Grant.process.in_(USER_PROCESSES),
            Grant.method_only.is_(False),
            Grant.platform_use.is_(None),
        )
        .with_for_update()
    )
    if grant is None:
        raise not_found("grant")
    item = await db.get(
        Item, (grant.id, target.material_id, target.version_no), with_for_update=True
    )
    if not item:
        raise not_found("grant")
    if item.withdrawal_id:
        result = RunUse.model_validate(item.withdrawal_preview)
        if decision and (
            decision.operation_id != item.withdrawal_id
            or decision.preview_id != result.preview_id
            or decision.revision != result.revision
        ):
            raise conflict("withdrawal_conflict", "Check the original item withdrawal")
        return result
    now = clock()
    current = await _inspect(db, target, grant, item, now)
    if not decision:
        return current
    if (
        current.state != "active"
        or current.preview_id != decision.preview_id
        or current.revision != decision.revision
    ):
        raise conflict("preview_changed", "Review the current use of this item")
    item.revoked_at = now
    item.withdrawal_id = decision.operation_id
    saved = current.model_copy(
        update=dict(
            state="revoked", withdrawal_id=decision.operation_id, revoked_at=now
        )
    )
    item.withdrawal_preview = saved.model_dump(mode="json")
    if not current.other_items:
        grant.revoked_at = now
        grant.revoke_reason = "user"
    try:
        await db.flush()
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        raise conflict("withdrawal_conflict", "Operation already used") from exc
    return saved
