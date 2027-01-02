"""Confirmed public references and messages. Answers cannot change an assertion."""

from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.domain import object_feedback as f
from app.domain.object_assertions import Published
from app.domain.security import Principal
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import conflict
from app.infrastructure.messaging.durable_tasks import enqueue_task
from app.infrastructure.repositories import object_access as access
from app.infrastructure.repositories import object_public
from app.infrastructure.repositories.library_search import page_window

NOTIFY = "knowledge.object_feedback.v1"
_PAGE = 20
_CASES = """
    SELECT h.id AS feedback,h.assertion,s.domain,h.reported,h.support,h.instant,
           h.snapshot,h.owner,r.action,r.revision,r.decided_at AS updated
      FROM graph_feedback h JOIN graph_assertion s ON h.assertion=s.id
      JOIN graph_current_feedback r ON h.id=r.feedback
     WHERE ((CAST(:domain AS text) IS NULL AND h.owner=:actor) OR s.domain=:domain)
"""
_ALLOWED: dict[f.Action, set[f.Action]] = {
    "report": {"accept"},
    "accept": {"request", "resolve"},
    "request": {"supplement"},
    "supplement": {"request", "resolve"},
    "resolve": set(),
}


async def reviewer(
    db: AsyncSession, user: Principal, domain: str, assignment: UUID | None = None
) -> UUID:
    grant = await access.assigned(db, user, domain, assignment)
    if not grant.can_review:
        raise ForbiddenError()
    return grant.assignment


async def listing(
    db: AsyncSession,
    user: Principal,
    cursor: str | None,
    *,
    domain: str | None = None,
    assertion: UUID | None = None,
    open_only: bool = False,
) -> f.Page:
    scope = await reviewer(db, user, domain) if domain else None
    q = (
        _CASES
        + """
      AND (CAST(:assertion AS uuid) IS NULL OR s.id=:assertion)
      AND (NOT :open_only OR r.action<>'resolve')
    """
    )
    args = dict(
        domain=domain, actor=user.subject, assertion=assertion, open_only=open_only
    )
    size, stamp = (
        await db.execute(
            text(f"""
       SELECT count(*),sum(hashtextextended(concat(feedback,'/',revision),0))
        FROM ({q}) m
    """),
            args,
        )
    ).one()
    offset, after = page_window(
        [
            "feedback",
            user.subject,
            domain,
            str(scope),
            str(assertion),
            open_only,
            str(stamp),
        ],
        size,
        _PAGE,
        cursor,
    )
    rows = await db.execute(
        text(q + " ORDER BY updated DESC,feedback LIMIT :limit OFFSET :offset"),
        dict(args, limit=_PAGE, offset=offset),
    )
    return f.Page(
        items=[f.ListItem.model_validate(r, from_attributes=True) for r in rows],
        next_cursor=after,
    )


async def receipt(
    db: AsyncSession, user: Principal, operation: UUID, *, staff: bool
) -> f.Receipt:
    row = (
        await db.execute(
            text("""
        SELECT r.feedback,r.operation,r.revision,r.action,
               r.decided_at AS recorded,s.domain
          FROM graph_feedback_step r JOIN graph_feedback h ON h.id=r.feedback
          JOIN graph_assertion s ON h.assertion=s.id
         WHERE r.operation=:operation AND r.actor=:actor
           AND (r.assignment IS NOT NULL)=:staff
    """),
            dict(operation=operation, actor=user.subject, staff=staff),
        )
    ).one_or_none()
    if not row:
        raise NotFoundError()
    if staff:
        await reviewer(db, user, row.domain)
    return f.Receipt.model_validate(row, from_attributes=True)


async def thread(
    db: AsyncSession,
    user: Principal,
    key: UUID,
    *,
    domain: str | None = None,
    visible: bool = True,
    lock: bool = False,
) -> f.Thread:
    if domain:
        await reviewer(db, user, domain)
    row = (
        await db.execute(
            text(_CASES + " AND h.id=:key"),
            dict(domain=domain, actor=user.subject, key=key),
        )
    ).one_or_none()
    if not row:
        raise NotFoundError()
    steps = await db.execute(
        text("""
        SELECT revision,action,message,decided_at AS recorded,observed,notice
          FROM graph_feedback_step WHERE feedback=:key AND revision<=:revision
         ORDER BY revision
    """),
        dict(key=key, revision=row.revision),
    )
    history = [f.Step.model_validate(s, from_attributes=True) for s in steps]
    view = None
    if visible:
        try:
            view = await object_public.explanation(
                db, row.domain, row.assertion, row.instant, lock=lock
            )
        except NotFoundError:
            # Keep the personal thread when its original public evidence is gone.
            pass
    basis = (
        next((e for e in view.evidence if e.id == row.support), None) if view else None
    )
    signature = view.digest if view else None
    return f.Thread(
        **f.ListItem.model_validate(row, from_attributes=True).model_dump(),
        support=row.support,
        at=row.instant,
        history=history,
        current=Published.model_validate(view, from_attributes=True) if view else None,
        citation=basis,
        changed=row.snapshot != signature,
        digest=fingerprint([str(key), row.revision, signature]),
    )


