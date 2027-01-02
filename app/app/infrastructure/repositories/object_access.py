"""The object desk has no implicit access to a source, edition or private scope."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.standard_check import Separation
from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.domain import object_assertions as s
from app.domain import object_identities as i
from app.domain import object_rules as g
from app.domain.meaning_work import Term
from app.domain.security import Principal
from app.domain.user_data import conflict
from app.infrastructure.repositories.meaning_releases import released


async def domains(db: AsyncSession, user: Principal) -> list[g.Mandate]:
    if user.roles != ("knowbase.knowledge",):
        raise ForbiddenError()
    records = await db.execute(
        text("""
      SELECT domain,assignment,can_edit,can_review,can_publish
        FROM graph_mandate WHERE subject=:subject ORDER BY domain FOR SHARE
    """),
        dict(subject=user.subject),
    )
    return [g.Mandate.model_validate(row) for row in records.mappings()]


async def assigned(
    db: AsyncSession,
    user: Principal,
    domain: str,
    expected: UUID | None = None,
    *,
    receipt: bool = False,
) -> g.Mandate:
    for m in await domains(db, user):
        if m.domain == domain:
            if expected and m.assignment != expected:
                raise conflict(
                    "object_reassigned", "Check the current domain assignment"
                )
            return m
    if receipt:
        raise NotFoundError()
    raise ForbiddenError()


async def sources(db: AsyncSession, mandate: g.Mandate) -> list[g.Source]:
    rows = await db.execute(
        text("""
      SELECT channel,kind FROM graph_source WHERE domain=:key
      ORDER BY channel,kind FOR SHARE
    """),
        dict(key=mandate.domain),
    )
    return [g.Source.model_validate(row) for row in rows.mappings()]


async def meanings(db: AsyncSession) -> dict[UUID, g.Reference]:
    # Only public, released business definitions. Editing a graph does not
    # confer permission to inspect private or unreleased terminology.
    contexts = await db.scalars(
        text("""
        SELECT DISTINCT v.context FROM semantic_revision v
        JOIN semantic_intake i USING(batch,code) WHERE i.space='public'
        ORDER BY v.context
    """)
    )
    refs: dict[UUID, g.Reference] = {}
    for ctx in contexts:
        entries = await released(db, ctx)
        current = {d.version for d in entries}
        for doc in entries:
            if doc.kind == "role" or (
                isinstance(doc.document, Term)
                and set(doc.document.dependencies()) <= current
            ):
                refs[doc.version] = g.Reference.model_validate(
                    doc.model_dump(include={"version", "name", "revision", "kind"})
                )
    return refs


async def lock(db: AsyncSession, domain: str, operation: UUID) -> None:
    # The operation can only be won once, including across different domains.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(4917,hashtext(:op))"),
        dict(op=str(operation)),
    )
    await db.execute(
        text("SELECT pg_advisory_xact_lock(4918,hashtext(:key))"), dict(key=domain)
    )


async def recorded(
    db: AsyncSession,
    user: Principal,
    domain: str,
    cmd: i.Command | s.Command,
    digest: str,
) -> bool:
    grant = await assigned(db, user, domain, cmd.assignment)
    permitted = (
        grant.can_review
        if isinstance(cmd, (i.Review, s.Review))
        else grant.can_publish
        if isinstance(cmd, (i.Withdraw, s.Withdraw))
        else grant.can_edit
    )
    if not permitted:
        raise ForbiddenError()
    return await seen(db, cmd.operation, digest)


async def seen(db: AsyncSession, operation: UUID, digest: str) -> bool:
    previous = await db.scalar(
        text("""
        SELECT request FROM graph_operation WHERE operation=:op
        UNION ALL SELECT request FROM graph_rule_event WHERE operation=:op
        UNION ALL SELECT request FROM graph_feedback_step WHERE operation=:op
        UNION ALL SELECT request FROM graph_personal_event WHERE operation=:op
        """),
        dict(op=operation),
    )
    if previous is None:
        return False
    if previous != digest:
        raise conflict("object_operation_changed", "Check the original operation")
    return True


async def log(
    db: AsyncSession,
    user: Principal,
    domain: str,
    rule: UUID,
    cmd: i.Command | s.Command,
    digest: str,
    proof: Separation | None = None,
) -> None:
    await db.execute(
        text("""
        INSERT INTO graph_operation(operation,domain,rule,actor,assignment,
             action,reason,request,separation)
        VALUES(:op,:domain,:rule,:actor,:assignment,:action,:reason,:request,:proof)
    """),
        dict(
            op=cmd.operation,
            domain=domain,
            rule=rule,
            actor=user.subject,
            assignment=cmd.assignment,
            action=cmd.action,
            reason=cmd.reason,
            request=digest,
            proof=proof.model_dump_json() if proof else None,
        ),
    )
