"""Re-evaluate the endpoints, current public proof and overlap before each decision."""

from datetime import UTC, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.domain import object_assertions as g
from app.domain import object_rules as rules
from app.domain.security import Principal
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import conflict
from app.infrastructure.repositories import object_access as access
from app.infrastructure.repositories import object_citations as citations
from app.infrastructure.repositories import object_evidence as evidence
from app.infrastructure.repositories import object_graph as graph
from app.infrastructure.repositories.standard_fields import Standard
from app.infrastructure.repositories.standard_meanings import traces


async def supports(
    db: AsyncSession, domain: str, actor: str, assertion: UUID, *, lock: bool
) -> list[g.Support]:
    table = graph.supported(domain, lock=lock)
    c = table.c
    items = (
        await db.execute(select(table).where(c.assertion == assertion).order_by(c.id))
    ).all()
    if not items:
        return []
    history: dict[UUID, list[g.Event]] = {r.id: [] for r in items}
    events = await db.execute(
        text("""
        SELECT v.support,v.operation,v.revision,a.recorded,a.action,a.reason
        FROM graph_verdict v JOIN graph_operation a USING(operation)
        WHERE v.assertion=:item AND v.support=ANY(CAST(:ids AS uuid[]))
        ORDER BY revision DESC
    """),
        dict(item=assertion, ids=list(history)),
    )
    for event in events:
        history[event.support].append(
            g.Event.model_validate(event, from_attributes=True)
        )
    return [
        g.Support(
            **{
                k: getattr(row, k)
                for k in g.Support.model_fields
                if k not in ("history", "own")
            },
            history=history[row.id],
            own=row.actor == actor,
        )
        for row in items
    ]


def signature(domain: str, value: g.Statement) -> str:
    data = value.model_dump(mode="json")
    for field, dt in [("since", value.since), ("until", value.until)]:
        if dt is not None:
            data[field] = dt.astimezone(UTC).isoformat()
    return fingerprint([domain, data])


async def involved(
    db: AsyncSession, domain: str, value: g.Statement, *, lock: bool
) -> dict[UUID, list[tuple[UUID, g.Endpoint]]]:
    names = graph.names(domain, lock=lock)
    a = names.c
    entries = await db.execute(
        select(a.identity, a.operation, a.label, a.namespace, a.identifier)
        .where(
            a.identity.in_([value.subject, value.target]),
            or_(a.until.is_(None), a.until > value.since),
            a.since < value.until if value.until else true(),
        )
        .order_by(a.since.desc(), a.recorded.desc(), a.operation)
    )
    by_id: dict[UUID, list[tuple[UUID, g.Endpoint]]] = {}
    for row in entries:
        by_id.setdefault(row.identity, []).append(
            (row.operation, g.Endpoint.model_validate(row, from_attributes=True))
        )
    if value.subject not in by_id or (value.target and value.target not in by_id):
        raise NotFoundError()
    return by_id


async def related(
    db: AsyncSession,
    domain: str,
    value: g.Statement,
    *,
    lock: bool,
    public: bool = False,
    at: datetime | None = None,
) -> list[UUID]:
    if not value.target:
        return []
    row = (
        await graph.summary(
            db, domain, graph.names(domain, lock=lock), at=at, lock=lock, public=public
        )
    ).c
    query = select(row.assertion).where(
        row.subject == value.subject,
        row.predicate == value.predicate,
        row.target != value.target,
        row.basis > 0,
        or_(row.until.is_(None), row.until > value.since),
    )
    if value.until:
        query = query.where(row.since < value.until)
    return list(await db.scalars(query.order_by(row.assertion)))


async def observation(
    db: AsyncSession, key: UUID | None, proof: list[g.Support] | list[g.Citation]
) -> g.Fact | None:
    if not key:
        return None
    # Each proposal already proved the derivation within the cited reading.
    row = await db.get(Standard, key)
    same = next((x for x in proof if row and x.pin == row.rendition_id), None)
    if (
        not row
        or not same
        or any(not v.available for v in (await traces(db, {row.rule})).values())
    ):
        raise NotFoundError()
    return citations.observation(row, same.line)


