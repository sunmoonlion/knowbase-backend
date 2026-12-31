"""Assign intake exceptions without exposing source payloads in the queue."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.data_desk import (
    Change,
    DeskResult,
    Entry,
    Inspect,
    Queue,
    Receipt,
    Record,
)
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.security import Principal
from app.domain.security.staff_policy import APP
from app.infrastructure.storage.postgres import get_postgres

SUPERVISOR = APP + ".supervisor"
DUTY = "knowbase.intake" if APP == "knowbase" else "knowfeed.collect_ops"
LABEL = "资料入库异常" if APP == "knowbase" else "采集作业异常"
MAX_DATE = datetime(9999, 12, 31, tzinfo=UTC)


async def release_revoked(principal: Principal, assigned: tuple[str, ...]) -> None:
    """Release on observed removal, including while a different job is selected."""
    if not principal.actor_id or not principal.session_epoch:
        raise ForbiddenError()
    async with get_postgres().session_factory() as db, db.begin():
        await db.execute(
            text("""
            WITH released AS (
                UPDATE data_case SET assignee=NULL,assigned_epoch=NULL,
                    revision=revision+1
                WHERE closed_at IS NULL AND assignee=:actor
                  AND (assigned_epoch<>:epoch OR :missing)
                RETURNING id,revision,duty
            )
            INSERT INTO data_case_event(case_id,revision,kind,duty,previous_actor)
            SELECT id,revision,'revoked',duty,:actor FROM released
            """),
            {
                "actor": principal.actor_id,
                "epoch": principal.session_epoch,
                "missing": DUTY not in assigned,
            },
        )


def _entry(row, role: str) -> Entry:
    if row.source_state == "origin_review":
        label, kind = "核对资料出处", "origin"
    elif row.source_state == "reading_quality":
        label, kind = "读法质检异常", "quality"
    elif row.source_state == "source_return":
        label, kind = "原件质检退回", "return"
    else:
        label, kind = LABEL, "job"
    return Entry(
        id=row.id,
        duty=row.duty,
        label=label,
        kind=kind,
        revision=row.revision,
        received_at=row.received_at,
        due_at=row.due_at,
        assigned=row.assignee is not None,
        rank=row.rank,
        action="assign"
        if role == SUPERVISOR
        else ("detail" if row.assignee is not None else "claim"),
    )


async def _list(
    db: AsyncSession, result: DeskResult, cmd: Queue, role: str
) -> DeskResult:
    if (cmd.view == "supervise") != (role == SUPERVISOR):
        raise ForbiddenError()
    term = cmd.term.strip().lower()
    after = cmd.after
    args = dict(
        actor=result.operator,
        view=cmd.view,
        soon=cmd.due_only,
        term=term,
        label=LABEL,
        infinity=MAX_DATE,
        at=result.at,
        limit=cmd.limit + 1,
        initial=after is None,
        rk=after.rank if after else 0,
        due=(after.due_at if after else None) or MAX_DATE,
        received=after.received_at if after else result.at,
        previous=after.id if after else UUID(int=0),
    )
    # Count and rows share a snapshot. The caller advances only past displayed rows.
    rows = (
        await db.execute(
            text("""
        WITH permitted AS (
          SELECT id,source_state,revision,duty,received_at,due_at,assignee,
                 CASE WHEN id::text=:term THEN 0 ELSE 1 END AS rank
          FROM data_case WHERE closed_at IS NULL
            AND (:view='supervise' OR (:view='mine' AND assignee=:actor)
                OR (:view='available' AND assignee IS NULL))
            AND (NOT :soon OR due_at <= CAST(:at AS timestamptz) + interval '24 hours')
            AND (:term='' OR strpos(id::text,:term)>0
                 OR strpos(CASE WHEN source_state='origin_review' THEN '核对资料出处'
                                WHEN source_state='reading_quality' THEN '读法质检异常'
                                WHEN source_state='source_return' THEN '原件质检退回'
                                ELSE CAST(:label AS text) END,:term)>0)
        ), page AS (
          SELECT * FROM permitted WHERE :initial OR
            (rank,coalesce(due_at,:infinity),received_at,id)
               > (:rk,:due,:received,:previous)
          ORDER BY rank,due_at NULLS LAST,received_at,id LIMIT :limit
        )
        SELECT page.*,n.total FROM (SELECT count(*) AS total FROM permitted) n
        LEFT JOIN page ON true ORDER BY rank,due_at NULLS LAST,received_at,id
    """),
            args,
        )
    ).all()
    return result.model_copy(
        update={
            "count": rows[0].total,
            "more": len(rows) > cmd.limit,
            "items": [_entry(r, role) for r in rows[: cmd.limit] if r.id],
        }
    )


async def _change(
    db: AsyncSession,
    result: DeskResult,
    cmd: Change,
    row,
    role: str,
    verify: Callable[[UUID], Awaitable[Principal]],
) -> DeskResult:
    if (cmd.action == "assign") != (role == SUPERVISOR):
        raise ForbiddenError()
    prior = (
        await db.execute(
            text("""
        SELECT * FROM data_case_event WHERE operation=:op
    """),
            {"op": cmd.operation},
        )
    ).one_or_none()
    target = cmd.recipient or result.operator
    if prior:
        if (
            prior.case_id,
            prior.actor,
            prior.kind,
            prior.next_actor,
            prior.reason,
            prior.revision,
        ) != (
            cmd.case_id,
            result.operator,
            cmd.action,
            target,
            cmd.reason,
            cmd.revision + 1,
        ):
            raise AppException("operation_conflict", 409)
        if row.revision != prior.revision or row.assignee != target:
            raise AppException("case_changed", 409)
        return result.model_copy(
            update={"receipt": cmd.operation, "revision": prior.revision}
        )
    if row.revision != cmd.revision or (cmd.action == "claim" and row.assignee):
        raise AppException("case_changed", 409)
    if target == row.assignee or (role == SUPERVISOR and result.operator == target):
        raise ForbiddenError()
    # Assignment grants no decision. Business review rechecks its subject and scope.
    receiver = await verify(target)
    if (
        receiver.actor_id != target
        or receiver.roles != (DUTY,)
        or receiver.app != APP
        or receiver.surface != "admin"
        or not receiver.session_epoch
    ):
        raise ForbiddenError()
    active = await db.scalar(
        text("""
        SELECT id FROM auth_user WHERE id=:target AND active AND surface='admin'
          AND organization='sunmoon-staff' AND session_epoch=:epoch
          AND issuer=:issuer AND subject=:subject FOR SHARE
    """),
        {
            "target": target,
            "epoch": receiver.session_epoch,
            "issuer": receiver.issuer,
            "subject": receiver.subject,
        },
    )
    if not active:
        raise ForbiddenError()
    await db.execute(
        text("""
        UPDATE data_case SET revision=revision+1,assignee=:target,assigned_epoch=:epoch
        WHERE id=:case
    """),
        {"target": target, "case": row.id, "epoch": receiver.session_epoch},
    )
    await db.execute(
        text("""
        INSERT INTO data_case_event(case_id,revision,operation,kind,
            actor,duty,previous_actor,next_actor,reason)
        VALUES (:case,:revision,:op,:kind,:actor,:role,:previous,:target,:reason)
    """),
        dict(
            case=row.id,
            revision=row.revision + 1,
            op=cmd.operation,
            kind=cmd.action,
            actor=result.operator,
            role=role,
            previous=row.assignee,
            target=target,
            reason=cmd.reason,
        ),
    )
    return result.model_copy(
        update={"receipt": cmd.operation, "revision": row.revision + 1}
    )


async def process(
    result: DeskResult,
    command: Queue | Inspect | Change | Receipt,
    verify: Callable[[UUID], Awaitable[Principal]],
) -> DeskResult:
    role = result.current
    if role not in (SUPERVISOR, DUTY):
        raise ForbiddenError()
    try:
        async with get_postgres().session_factory() as db, db.begin():
            if isinstance(command, Receipt):
                # A missing receipt is inconclusive. Never enter the mutation path.
                revision = await db.scalar(
                    text("""
                    SELECT revision FROM data_case_event
                     WHERE operation=:op AND actor=:actor AND duty=:duty
                       AND case_id=:case AND revision=:revision
                       AND kind IN ('claim','assign')
                    """),
                    dict(
                        op=command.operation,
                        actor=result.operator,
                        duty=role,
                        case=command.case_id,
                        revision=command.revision + 1,
                    ),
                )
                if not revision:
                    raise NotFoundError()
                return result.model_copy(
                    update={"receipt": command.operation, "revision": revision}
                )
            if isinstance(command, Queue):
                return await _list(db, result, command, role)
            row = (
                await db.execute(
                    text("""
                SELECT *,0 AS rank FROM data_case WHERE id=:id AND closed_at IS NULL
                 AND (:lead OR assignee=:actor OR assignee IS NULL) FOR UPDATE
            """),
                    {
                        "id": command.case_id,
                        "actor": result.operator,
                        "lead": role == SUPERVISOR,
                    },
                )
            ).one_or_none()
            if not row:
                raise NotFoundError()
            if isinstance(command, Change):
                return await _change(db, result, command, row, role, verify)
            if role != SUPERVISOR and not row.assignee:
                raise NotFoundError()
            if row.revision != command.revision:
                raise AppException("case_changed", 409)
            history = (
                await db.execute(
                    text("""
                SELECT revision,kind,created_at FROM data_case_event
                WHERE case_id=:id ORDER BY revision
            """),
                    {"id": row.id},
                )
            ).all()
            return result.model_copy(
                update={
                    "items": [_entry(row, role)],
                    "source_id": row.source_id if role == DUTY else None,
                    "history": [
                        Record(revision=r.revision, kind=r.kind, at=r.created_at)
                        for r in history
                    ],
                }
            )
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise AppException("operation_conflict", 409) from None
        raise
