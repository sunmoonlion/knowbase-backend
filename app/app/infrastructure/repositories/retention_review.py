"""Review only the held set from a deletion decision or its scheduled expiry."""

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import disposal as items
from app.application.dto import disposal_cases as m
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.repositories import clearance
from app.infrastructure.repositories.disposal_actions import ERASE, Actions
from app.infrastructure.repositories.disposal_inventory import Inventory


async def terms(
    db: AsyncSession, scope: Inventory, record: UUID, now: datetime
) -> m.Retention:
    # The case and original disposal are already locked by inspect().
    row = (
        await db.execute(
            text("""
      SELECT d.subject,d.started,d.due,d.policy_days,d.review_at,d.revision,
        a.kind,a.actor,a.duty,a.evidence
        FROM disposal_case d JOIN disposal_action a ON a.record=d.id
       WHERE d.id=:record AND d.item_id=:item AND d.kind='recycle' AND d.state='held'
         AND a.state='held' AND a.kind IN ('clear','expire')
    """),
            dict(record=record, item=scope.item.id),
        )
    ).one_or_none()
    if (
        not row
        or not row.review_at
        or row.subject != scope.item.owner_subject
        or row.subject == PUBLIC_OWNER
    ):
        raise NotFoundError()
    notes = await db.scalars(
        text("""
      SELECT evidence->'note' FROM disposal_action WHERE record=:id
        AND kind IN ('supplement','retain') ORDER BY revision
    """),
        dict(id=record),
    )
    eligible = (
        row.duty == "owner" and row.actor == row.subject
        if row.kind == "clear"
        else row.duty == "expiry"
        and row.actor == "knowbase"
        and row.policy_days is not None
        and row.due == row.started + timedelta(days=row.policy_days)
        and row.due <= now
    )
    plans = clearance.plan(scope, record, row.revision).versions
    targets_ok = await clearance.targets_match(db, record, scope)
    if targets_ok and row.kind == "clear":
        # A later change cannot expand a release the owner confirmed into erasure.
        initial = items.Clearance.model_validate(row.evidence)
        if [p.version for p in initial.versions] != [p.version for p in plans]:
            targets_ok = False
        else:
            plans = [
                prior
                if prior.effect == "release" and current.effect == "erase"
                else current
                for prior, current in zip(initial.versions, plans, strict=True)
            ]
    return m.Retention(
        origin=row.kind,
        due=row.due,
        next_review=row.review_at,
        notes=[m.Note.model_validate(n) for n in notes],
        plans=plans,
        can_proceed=eligible
        and targets_ok
        and row.review_at <= now
        and scope.item.deleted_at == row.started
        and scope.item.disabled_at is None
        and scope.item.content_origin != "disclosure"
        and not scope.holding_ids
        and all(p.effect != "review" for p in plans),
    )


async def decide(
    a: Actions,
    scope: Inventory,
    view: m.Workspace,
    cmd: m.Retain | m.RetentionDecision,
    now: datetime,
    signature: str,
) -> None:
    review = view.retention
    if a.duty != ERASE or not review or not view.record or not view.record_revision:
        raise ForbiddenError()
    next_review = review.next_review
    state: items.State = "held"
    note = m.Note(
        operation=cmd.operation,
        action=cmd.action,
        reason=cmd.reason,
        reference=cmd.reference,
        at=now,
        next_review=cmd.next_review if isinstance(cmd, m.Retain) else None,
    )
    evidence: dict[str, object] = {
        "preview": cmd.preview,
        "note": note.model_dump(mode="json"),
    }
    if isinstance(cmd, m.Retain):
        if cmd.next_review <= max(now, review.next_review):
            raise AppException("disposal_changed", 409)
        next_review = cmd.next_review
    elif cmd.action == "proceed":
        if not review.can_proceed:
            raise AppException("dependency_changed", 409)
        await clearance.stage(a.db, view.record, scope, review.plans, now)
        state = "clearing"
        next_review = None
        evidence["versions"] = [p.model_dump(mode="json") for p in review.plans]
    await a.db.execute(
        text("""
       UPDATE disposal_case SET review_at=:time WHERE id=:record
    """),
        dict(time=next_review, record=view.record),
    )
    await a.db.execute(
        text("""
       UPDATE data_case SET due_at=:time WHERE id=:case
    """),
        dict(time=next_review, case=view.case),
    )
    await a.record(
        view.record,
        cmd.operation,
        view.record_revision,
        cmd.action,
        state,
        now,
        signature,
        evidence,
    )