async def detail(
    db: AsyncSession,
    domain: str,
    actor: str,
    assertion: UUID,
    *,
    lock: bool = False,
    at: datetime | None = None,
) -> g.Detail:
    rows = await graph.summary(
        db, domain, graph.names(domain, lock=lock), at, lock=lock
    )
    r = (
        await db.execute(select(rows).where(rows.c.assertion == assertion))
    ).one_or_none()
    if not r:
        raise NotFoundError()
    view = g.Summary.model_validate(r, from_attributes=True)
    statement = g.Statement.model_validate(r, from_attributes=True)
    _rule, active = await evidence.definition(db, domain, r.rule)
    references = await supports(db, domain, actor, assertion, lock=lock)
    if not references or max(x.revision for x in references) > r.revision:
        raise conflict("object_sources_changed", "Check current evidence")
    endpoints = await involved(db, domain, statement, lock=lock)
    others = (
        await related(db, domain, statement, lock=lock)
        if r.exclusive or r.state == "conflict"
        else []
    )
    standard = await observation(db, r.fact, references)
    digest = fingerprint(
        [
            str(assertion),
            r.revision,
            active,
            str(endpoints),
            str(others),
            [str(p.operation) for p in references],
        ]
    )
    return g.Detail(
        **view.model_dump(),
        evidence=references,
        active=active,
        conflicts=others,
        standard=standard,
        digest=digest,
    )


def classify_as(
    claim: g.Statement, config: rules.Rule, entities: dict[UUID, str]
) -> tuple[str, bool]:
    if claim.since < config.since or (
        config.until and (not claim.until or claim.until > config.until)
    ):
        raise conflict(
            "object_rule_period", "Keep the statement within the rule period"
        )
    if not claim.aligned(ZoneInfo(config.zone)):
        raise conflict("object_date_precision", "Align the claim to its business time")
    if claim.target:
        for r in config.relations:
            if (
                r.code == claim.predicate
                and r.source == entities.get(claim.subject)
                and r.target == entities.get(claim.target)
            ):
                return r.name, r.exclusive
    else:
        kind = claim.value.kind if claim.value else "fact"
        for attr in config.attributes:
            if (
                attr.code == claim.predicate
                and attr.source == entities.get(claim.subject)
                and attr.value == kind
            ):
                return attr.name, False
    raise conflict("object_type_changed", "Check the class, value and direction")


async def classify(
    db: AsyncSession, domain: str, claim: g.Statement, config: rules.Rule
) -> tuple[str, bool]:
    entities = dict(
        (
            await db.execute(
                text("""
        SELECT id,entity FROM graph_identity WHERE domain=:domain
          AND (id=:a OR id=:b)
    """),
                dict(domain=domain, a=claim.subject, b=claim.target),
            )
        )
        .tuples()
        .all()
    )
    return classify_as(claim, config, entities)


async def preview(
    db: AsyncSession, user: Principal, domain: str, plan: g.Plan, *, lock: bool = False
) -> g.Preview:
    if not (await access.assigned(db, user, domain, plan.assignment)).can_edit:
        raise ForbiddenError()
    claim = plan.statement
    config, active = await evidence.definition(db, domain, claim.rule)
    if not active:
        raise conflict("object_rule_inactive", "Use the current published rule")
    names = await involved(db, domain, claim, lock=lock)
    label, exclusive = await classify(db, domain, claim, config)
    pos = await citations.position(
        db, user, domain, plan.assignment, plan.read, plan.line
    )
    if claim.fact:
        facts = await citations.facts(db, user, domain, plan.assignment, plan.read)
        if not any(f.fact == claim.fact and f.line == plan.line for f in facts):
            raise conflict("object_fact_changed", "Cite the original line of this fact")
    key = signature(domain, claim)
    row = graph.statement.c
    assertion = await db.scalar(
        select(row.id).where(row.domain == domain, row.signature == key)
    )
    revision = 0
    ref = None
    if assertion:
        revision = (
            await db.scalar(
                text("SELECT max(revision) FROM graph_verdict WHERE assertion=:key"),
                dict(key=assertion),
            )
            or 0
        )
        old = (
            await db.execute(
                text("""
            SELECT b.id,b.stance,v.action FROM graph_support b
            JOIN graph_last_support v ON v.support=b.id
            WHERE b.assertion=:id AND b.arrival=:arrival AND b.field=:field
              AND b.pin=:pin AND b.part=:part AND b.line=:line
        """),
                dict(
                    id=assertion,
                    arrival=pos.arrival,
                    field=pos.field,
                    pin=pos.pin,
                    part=pos.part,
                    line=pos.line,
                ),
            )
        ).one_or_none()
        if old:
            if old.action != "return" or old.stance != plan.stance:
                raise conflict(
                    "object_duplicate_citation", "Review the original location"
                )
            ref = old.id
    if plan.replaces != ref:
        raise conflict("object_return_changed", "Review this returned item")
    rivals = await related(db, domain, claim, lock=lock) if exclusive else []
    digest = fingerprint(
        [
            key,
            str(names),
            revision,
            str(rivals),
            pos.model_dump(mode="json"),
            plan.stance,
            str(ref),
        ]
    )
    return g.Preview(
        assertion=assertion,
        revision=revision,
        caption=label,
        subject=names[claim.subject][0][1],
        target=names[claim.target][0][1] if claim.target else None,
        exclusive=exclusive,
        position=pos,
        conflicts=rivals,
        digest=digest,
    )
