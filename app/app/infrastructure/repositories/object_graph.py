"""Build both desks' one-hop queries from live evidence, before ranking or counting."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Integer,
    Select,
    String,
    Text,
    and_,
    case,
    cast,
    column,
    exists,
    func,
    literal,
    or_,
    select,
    table,
    true,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import CTE, LateralFromClause

from app.application.errors.exceptions import NotFoundError
from app.domain import object_assertions as g
from app.domain.chart_of_accounts import CHART, CHART_VERSION
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.repositories import object_evidence as e
from app.infrastructure.repositories.library_search import page_window
from app.infrastructure.repositories.object_citations import current_reading
from app.infrastructure.repositories.object_scans import BATCH
from app.infrastructure.repositories.standard_fields import Standard
from app.infrastructure.repositories.standard_meanings import traces

statement = table(
    "graph_assertion",
    *[
        column(k)
        for k in (
            "id",
            "domain",
            "rule",
            "signature",
            "subject",
            "target",
            "since",
            "until",
            "value",
            "fact",
            "exclusive",
            "precision",
            "ending",
        )
    ],
    column("predicate", String),
    column("caption", String),
)
basis = table(
    "graph_support",
    *[
        column(k)
        for k in (
            "id",
            "assertion",
            "arrival",
            "edition",
            "pin",
            "part",
            "line",
            "digest",
            "stance",
        )
    ],
    column("field", String),
)
verdict = table(
    "graph_last_support",
    *[
        column(k)
        for k in (
            "operation",
            "assertion",
            "support",
            "action",
            "proposal",
            "recorded",
            "actor",
        )
    ],
    column("revision", Integer),
)
journal = table("graph_verdict", column("assertion"), column("revision", Integer))
adoption = table("graph_adoption", column("assertion"), column("revision", Integer))


def names(domain: str, *, lock: bool = False) -> CTE:
    return e.approvals(domain, lock=lock).cte()


def supported(domain: str, *, lock: bool = False) -> CTE:
    src = e.evidence(domain, lock=lock)
    b = basis.c
    v = verdict.c
    return (
        select(
            basis,
            v.operation,
            v.action,
            v.actor,
            v.recorded,
            v.revision,
            src.c.channel,
            src.c.version,
            src.c.material,
            src.c.origin["evidence"].astext.label("evidence"),
        )
        .select_from(
            basis.join(
                src, (b.edition == src.c.edition) & (b.arrival == src.c.arrival)
            ).join(verdict, v.support == b.id)
        )
        .where(
            (b.field == "original")
            | current_reading(b.edition, b.pin, b.field).correlate(basis).exists()
        )
        .cte()
    )


def timed(
    at: datetime | None, start: ColumnElement, end: ColumnElement, ending: ColumnElement
) -> ColumnElement[bool]:
    return (
        true()
        if at is None
        else and_(start <= at, ending != "unknown", or_(end.is_(None), end > at))
    )


async def summary(
    db: AsyncSession,
    domain: str,
    n: CTE,
    at: datetime | None = None,
    *,
    lock: bool = False,
    public: bool = False,
) -> CTE:
    s = statement.c
    rules = set(
        await db.scalars(
            select(Standard.rule)
            .join(statement, s.fact == Standard.id)
            .where(s.domain == domain)
            .distinct()
        )
    )
    invalid = [
        code for code, trace in (await traces(db, rules)).items() if not trace.available
    ]
    available = select(Standard.id).where(
        Standard.rule.not_in(invalid),
        Standard.chart_version == CHART_VERSION,
        Standard.code.in_(list(CHART)),
    )

    def label_for(identity: ColumnElement) -> LateralFromClause:
        return (
            select(
                n.c.identity,
                func.jsonb_build_object(
                    "label",
                    n.c.label,
                    "identifier",
                    n.c.identifier,
                    "namespace",
                    n.c.namespace,
                ).label("name"),
            )
            .where(
                n.c.identity == identity,
                timed(at, n.c.since, n.c.until, n.c.ending),
                or_(n.c.until.is_(None), n.c.until > s.since),
                or_(s.until.is_(None), s.until > n.c.since),
            )
            .order_by(n.c.since.desc(), n.c.recorded.desc(), n.c.operation)
            .limit(1)
            .correlate(statement)
            .lateral()
        )

    a, b = label_for(s.subject), label_for(s.target)
    live = supported(domain, lock=lock)
    c = live.c
    favorable = (c.action == "approve") & (c.stance == "supports")
    against = (c.action == "approve") & (c.stance == "disputes")
    count = func.count()
    # The first independent basis stays in service as others are reviewed.
    # An approved objection blocks a read immediately, before event delivery.
    accepted = favorable & (c.revision <= adoption.c.revision)
    # Removing one basis changes the public revision immediately. Other
    # reviews cannot advance the public timestamp or expose unpublished work.
    changed = accepted | (c.action == "withdraw")
    totals = (
        select(
            c.assertion,
            (
                func.max(c.recorded).filter(changed) if public else func.max(c.recorded)
            ).label("updated"),
            func.max(c.revision).filter(changed).label("last_public"),
            count.filter(accepted).label("issued"),
            count.filter(c.action == "submit").label("pending"),
            count.filter(favorable).label("basis"),
            func.min(c.revision).filter(favorable).label("first_live"),
            count.filter(against).label("against"),
        )
        .select_from(live.outerjoin(adoption, adoption.c.assertion == c.assertion))
        .group_by(c.assertion)
        .cte()
    )
    t = totals.c
    grouped = (
        select(
            s.id.label("assertion"),
            s.rule,
            s.subject,
            s.target,
            s.predicate,
            s.value,
            s.fact,
            s.since,
            s.until,
            s.ending,
            s.precision,
            s.caption,
            e.zone(s.rule).label("zone"),
            s.exclusive,
            (
                t.last_public
                if public
                else select(func.max(journal.c.revision))
                .where(journal.c.assertion == s.id)
                .correlate(statement)
                .scalar_subquery()
            ).label("revision"),
            t.issued,
            t.pending,
            t.basis,
            t.against,
            t.first_live,
            t.updated,
            func.coalesce(adoption.c.revision, 0).label("adopted"),
            a.c.name.label("subject_name"),
            b.c.name.label("target_name"),
        )
        .select_from(
            statement.join(totals, t.assertion == s.id)
            .join(a, a.c.identity == s.subject)
            .outerjoin(b, b.c.identity == s.target)
            .outerjoin(adoption, adoption.c.assertion == s.id)
        )
        .where(
            s.domain == domain,
            or_(s.fact.is_(None), s.fact.in_(available)),
            or_(s.target.is_(None), b.c.identity.is_not(None)),
            timed(at, s.since, s.until, s.ending),
        )
        .cte()
    )
    own = grouped.c
    other = grouped.alias()
    # A rival approved for an overlapping interval prevents either decision
    # being selected by recency, including before its projection is refreshed.
    different = (
        exists()
        .where(
            other.c.assertion != own.assertion,
            other.c.basis > 0,
            other.c.subject == own.subject,
            other.c.predicate == own.predicate,
            other.c.target != own.target,
            or_(other.c.exclusive, own.exclusive),
            or_(own.until.is_(None), other.c.since < own.until),
            or_(other.c.until.is_(None), own.since < other.c.until),
        )
        .correlate(grouped)
    )
    state = case(
        ((own.basis > 0) & ((own.against > 0) | different), "conflict"),
        ((own.basis > 0) & (own.adopted >= own.first_live), "active"),
        (own.basis > 0, "updating"),
        (own.pending > 0, "checking"),
        else_="inactive",
    )
    query = select(grouped, state.label("state"))
    if public:
        query = query.where(state == "active")
    return query.cte()


async def neighborhood(
    db: AsyncSession, domain: str, at: datetime | None, public: bool
) -> tuple[CTE, CTE]:
    n = names(domain)
    graph = await summary(db, domain, n, at, public=public)
    endpoints = (
        select(graph.c.subject.label("identity"), graph.c.assertion)
        .union(
            select(graph.c.target, graph.c.assertion).where(graph.c.target.is_not(None))
        )
        .cte()
    )
    visible = (
        select(
            endpoints.c.identity,
            func.max(graph.c.updated).label("latest"),
            func.count()
            .filter((graph.c.state == "active") & graph.c.target.is_not(None))
            .label("relations"),
            func.count()
            .filter((graph.c.state == "conflict") | (graph.c.pending > 0))
            .label("pending"),
        )
        .select_from(endpoints.join(graph, graph.c.assertion == endpoints.c.assertion))
        .group_by(endpoints.c.identity)
        .cte()
    )
    return n, visible


async def window(
    db: AsyncSession, listing: Select, scope: list[object], cursor: str | None
) -> tuple[int, str | None]:
    filtered = listing.order_by(None).subquery()
    # The visible members and revisions bind the cursor. Revocation can keep
    # a total unchanged when a new member arrives in the same window.
    count, version = (
        await db.execute(
            select(
                func.count(),
                func.sum(
                    func.hashtextextended(
                        func.concat(
                            filtered.c.key,
                            "/",
                            filtered.c.revision,
                            "/",
                            filtered.c.updated,
                        ),
                        0,
                    )
                ),
            ).select_from(filtered)
        )
    ).one()
    return page_window([*scope, str(version)], count, BATCH, cursor)


async def records(
    db: AsyncSession,
    domain: str,
    actor: str,
    q: str = "",
    entity: str | None = None,
    at: datetime | None = None,
    cursor: str | None = None,
    identity: UUID | None = None,
    *,
    public: bool = False,
) -> g.Records | g.Account:
    n, links = await neighborhood(db, domain, at, public)
    in_time = timed(at, n.c.since, n.c.until, n.c.ending)
    matches = (
        n.c.identifier.icontains(q, autoescape=True)
        | n.c.label.icontains(q, autoescape=True)
        | (cast(n.c.identity, Text) == q)
    )
    exact = (func.lower(n.c.identifier) == q.lower()) | (cast(n.c.identity, Text) == q)
    candidates = select(
        n.c.identity,
        func.bool_or(exact).label("exact"),
        func.string_agg(
            cast(n.c.operation, Text), aggregate_order_by(literal(","), n.c.operation)
        ).label("revision"),
        func.max(n.c.recorded).label("updated"),
    ).where(in_time)
    if entity:
        candidates = candidates.where(n.c.entity == entity)
    if identity:
        candidates = candidates.where(n.c.identity == identity)
    if q:
        candidates = candidates.having(func.bool_or(matches))
    hits = candidates.group_by(n.c.identity).cte()
    top = (
        select(n)
        .where(in_time)
        .distinct(n.c.identity)
        .order_by(
            n.c.identity,
            exact.desc(),
            matches.desc(),
            n.c.since.desc(),
            n.c.recorded.desc(),
            n.c.operation,
        )
        .cte()
    )
    listing = (
        select(
            top.c.identity.label("key"),
            top.c.entity,
            top.c.label,
            top.c.namespace,
            top.c.identifier,
            hits.c.revision,
            func.greatest(hits.c.updated, links.c.latest).label("updated"),
            func.coalesce(links.c.relations, 0).label("relations"),
            func.coalesce(links.c.pending, 0).label("pending"),
        )
        .select_from(
            hits.join(top, top.c.identity == hits.c.identity).outerjoin(
                links, links.c.identity == hits.c.identity
            )
        )
        .order_by(hits.c.exact.desc(), column("updated").desc(), top.c.identity)
    )
    start, after = (
        (0, None)
        if identity
        else await window(
            db, listing, ["objects", domain, actor, q, entity, str(at), public], cursor
        )
    )
    rows = (await db.execute(listing.limit(BATCH).offset(start))).all()
    items = [
        g.Hit(
            identity=row.key,
            entity=row.entity,
            label=row.label,
            namespace=row.namespace,
            identifier=row.identifier,
            revision=fingerprint(row.revision),
            updated=row.updated,
            relations=row.relations,
        )
        for row in rows
    ]
    if identity:
        if not items:
            raise NotFoundError()
        versions = await db.execute(
            select(n)
            .where(n.c.identity == identity)
            .order_by(n.c.since.desc(), n.c.recorded.desc(), n.c.operation)
        )
        return g.Account(
            **items[0].model_dump(),
            pending=rows[0].pending,
            names=[
                g.Name.model_validate(row, from_attributes=True) for row in versions
            ],
        )
    return g.Records(items=items, next_cursor=after)


def as_summary(row: Row, public: bool) -> g.Summary:
    result = g.Summary.model_validate(row, from_attributes=True)
    return result.model_copy(update={"basis": row.issued}) if public else result


async def assertions(
    db: AsyncSession,
    domain: str,
    actor: str,
    identity: UUID | None,
    direction: str,
    predicate: str | None,
    at: datetime | None,
    state: g.State | None,
    cursor: str | None,
    waiting: bool,
    *,
    public: bool = False,
) -> g.Queue:
    n = names(domain)
    all_rows = await summary(db, domain, n, at, public=public)
    r = all_rows.c
    query = select(all_rows, r.assertion.label("key"))
    if identity:
        outgoing = r.subject == identity
        incoming = r.target == identity
        query = query.where(
            outgoing
            if direction == "out"
            else incoming
            if direction == "in"
            else outgoing | incoming
        )
    if predicate:
        query = query.where(r.predicate == predicate)
    if state:
        query = query.where(r.state == state)
    if waiting:
        query = query.where(r.pending > 0)
    start, after = await window(
        db,
        query,
        [
            "links",
            domain,
            actor,
            str(identity),
            direction,
            predicate,
            str(at),
            state,
            waiting,
            public,
        ],
        cursor,
    )
    events = await db.execute(
        query.order_by(r.since.desc(), r.assertion).limit(BATCH).offset(start)
    )
    return g.Queue(
        items=[as_summary(row, public) for row in events],
        next_cursor=after,
    )
