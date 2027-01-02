"""Publish reviewed object rules without changing a single historical assertion."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.standard_check import Separation, StandardCheck
from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.domain import object_rules as g
from app.domain.security import Principal
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import conflict
from app.infrastructure.external.standard_staff import check_staff, require_separation
from app.infrastructure.repositories import object_access as access
from app.infrastructure.repositories.object_sources import impact

_FIELDS = """
    SELECT e.domain,e.operation,e.revision,e.action,e.reason,
           e.proposal,e.recorded,e.impact,
           draft.definition AS rule
    FROM graph_rule_event e JOIN graph_rule_event draft ON draft.operation=e.proposal
"""


async def receipt(db: AsyncSession, user: Principal, operation: UUID) -> g.Receipt:
    row = (
        (
            await db.execute(
                text(_FIELDS + " WHERE e.operation=:op AND e.actor=:actor"),
                dict(op=operation, actor=user.subject),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        raise NotFoundError()
    entry = g.Receipt.model_validate(row)
    await access.assigned(db, user, entry.domain, receipt=True)
    return entry


async def _state(
    db: AsyncSession, user: Principal, mandate: g.Mandate
) -> tuple[g.Desk, tuple[str, ...]]:
    args = dict(domain=mandate.domain)
    rows = await db.execute(
        text(
            _FIELDS
            + """
        WHERE e.domain=:domain AND e.revision IN (
            SELECT max(revision) FROM graph_rule_event WHERE domain=:domain
            GROUP BY action)
        ORDER BY e.revision DESC
    """
        ),
        args,
    )
    events = [g.Receipt.model_validate(row) for row in rows.mappings()]
    latest = events[0] if events else None
    last = next((e for e in events if e.action != "save"), None)
    authors = tuple(
        await db.scalars(
            text("""
      SELECT DISTINCT actor FROM graph_rule_event
        WHERE domain=:domain AND revision>:since AND action='save' ORDER BY actor
    """),
            dict(**args, since=last.revision if last else 0),
        )
    )
    return g.Desk(
        **mandate.model_dump(),
        sources=await access.sources(db, mandate),
        references=list((await access.meanings(db)).values()),
        revision=latest.revision if latest else 0,
        draft=latest if latest and latest.action == "save" else None,
        active=last if last and last.action == "publish" else None,
        previous=next((e for e in events if e.action == "publish"), None),
        contributed=user.subject in authors,
    ), authors


async def desk(db: AsyncSession, user: Principal, domain: str) -> g.Desk:
    details, _ = await _state(db, user, await access.assigned(db, user, domain))
    return details


def _definition(desk: g.Desk, cmd: g.Change) -> g.Rule:
    if cmd.expected != desk.revision:
        raise conflict("object_rules_changed", "Check the current object rules")
    if cmd.action == "retire":
        if not desk.active:
            raise conflict("object_inactive", "There is no active rule")
        return desk.active.rule
    if cmd.rule:
        rule = cmd.rule
    elif desk.draft:
        if desk.contributed:
            raise ForbiddenError()
        rule = desk.draft.rule
    else:
        raise conflict("object_draft_required", "Check the current draft")
    if any(
        g.Source(channel=i.channel, kind=i.kind) not in desk.sources
        for i in rule.identifiers
    ):
        raise ForbiddenError()
    available = {r.version: r.kind for r in desk.references}
    for group, kind in (
        (rule.entities, "role"),
        (rule.relations, "term"),
        (rule.attributes, "term"),
    ):
        if any(t.meaning and available.get(t.meaning) != kind for t in group):
            raise conflict("object_meaning_changed", "Check published definitions")
    return rule


async def _permission(
    db: AsyncSession, user: Principal, domain: str, cmd: g.Change
) -> g.Mandate:
    grant = await access.assigned(db, user, domain, cmd.assignment)
    if not (grant.can_edit if cmd.action == "save" else grant.can_publish):
        raise ForbiddenError()
    return grant


async def preview(
    db: AsyncSession, user: Principal, domain: str, cmd: g.Change
) -> g.Impact:
    panel, _ = await _state(db, user, await _permission(db, user, domain, cmd))
    return await impact(db, panel, _definition(panel, cmd), cmd)


async def _check(
    db: AsyncSession, user: Principal, scope: g.Mandate, command: g.Decision
) -> tuple[g.Impact, UUID, StandardCheck | None]:
    cmd = g.Change.model_validate(
        command.model_dump(include=set(g.Change.model_fields))
    )
    panel, people = await _state(db, user, scope)
    view = await impact(db, panel, _definition(panel, cmd), cmd)
    if view.digest != command.digest:
        raise conflict("object_impact_changed", "Preview the current evidence again")
    if cmd.action == "publish":
        if not panel.draft or not 0 < len(people) <= 128:
            raise ForbiddenError()
        proposal = panel.draft.operation
        return (
            view,
            proposal,
            StandardCheck(
                issuer=user.issuer,
                candidate=user.subject,
                participants=people,
                draft=proposal,
                version=panel.revision,
                kind="graph",
                reference=command.operation,
                scope=view.digest,
                action="publish",
            ),
        )
    if cmd.action == "retire" and panel.active:
        return view, panel.active.proposal, None
    return view, command.operation, None


async def _prior(
    db: AsyncSession, user: Principal, cmd: g.Decision, request: str
) -> g.Receipt | None:
    prior = await db.scalar(
        text("""
          SELECT request FROM graph_rule_event WHERE operation=:key
          UNION ALL SELECT 'other' FROM graph_operation WHERE operation=:key
        """),
        dict(key=cmd.operation),
    )
    if prior is None:
        return None
    if prior != request:
        raise conflict("object_operation_changed", "Check the original operation")
    return await receipt(db, user, cmd.operation)


async def decide(
    db: AsyncSession, user: Principal, domain: str, cmd: g.Decision
) -> g.Receipt:
    proof: Separation | None = None
    digest = fingerprint([user.subject, domain, cmd.model_dump(mode="json")])
    if cmd.action == "publish":
        scope = await _permission(db, user, domain, cmd)
        if prior := await _prior(db, user, cmd, digest):
            return prior
        _, _, check = await _check(db, user, scope, cmd)
        assert check
        await db.rollback()
        proof = await check_staff(check)
    await access.lock(db, domain, cmd.operation)
    scope = await _permission(db, user, domain, cmd)
    if prior := await _prior(db, user, cmd, digest):
        return prior
    view, proposal, check = await _check(db, user, scope, cmd)
    if check:
        if proof is None:
            raise ForbiddenError()
        require_separation(check, proof)
    await db.execute(
        text("""
        INSERT INTO graph_rule_event(operation,domain,revision,action,assignment,
            actor,reason,proposal,request,definition,impact,separation)
        VALUES(:op,:domain,:revision,:action,:assignment,:actor,:reason,:proposal,
               :request,:definition,:impact,:separation)
    """),
        dict(
            op=cmd.operation,
            domain=domain,
            revision=cmd.expected + 1,
            action=cmd.action,
            assignment=scope.assignment,
            actor=user.subject,
            reason=cmd.reason,
            proposal=proposal,
            request=digest,
            definition=cmd.rule.model_dump_json() if cmd.rule else None,
            impact=view.model_dump_json(),
            separation=proof.model_dump_json() if proof else None,
        ),
    )
    result = await receipt(db, user, cmd.operation)
    await db.commit()
    return result
