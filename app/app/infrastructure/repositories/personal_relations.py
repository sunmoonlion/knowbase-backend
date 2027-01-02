"""Personal relation types use published definitions and current endpoint rights."""

from collections import defaultdict
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import NotFoundError
from app.domain import object_rules as g
from app.domain import personal_objects as p
from app.domain.object_assertions import Statement
from app.domain.user_data import conflict
from app.infrastructure.repositories import object_statements as statements
from app.infrastructure.repositories import personal_sources as sources
from app.infrastructure.repositories.object_evidence import definition


def kinds(domain: str, revision: UUID, policy: g.Rule) -> dict[str, p.Predicate]:
    labels = {e.code: e.name for e in policy.entities}
    return {
        r.code: p.Predicate(
            domain=domain,
            rule=revision,
            predicate=r.code,
            label=r.name,
            zone=policy.zone,
            source=r.source,
            target=r.target,
            source_label=labels[r.source],
            target_label=labels[r.target],
            exclusive=r.exclusive,
            since=policy.since,
            until=policy.until,
        )
        for r in policy.relations
    }


async def choices(db: AsyncSession, public: bool) -> list[p.Predicate]:
    rules = await sources.policies(db, public)
    return [
        kind
        for domain, policy in rules.items()
        if policy.active
        for kind in kinds(domain, policy.operation, policy.rule).values()
    ]


def entity(item: p.Object, domain: str, rule: g.Rule) -> str | None:
    if item.domain:
        return item.entity if item.domain == domain else None
    # A private description is not an alias for every similarly named type.
    matches = [e.code for e in rule.entities if item.entity in (e.code, e.name)]
    return matches[0] if len(matches) == 1 else None


async def check(
    db: AsyncSession, owner: str, rules: dict[str, sources.Rule], cmd: p.Connect
) -> None:
    active = rules.get(cmd.domain)
    if not active or not active.active or active.operation != cmd.rule:
        raise conflict("object_rule_inactive", "Use the current published rule")
    if cmd.source.identity == cmd.target.identity:
        raise conflict("personal_endpoints", "Choose two distinct objects")
    names = await sources.names(
        db, owner, rules, set(), {cmd.source.authority, cmd.target.authority}, lock=True
    )
    types = {}
    for ref in (cmd.source, cmd.target):
        n = names.get(ref.authority)
        if not n or (n.obj.identity, n.obj.domain) != (ref.identity, ref.domain):
            raise NotFoundError()
        kind = entity(n.obj, cmd.domain, active.rule)
        if not kind:
            raise conflict("personal_class", "Check the endpoint types")
        t = n.obj.term
        if t and (
            not t.overlaps(cmd.term)
            or cmd.term.since < t.since
            or t.until
            and (not cmd.term.until or cmd.term.until > t.until)
        ):
            raise conflict("personal_period", "Check the endpoint's effective period")
        types[ref.identity] = kind
    claim = Statement(
        **cmd.term.model_dump(),
        subject=cmd.source.identity,
        target=cmd.target.identity,
        predicate=cmd.predicate,
        rule=cmd.rule,
    )
    statements.classify_as(claim, active.rule, types)


async def visible(
    db: AsyncSession,
    rules: dict[str, sources.Rule],
    names: dict[UUID, sources.Name],
    domain: str,
    rule: UUID,
    predicate: str,
    origin: UUID,
    subject: UUID,
    authority: UUID,
    identity: UUID,
) -> p.Connection | None:
    scope = rules.get(domain)
    a, b = names.get(origin), names.get(authority)
    if (
        not scope
        or not a
        or not b
        or (a.obj.identity, b.obj.identity) != (subject, identity)
    ):
        return None
    # Retiring a definition stops new decisions, without rewriting old ones.
    config = (
        scope.rule
        if scope.operation == rule
        else (await definition(db, domain, rule))[0]
    )
    relation = kinds(domain, rule, config).get(predicate)
    if (
        not relation
        or entity(a.obj, domain, config) != relation.source
        or entity(b.obj, domain, config) != relation.target
    ):
        return None
    return p.Connection(**relation.model_dump(), origin=a.obj)


async def conflicts(
    db: AsyncSession, rows: list[p.Entry], at: datetime | None
) -> list[p.Entry]:
    """Private claims never change public counts."""
    groups: dict[tuple[str, UUID, str], list[tuple[int, Statement]]] = defaultdict(list)
    for index, row in enumerate(rows):
        edge = row.connection
        if edge and row.target and row.term:
            claim = Statement(
                **row.term.model_dump(),
                subject=edge.origin.identity,
                target=row.target.identity,
                rule=edge.rule,
                predicate=edge.predicate,
            )
            groups[edge.domain, edge.origin.identity, edge.predicate].append(
                (index, claim)
            )
    for (domain, _, _), group in groups.items():
        for index, claim in group:
            row = rows[index]
            edge = row.connection
            if not edge or not edge.exclusive:
                continue
            if any(
                s.target != claim.target and s.overlaps(claim) for _, s in group
            ) or (
                edge.origin.domain
                and await statements.related(
                    db, domain, claim, lock=False, public=True, at=at
                )
            ):
                rows[index] = row.model_copy(update={"state": "conflict"})
    return rows
