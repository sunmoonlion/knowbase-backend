"""One reviewed source per decision. A projection never restores revoked proof."""

from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.standard_check import Separation, StandardCheck
from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.domain import object_assertions as g
from app.domain.security import Principal
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import conflict
from app.infrastructure.external.standard_staff import check_staff, require_separation
from app.infrastructure.messaging.durable_tasks import enqueue_task
from app.infrastructure.repositories import (
    object_access as access,
)
from app.infrastructure.repositories import (
    object_citations as citations,
)
from app.infrastructure.repositories import (
    object_statements as review,
)

ADOPT = "assertion.adopt.v1"


async def adopt(db: AsyncSession, payload: dict[str, str]) -> None:
    # Only the revision advances. Every query checks the live sources first.
    await db.execute(
        text("""
       INSERT INTO graph_adoption(assertion,revision)
       SELECT v.assertion,v.revision FROM graph_verdict v
         JOIN graph_operation o USING(operation)
       WHERE v.operation=:op AND o.action IN ('approve','withdraw')
       ON CONFLICT(assertion) DO UPDATE
         SET revision=EXCLUDED.revision,adopted=clock_timestamp()
         WHERE graph_adoption.revision<EXCLUDED.revision
    """),
        dict(op=UUID(payload["operation"])),
    )


async def receipt(db: AsyncSession, user: Principal, operation: UUID) -> g.Receipt:
    row = (
        await db.execute(
            text("""
        SELECT v.operation,v.assertion,v.support,v.revision,o.recorded,o.action,
          o.domain,coalesce(a.revision,0) AS adopted
        FROM graph_verdict v JOIN graph_operation o USING(operation)
        LEFT JOIN graph_adoption a USING(assertion)
        WHERE v.operation=:op AND o.actor=:actor
    """),
            dict(op=operation, actor=user.subject),
        )
    ).one_or_none()
    if not row:
        raise NotFoundError()
    await access.assigned(db, user, row.domain, receipt=True)
    return g.Receipt.model_validate(row, from_attributes=True)


async def submit(
    db: AsyncSession, user: Principal, domain: str, cmd: g.Submit, digest: str
) -> tuple[UUID, UUID]:
    view = await review.preview(db, user, domain, cmd, lock=True)
    if cmd.expected != view.revision or cmd.digest != view.digest:
        raise conflict("object_preview_changed", "Compare the active evidence again")
    s = cmd.statement
    key = view.assertion or uuid4()
    await access.log(db, user, domain, s.rule, cmd, digest)
    if not view.assertion:
        await db.execute(
            text("""
            INSERT INTO graph_assertion
                (id,domain,signature,rule,subject,predicate,caption,exclusive,target,
                 value,fact,since,until,precision,ending)
            VALUES(:id,:domain,:signature,:rule,:subject,:predicate,:caption,
                 :exclusive,:target,:value,:fact,:since,:until,:precision,:ending)
        """),
            dict(
                s.model_dump(),
                id=key,
                domain=domain,
                signature=review.signature(domain, s),
                exclusive=view.exclusive,
                caption=view.caption,
                value=s.value.model_dump_json() if s.value is not None else None,
            ),
        )
    support = cmd.replaces or uuid4()
    if not cmd.replaces:
        await db.execute(
            text("""
            INSERT INTO graph_support
                (id,assertion,arrival,edition,field,pin,part,line,digest,stance)
            VALUES(:op,:key,:arrival,:edition,:field,:pin,:part,:line,:digest,:stance)
        """),
            dict(view.position.model_dump(), op=support, key=key, stance=cmd.stance),
        )
    return key, support


async def current(
    db: AsyncSession, user: Principal, domain: str, cmd: g.Review | g.Withdraw
) -> g.Detail:
    view = await review.detail(db, domain, user.subject, cmd.assertion, lock=True)
    if cmd.expected != view.revision or view.digest != cmd.digest:
        raise conflict(
            "object_assertion_changed", "Review the assertion and its sources"
        )
    return view


async def independent(
    db: AsyncSession, user: Principal, domain: str, view: g.Detail, cmd: g.Review
) -> StandardCheck:
    existing = next((p for p in view.evidence if p.id == cmd.support), None)
    if (
        not existing
        or existing.operation != cmd.proposal
        or existing.action != "submit"
        or not view.active
    ):
        raise conflict("object_proposal_changed", "Choose the current proposal")
    authors = tuple(
        await db.scalars(
            text("""
        SELECT DISTINCT a.actor FROM graph_verdict v JOIN graph_operation a
          USING(operation) WHERE v.support=:id AND a.action='submit' ORDER BY a.actor
    """),
            dict(id=cmd.support),
        )
    )
    if user.subject in authors or not 0 < len(authors) <= 128:
        raise ForbiddenError()
    reviewed = await citations.position(
        db, user, domain, cmd.assignment, cmd.read, existing.line
    )
    if reviewed.model_dump() != existing.model_dump(
        include=set(g.Position.model_fields)
    ):
        raise conflict("object_read_mismatch", "Compare this exact edition and reading")
    return StandardCheck(
        issuer=user.issuer,
        candidate=user.subject,
        participants=authors,
        draft=cmd.proposal,
        version=cmd.expected,
        kind="graph",
        reference=cmd.operation,
        scope=fingerprint([view.digest, cmd.model_dump(mode="json")]),
        action="review",
    )


async def decide(
    db: AsyncSession, user: Principal, domain: str, cmd: g.Command
) -> g.Receipt:
    digest = fingerprint(
        ["assertion", domain, user.subject, cmd.model_dump(mode="json")]
    )
    proof: Separation | None = None
    if isinstance(cmd, g.Review):
        if await access.recorded(db, user, domain, cmd, digest):
            return await receipt(db, user, cmd.operation)
        info = await current(db, user, domain, cmd)
        check = await independent(db, user, domain, info, cmd)
        await db.rollback()
        proof = await check_staff(check)
    await access.lock(db, domain, cmd.operation)
    if await access.recorded(db, user, domain, cmd, digest):
        return await receipt(db, user, cmd.operation)
    if isinstance(cmd, g.Submit):
        key, basis = await submit(db, user, domain, cmd, digest)
    else:
        key, basis = cmd.assertion, cmd.support
        view = await current(db, user, domain, cmd)
        if isinstance(cmd, g.Review):
            if not proof:
                raise ForbiddenError()
            require_separation(await independent(db, user, domain, view, cmd), proof)
        elif not any(b.id == basis and b.action == "approve" for b in view.evidence):
            raise conflict(
                "object_support_inactive", "Only approved evidence can be withdrawn"
            )
        await access.log(db, user, domain, view.rule, cmd, digest, proof)
    await db.execute(
        text("""
        INSERT INTO graph_verdict
            (operation,assertion,support,revision,proposal,reading)
        VALUES(:op,:id,:support,:revision,:proposal,:read)
    """),
        dict(
            op=cmd.operation,
            id=key,
            support=basis,
            revision=cmd.expected + 1,
            proposal=cmd.proposal if isinstance(cmd, g.Review) else None,
            read=cmd.read if not isinstance(cmd, g.Withdraw) else None,
        ),
    )
    if cmd.action in ("approve", "withdraw"):
        await enqueue_task(
            db,
            topic=ADOPT,
            key=str(key),
            payload={"operation": str(cmd.operation)},
            deduplication_key=f"{ADOPT}:{cmd.operation}",
        )
    result = await receipt(db, user, cmd.operation)
    await db.commit()
    return result
