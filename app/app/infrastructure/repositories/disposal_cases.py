"""Resolve an assigned intervention, tied to the case and edition reviewed."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import text

from app.application.dto import disposal_cases as m
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.repositories import (
    clearance,
    retention_review,
    special_clearance,
)
from app.infrastructure.repositories.disposal_actions import (
    INTAKE,
    RESTORE,
    RESTRICT,
    Actions,
    enqueue,
)
from app.infrastructure.repositories.disposal_inventory import Inventory, inventory
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.repositories.recycle import stop_processing
from app.infrastructure.repositories.restrictions import withdraw_branches


async def request(
    a: Assigned,
    case: UUID,
    revision: int,
    cmd: m.Request | None = None,
    operation: UUID | None = None,
) -> m.Referral | None:
    if a.duty != INTAKE:
        raise ForbiddenError()
    async with a.db.begin():
        seen = await a.recorded(cmd.operation) if cmd else False
        edition = await a.edition(case, revision)

        async def prior() -> m.Referral | None:
            data = (
                (
                    await a.db.execute(
                        text("""
             SELECT r.id AS "case",r.origin, r.reason,r.source_revision AS revision,
                 CASE WHEN d.kind='decline' THEN 'declined'
                      WHEN d.kind='request_special' THEN 'forwarded'
                      WHEN dc.state='restored' THEN 'released'
                      WHEN d.kind IS NOT NULL THEN 'applied' END outcome,
                 e.operation,e.created_at AS at FROM disposal_review r
               JOIN data_case c ON c.id=r.id JOIN data_case_event e ON e.case_id=r.id
               LEFT JOIN data_case_event done ON done.case_id=c.id
                AND done.kind='resolved'
               LEFT JOIN disposal_action d ON d.operation=done.operation
               LEFT JOIN disposal_case dc ON dc.id=d.record
              WHERE r.origin=:case AND r.source_revision=:revision
                AND c.source_state='restriction_review' AND e.actor=:actor
                AND e.kind='received' ORDER BY e.created_at DESC LIMIT 1
            """),
                        dict(case=case, revision=revision, actor=a.operator.actor_id),
                    )
                )
                .mappings()
                .first()
            )
            return m.Referral.model_validate(data) if data else None

        saved = await prior()
        if operation and (not saved or saved.operation != operation):
            raise NotFoundError()
        if not cmd:
            return saved
        if saved or seen:
            if (
                saved
                and saved.operation == cmd.operation
                and saved.reason == cmd.reason
            ):
                return saved
            raise AppException("case_changed", 409)
        await enqueue(
            a.db,
            "restriction_review",
            edition,
            cmd.reason,
            origin=case,
            revision=revision,
            actor=a.operator.actor_id,
            operation=cmd.operation,
        )
        return await prior()


@dataclass(frozen=True)
class Inspection:
    scope: Inventory
    view: m.Workspace
    edition: UUID


async def inspect(a: Assigned, case: UUID, revision: int, at: datetime) -> Inspection:
    row = (
        await a.db.execute(
            text("""
       SELECT c.source_state,r.record,r.version_id,r.reason,v.item_id,v.version_no
         FROM data_case c JOIN disposal_review r ON r.id=c.id
         JOIN user_data_version v ON v.id=r.version_id
         WHERE c.id=:case AND c.duty=:duty
    """),
            dict(case=case, duty=a.duty),
        )
    ).one_or_none()
    if not row:
        raise NotFoundError()
    await a.source(case, revision, row.source_state)
    rev = None
    if row.record:
        rev = await a.db.scalar(
            text("""
           SELECT revision FROM disposal_case
             WHERE id=:record AND item_id=:item FOR UPDATE
        """),
            dict(record=row.record, item=row.item_id),
        )
        if not rev:
            raise NotFoundError()
    scope = await inventory(
        a.db,
        row.item_id,
        at,
        lock=True,
        include_retiring=bool(
            row.record
            and row.source_state not in ("restore_review", "retention_review")
        ),
        current=None if row.source_state == "restore_review" else row.record,
    )
    retention = (
        await retention_review.terms(a.db, scope, row.record, at)
        if row.source_state == "retention_review" and row.record
        else None
    )
    special = await special_clearance.terms(
        a.db,
        scope,
        row.source_state,
        row.reason,
        row.version_id,
        row.version_no,
        row.record,
    )
    current = (
        await a.db.execute(
            text("""
        SELECT l.record,l.facet,l.value,
         array_agg(v.version_no ORDER BY v.version_no) AS versions
         FROM edition_limit l JOIN user_data_version v ON v.id=l.edition
         WHERE v.item_id=:item GROUP BY l.record,l.facet,l.value ORDER BY l.record
    """),
            dict(item=row.item_id),
        )
    ).mappings()
    limits = [m.Limit.model_validate(r) for r in current]
    preview = fingerprint(
        [
            str(case),
            revision,
            str(row.version_id),
            str(row.record),
            rev,
            row.reason,
            row.source_state,
            scope.view.preview,
            special.model_dump(mode="json") if special else None,
            retention.model_dump(mode="json") if retention else None,
        ]
    )
    return Inspection(
        scope,
        m.Workspace(
            case=case,
            revision=revision,
            preview=preview,
            material=row.item_id,
            version=row.version_no,
            versions=scope.view.versions,
            disclosure=scope.item.content_origin == "disclosure",
            reason=row.reason,
            limits=limits,
            record=row.record,
            record_revision=rev,
            source=row.source_state,
            special=special,
            retention=retention,
        ),
        row.version_id,
    )


def actions(a: Assigned) -> Actions:
    a.actor_scope()
    return Actions(a.db, str(a.operator.actor_id), a.duty)


async def result(a: Assigned, operation: UUID) -> m.Result:
    actor = actions(a)
    await a.require_receipt(operation)
    row = (
        (
            await a.db.execute(
                text("""
      SELECT e.case_id AS "case",c.evidence->>'next_case' AS next_case,
             c.evidence->'note' AS note,c.evidence->>'value' AS value,
             c.evidence->'mandate' AS mandate,ARRAY(
                SELECT version_no FROM disposal_target t
                 WHERE t.record=c.record ORDER BY version_no) AS versions
       FROM data_case_event e JOIN disposal_action c ON c.operation=e.operation
       WHERE c.operation=:op
    """),
                dict(op=operation),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        raise NotFoundError()
    receipt = await actor.receipt(operation)
    return m.Result(**row, **receipt.model_dump())


async def _restrict(
    a: Assigned,
    i: Inspection,
    cmd: m.Disable | m.Purpose | m.Reading | m.Decline,
    at: datetime,
    signature: str,
) -> None:
    v = i.view
    act = actions(a)
    if a.duty != RESTRICT or v.source != "restriction_review" or v.record:
        raise ForbiddenError()
    if isinstance(cmd, m.Decline):
        await act.create(
            cmd.operation, "restriction", "returned", i.scope, at, editions=[i.edition]
        )
        await act.record(
            cmd.operation,
            cmd.operation,
            0,
            cmd.action,
            "returned",
            at,
            signature,
            {"reason": cmd.reason},
        )
        return
    full = isinstance(cmd, m.Disable)
    if v.disclosure and not full:
        raise ForbiddenError()
    value = "all" if isinstance(cmd, m.Disable) else cmd.value
    if (
        any(
            rule.facet == cmd.action
            and rule.value == value
            and v.version in rule.versions
            for rule in v.limits
        )
        or i.scope.item.disabled_at
    ):
        raise AppException("disposal_changed", 409)
    await act.create(
        cmd.operation,
        "restriction",
        "restricted",
        i.scope,
        at,
        editions=None if full else [i.edition],
    )
    await a.db.execute(
        text("""
       INSERT INTO disposal_limit(record,facet,value) VALUES(:key,:facet,:value)
    """),
        dict(key=cmd.operation, facet=cmd.action, value=value),
    )
    purpose = cmd.value if isinstance(cmd, m.Purpose) else None
    kind = cmd.value if isinstance(cmd, m.Reading) else None
    if full:
        i.scope.item.disabled_at = at
        await a.db.execute(
            text("""
           UPDATE user_data_use SET withdrawn_at=:at
            WHERE item_id=:item AND withdrawn_at IS NULL AND use NOT LIKE 'expert:%@%'
        """),
            dict(item=v.material, at=at),
        )
    if purpose is None or purpose == "processing":
        await stop_processing(
            a.db, v.material, at, edition=None if full else i.edition, kind=kind
        )
    await withdraw_branches(a.db, cmd.operation, at, purpose=purpose, kind=kind)
    next_case = await enqueue(
        a.db,
        "restore_review",
        i.edition,
        cmd.reason,
        actor=a.operator.actor_id,
        record=cmd.operation,
        origin=v.case,
        revision=v.revision,
    )
    await act.record(
        cmd.operation,
        cmd.operation,
        0,
        cmd.action,
        "restricted",
        at,
        signature,
        {
            "reason": cmd.reason,
            "value": value,
            "preview": cmd.preview,
            "next_case": str(next_case),
        },
    )


async def _release(
    a: Assigned, i: Inspection, cmd: m.Release, at: datetime, signature: str
) -> None:
    v = i.view
    if (
        a.duty != RESTORE
        or v.source != "restore_review"
        or not v.record
        or not v.record_revision
    ):
        raise ForbiddenError()
    rule = next((limit for limit in v.limits if limit.record == v.record), None)
    if not rule:
        raise AppException("disposal_changed", 409)
    if rule.facet == "disable":
        stopped = await a.db.scalar(
            text("SELECT started FROM disposal_case WHERE id=:id"), dict(id=v.record)
        )
        if not stopped or stopped != i.scope.item.disabled_at:
            raise AppException("disposal_changed", 409)
        i.scope.item.disabled_at = None
    await actions(a).record(
        v.record,
        cmd.operation,
        v.record_revision,
        cmd.action,
        "restored",
        at,
        signature,
        {"reason": cmd.reason, "preview": cmd.preview, "value": rule.value},
    )


async def decide(a: Assigned, case: UUID, cmd: m.Decision, at: datetime) -> m.Result:
    actor = actions(a)
    async with a.db.begin():
        known = await a.recorded(cmd.operation)
        signature, prior = await actor.previous(case, cmd.operation, cmd.action, cmd)
        if prior:
            return await result(a, cmd.operation)
        if known:
            raise AppException("operation_conflict", 409)
        i = await inspect(a, case, cmd.revision, at)
        if cmd.preview != i.view.preview:
            raise AppException("dependency_changed", 409)
        if isinstance(cmd, (m.Retain, m.RetentionDecision)):
            await retention_review.decide(actor, i.scope, i.view, cmd, at, signature)
        elif isinstance(cmd, m.Release):
            await _release(a, i, cmd, at, signature)
        elif isinstance(cmd, (m.RequestSpecial, m.Approve, m.ReturnSpecial, m.Execute)):
            await special_clearance.decide(
                actor, i.scope, i.view, i.edition, cmd, at, signature
            )
        else:
            await _restrict(a, i, cmd, at, signature)
        await a.finish(
            case,
            cmd.revision,
            cmd.operation,
            cmd.reason,
            event="supplemented"
            if cmd.action == "supplement"
            else "deferred"
            if cmd.action == "retain"
            else "resolved",
        )
        return await result(a, cmd.operation)


async def progress(a: Assigned, key: UUID) -> m.Progress:
    actor = actions(a)
    op = await a.db.scalar(
        text("""
       SELECT operation FROM disposal_action WHERE record=:key
         AND actor=:actor AND duty=:duty ORDER BY revision DESC LIMIT 1
    """),
        dict(key=key, actor=actor.actor, duty=a.duty),
    )
    if not op:
        raise NotFoundError()
    await a.require_receipt(op)
    events = (
        (
            await a.db.execute(
                text("""
        SELECT revision,kind AS action,state,at FROM disposal_action
          WHERE record=:key ORDER BY revision DESC
    """),
                dict(key=key),
            )
        )
        .mappings()
        .all()
    )
    return m.Progress(
        record=key,
        revision=events[0]["revision"],
        state=events[0]["state"],
        updates=[m.Update.model_validate(e) for e in events],
        steps=await clearance.steps(a.db, key),
    )