async def _append(
    db: AsyncSession,
    user: Principal,
    key: UUID,
    cmd: f.MessageIn,
    request: str,
    action: f.Action,
    revision: int,
    observed: int | None,
) -> f.Receipt:
    staff = isinstance(cmd, f.Answer)
    await db.execute(
        text("""
        INSERT INTO graph_feedback_step(operation,feedback,revision,action,message,
               actor,assignment,request,observed,notice)
        VALUES(:op,:key,:revision,:action,:message,:actor,:assignment,
               :request,:observed,:notice)
    """),
        dict(
            op=cmd.operation,
            key=key,
            revision=revision,
            action=action,
            message=cmd.message,
            actor=user.subject,
            assignment=cmd.assignment if staff else None,
            request=request,
            observed=observed,
            notice="queued" if staff else None,
        ),
    )
    if staff:
        await enqueue_task(
            db,
            topic=NOTIFY,
            key=str(key),
            payload={"event": str(cmd.operation)},
            deduplication_key=f"{NOTIFY}:{cmd.operation}",
        )
    ack = await receipt(db, user, cmd.operation, staff=staff)
    await db.commit()
    return ack


async def report(
    db: AsyncSession, user: Principal, domain: str, assertion: UUID, cmd: f.Report
) -> f.Receipt:
    digest = fingerprint(
        ["report", domain, str(assertion), user.subject, cmd.model_dump(mode="json")]
    )
    await access.lock(db, domain, cmd.operation)
    if await access.seen(db, cmd.operation, digest):
        return await receipt(db, user, cmd.operation, staff=False)
    view = await object_public.explanation(db, domain, assertion, cmd.at, lock=True)
    if (
        view.revision != cmd.expected
        or view.digest != cmd.digest
        or not any(e.id == cmd.support for e in view.evidence)
    ):
        raise conflict(
            "feedback_changed", "Compare the current relationship and evidence"
        )
    key = uuid4()
    await db.execute(
        text("""
        INSERT INTO graph_feedback(id,owner,assertion,reported,support,instant,snapshot)
        VALUES(:key,:actor,:assertion,:revision,:support,:at,:snapshot)
    """),
        dict(
            key=key,
            actor=user.subject,
            assertion=assertion,
            revision=view.revision,
            support=cmd.support,
            at=cmd.at,
            snapshot=view.digest,
        ),
    )
    return await _append(db, user, key, cmd, digest, "report", 1, view.revision)


async def respond(
    db: AsyncSession,
    user: Principal,
    key: UUID,
    cmd: f.MessageIn,
    *,
    domain: str | None = None,
) -> f.Receipt:
    if isinstance(cmd, f.Answer):
        if not domain:
            raise ForbiddenError()
        action: f.Action = cmd.action
    elif not domain:
        action = "supplement"
    else:
        raise ForbiddenError()
    scope = domain or await db.scalar(
        text("""
        SELECT s.domain FROM graph_feedback h JOIN graph_assertion s ON h.assertion=s.id
         WHERE h.id=:key AND h.owner=:user
    """),
        dict(key=key, user=user.subject),
    )
    if not scope:
        raise NotFoundError()
    request = fingerprint(
        ["feedback", domain, str(key), user.subject, cmd.model_dump(mode="json")]
    )
    await access.lock(db, scope, cmd.operation)
    if isinstance(cmd, f.Answer):
        await reviewer(db, user, scope, cmd.assignment)
    if await access.seen(db, cmd.operation, request):
        return await receipt(db, user, cmd.operation, staff=domain is not None)
    item = await thread(db, user, key, domain=domain, lock=True)
    if (
        cmd.expected != item.revision
        or item.digest != cmd.digest
        or action not in _ALLOWED[item.action]
    ):
        raise conflict("feedback_changed", "Check the current feedback before replying")
    if domain and await db.scalar(
        text("SELECT owner=:actor FROM graph_feedback WHERE id=:key"),
        dict(actor=user.subject, key=key),
    ):
        raise ForbiddenError()
    return await _append(
        db,
        user,
        key,
        cmd,
        request,
        action,
        item.revision + 1,
        item.current.revision if item.current else None,
    )
