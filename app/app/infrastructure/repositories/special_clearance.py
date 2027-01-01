"""An applicant can propose one edition. Only a distinct executor can retire it."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import disposal_cases as m
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.repositories import clearance, clearance_local, recycle
from app.infrastructure.repositories.disposal_actions import (
    ERASE,
    RESTRICT,
    REVIEW,
    Actions,
    enqueue,
)
from app.infrastructure.repositories.disposal_inventory import Inventory
from app.infrastructure.repositories.restrictions import withdraw_branches


async def terms(
    db: AsyncSession,
    scope: Inventory,
    source: str,
    reason: str,
    edition: UUID,
    number: int,
    record: UUID | None,
) -> m.Special | None:
    if reason != "privacy" or source not in {
        "restriction_review",
        "special_review",
        "erasure",
    }:
        return None
    item = scope.item
    if item.owner_subject == PUBLIC_OWNER or item.content_origin == "disclosure":
        return None
    available = clearance.plan(scope, record or edition, 0)
    plan = next((x for x in available.versions if x.version == number), None)
    if not plan:
        raise NotFoundError()
    request = approval = None
    remaining = await clearance.steps(db, record) if record else []
    changed = bool(
        item.disabled_at
        or (not remaining and (item.deleted_at or not scope.holding_ids))
    )
    if remaining:
        original = next(s for s in remaining if s.part == "original")
        # Reauthorization covers only outstanding steps of the original disposition.
        if original.state == "retained":
            plan = plan.model_copy(update={"effect": "release"})
    if record:
        rows = await db.execute(
            text("""
          SELECT d.state,a.kind,a.evidence,t.object_key,t.digest
            FROM disposal_case d JOIN disposal_action a ON a.record=d.id
            JOIN disposal_target t ON t.record=d.id
           WHERE d.kind='special' AND d.id=:key AND t.edition=:v
             AND a.revision >= (SELECT max(prior.revision) FROM disposal_action prior
                WHERE prior.record=d.id AND prior.kind IN
                  ('expired','return_special','request_special'))
             ORDER BY a.revision
        """),
            dict(key=record, v=edition),
        )
        expected = {
            "restriction_review": "held",
            "special_review": "review",
            "erasure": "approved",
        }[source]
        target = next(v for v in scope.versions if v.id == edition)
        for row in rows:
            if row.state != expected:
                raise AppException("disposal_changed", 409)
            changed |= (row.object_key, row.digest) != (
                target.object_key,
                target.sha256,
            )
            if row.kind not in {"request_special", "approve"}:
                continue
            data = m.Mandate.model_validate(row.evidence["mandate"])
            if row.kind == "request_special":
                request = data
            else:
                approval = data
            changed |= row.evidence["dependencies"] != scope.view.preview
        if source == "restriction_review" and not remaining:
            raise NotFoundError()
        if source != "restriction_review" and (
            not request or (source == "erasure") != bool(approval)
        ):
            raise NotFoundError()
    return m.Special(
        remaining=remaining,
        plan=plan,
        application=request,
        approval=approval,
        changed=changed,
    )


async def decide(
    a: Actions,
    scope: Inventory,
    v: m.Workspace,
    edition: UUID,
    cmd: m.RequestSpecial | m.Approve | m.ReturnSpecial | m.Execute,
    at: datetime,
    signature: str,
) -> None:
    special = v.special
    if not special or v.disclosure:
        raise ForbiddenError()
    at = max(at, datetime.now(UTC))
    renewing = bool(special.remaining)
    statement = special.application
    approval = special.approval
    mandate = None
    record = v.record
    revision = v.record_revision or 0
    follow = None
    evidence: dict[str, object] = {
        "preview": cmd.preview,
        "dependencies": scope.view.preview,
        "reason": cmd.reason,
    }
    if isinstance(cmd, m.RequestSpecial):
        if (
            bool(record) != renewing
            or a.duty != RESTRICT
            or v.source != "restriction_review"
        ):
            raise ForbiddenError()
        if not record:
            record = cmd.operation
            await a.create(record, "special", "review", scope, at, editions=[edition])
        mandate = m.Mandate(
            operation=cmd.operation,
            authority=cmd.authority,
            effect=cmd.effect,
            until=cmd.until,
        )
        state, follow = "review", "special_review"
    elif not record or not statement or not revision:
        raise ForbiddenError()
    elif isinstance(cmd, m.ReturnSpecial):
        if (v.source, a.duty) not in {("special_review", REVIEW), ("erasure", ERASE)}:
            raise ForbiddenError()
        state, follow = ("held" if renewing else "returned"), "restriction_review"
    elif isinstance(cmd, m.Approve):
        if (
            v.source != "special_review"
            or a.duty != REVIEW
            or cmd.application != statement.operation
        ):
            raise ForbiddenError()
        if cmd.until > statement.until or (
            statement.effect == "release" and cmd.effect != "release"
        ):
            raise ForbiddenError()
        narrower = cmd.until < statement.until or cmd.effect != statement.effect
        if narrower != (cmd.reason == "narrowed"):
            raise AppException("disposal_changed", 409)
        mandate = m.Mandate(
            operation=cmd.operation,
            authority=statement.authority,
            effect=cmd.effect,
            until=cmd.until,
        )
        state, follow = "approved", "erasure"
    else:
        if (
            v.source != "erasure"
            or a.duty != ERASE
            or not approval
            or cmd.approval != approval.operation
            or (cmd.action == "resume") != renewing
        ):
            raise ForbiddenError()
        mandate = approval
        state = "clearing"
    if mandate:
        if (
            special.changed
            or mandate.until <= at
            or (renewing and mandate.effect != special.plan.effect)
            or special.plan.effect == "review"
            or (mandate.effect == "erase" and special.plan.effect != "erase")
        ):
            raise AppException("dependency_changed", 409)
        evidence["mandate"] = mandate.model_dump(mode="json")
        if isinstance(cmd, m.Execute):
            if not renewing:
                await activate(a.db, record, scope, edition, special, mandate, at)
            else:
                await a.db.execute(
                    text("UPDATE disposal_case SET review_at=NULL WHERE id=:id"),
                    dict(id=record),
                )
    if follow:
        next_case = await enqueue(
            a.db,
            follow,
            edition,
            "privacy",
            origin=v.case,
            revision=v.revision,
            record=None if follow == "restriction_review" and not renewing else record,
            actor=UUID(a.actor),
        )
        evidence["next_case"] = str(next_case)
    if mandate and mandate.until <= datetime.now(UTC):
        raise AppException("disposal_changed", 409)
    await a.record(
        record, cmd.operation, revision, cmd.action, state, at, signature, evidence
    )


async def activate(
    db: AsyncSession,
    record: UUID,
    scope: Inventory,
    edition: UUID,
    special: m.Special,
    mandate: m.Mandate,
    at: datetime,
) -> None:
    item = scope.item
    number = special.plan.version
    target = await db.scalar(
        text("""
        SELECT 1 FROM user_data_holding h
          WHERE h.item_id=:key AND h.id=ANY(:ids) AND h.ended_at IS NULL
          AND holding_covers(h.version_no,h.revoked_versions,:n)
    """),
        dict(key=item.id, ids=scope.holding_ids, n=number),
    )
    if not target:
        raise AppException("dependency_changed", 409)
    await withdraw_branches(db, record, at, owner=item.owner_subject)
    if len(scope.versions) == 1:
        await recycle.retire(db, scope, at)
    else:
        values = dict(
            key=item.id,
            owner=item.owner_subject,
            n=number,
            at=at,
            ids=scope.holding_ids,
        )
        await db.execute(
            text("""
        UPDATE user_data_holding SET revoked_versions=array_append(revoked_versions,:n)
           WHERE item_id=:key AND id=ANY(:ids) AND subject=:owner AND ended_at IS NULL
             AND holding_covers(version_no,revoked_versions,:n)
        """),
            values,
        )
        await db.execute(
            text("""
        UPDATE user_data_use SET withdrawn_at=:at
          WHERE item_id=:key AND subject=:owner AND version_no=:n
            AND withdrawn_at IS NULL AND use NOT LIKE 'expert:%@%'
        """),
            values,
        )
        await recycle.stop_processing(db, item.id, at, edition=edition)
        await clearance_local.retire_current(db, item.id, number, at)
    plan = special.plan.model_copy(update={"effect": mandate.effect})
    await clearance.stage(db, record, scope, [plan], at)
