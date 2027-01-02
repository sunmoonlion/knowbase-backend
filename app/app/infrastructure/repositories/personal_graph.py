"""Read the personal graph from authorized decisions, without promoting them."""

from collections import defaultdict
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import NotFoundError
from app.domain import object_assertions as g
from app.domain import personal_objects as p
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.repositories import (
    object_graph,
    personal_objects,
    personal_sources,
)
from app.infrastructure.repositories.library_search import page_window

LIMIT = 20


def endpoint(item: p.Object) -> g.Endpoint:
    return g.Endpoint(
        label=item.label,
        namespace=item.namespace or "personal",
        identifier=item.identifier or str(item.identity),
    )


async def records(
    db: AsyncSession,
    owner: str,
    public: bool,
    at: datetime | None,
    *,
    identity: UUID | None = None,
    q: str = "",
    entity: str | None = None,
    cursor: str | None = None,
) -> p.Directory | p.Profile:
    _, entries = await personal_objects.view(
        db, owner, await personal_sources.policies(db, public), None, at=at
    )
    related: dict[UUID, list[p.Entry]] = defaultdict(list)
    nodes: dict[UUID, p.Object] = {}
    external: dict[str, set[UUID]] = defaultdict(set)
    for row in entries:
        if not row.target or row.state not in ("linked", "automatic"):
            continue
        for item in (row.target, row.connection.origin if row.connection else None):
            if not item or identity and item.identity != identity:
                continue
            nodes[item.identity] = item
            related[item.identity].append(row)
            if item.domain:
                external[item.domain].add(item.identity)
    labels: dict[UUID, list[g.Label]] = defaultdict(list)
    for domain, keys in external.items():
        n = object_graph.names(domain)
        available = (
            select(n)
            .where(
                n.c.identity.in_(keys),
                object_graph.timed(at, n.c.since, n.c.until, n.c.ending),
            )
            .order_by(n.c.since.desc(), n.c.recorded.desc(), n.c.operation)
        )
        for source in await db.execute(available):
            labels[source.identity].append(
                g.Label.model_validate(source, from_attributes=True)
            )
    items: list[p.Node] = []
    exact: set[UUID] = set()
    query = q.casefold()
    entities: set[str] = set()
    for key, item in nodes.items():
        aliases = labels[key]
        if item.domain and not aliases:
            continue
        entities.add(item.entity)
        if entity and item.entity != entity:
            continue
        names = [
            g.Endpoint.model_validate(a, from_attributes=True) for a in aliases
        ] or [endpoint(item)]
        if query == str(key):
            exact.add(key)
        elif query:
            names = [
                n
                for n in names
                if query in n.label.casefold() or query in n.identifier.casefold()
            ]
            if not names:
                continue
            names.sort(key=lambda n: query != n.identifier.casefold())
            if query == names[0].identifier.casefold():
                exact.add(key)
        rows = related[key]
        node = p.Node(
            **names[0].model_dump(),
            identity=key,
            entity=item.entity,
            domain=item.domain,
            updated=max(row.sheet.updated for row in rows),
            relations=sum(row.connection is not None for row in rows),
            revision=fingerprint(
                [
                    sorted((str(r.candidate), r.revision, r.digest) for r in rows),
                    [a.model_dump(mode="json") for a in aliases],
                ]
            ),
        )
        if identity:
            return p.Profile(**node.model_dump(), names=aliases)
        items.append(node)
    if identity:
        raise NotFoundError()
    items.sort(
        key=lambda n: (n.identity not in exact, -n.updated.timestamp(), n.identity)
    )
    offset, more = page_window(
        [
            "my-objects",
            owner,
            q,
            entity,
            str(at),
            [n.model_dump(mode="json") for n in items],
        ],
        len(items),
        LIMIT,
        cursor,
    )
    return p.Directory(
        items=items[offset : offset + LIMIT],
        entities=sorted(entities),
        next_cursor=more,
    )


async def assertions(
    db: AsyncSession,
    owner: str,
    public: bool,
    identity: UUID,
    direction: str,
    predicate: str | None,
    at: datetime | None,
    cursor: str | None,
) -> g.Connections:
    _, entries = await personal_objects.view(
        db, owner, await personal_sources.policies(db, public), None, at=at
    )
    links: list[g.Published] = []
    for row in entries:
        edge = row.connection
        if not edge or not row.target or not row.term or row.state != "linked":
            continue
        if predicate and edge.predicate != predicate:
            continue
        if not (
            direction != "in"
            and edge.origin.identity == identity
            or direction != "out"
            and row.target.identity == identity
        ):
            continue
        links.append(
            g.Published(
                **row.term.model_dump(),
                rule=edge.rule,
                predicate=edge.predicate,
                subject=edge.origin.identity,
                target=row.target.identity,
                subject_name=endpoint(edge.origin),
                target_name=endpoint(row.target),
                caption=edge.label,
                zone=edge.zone,
                updated=row.sheet.updated,
                basis=1,
                assertion=row.candidate,
                revision=row.revision,
            )
        )
    links.sort(key=lambda r: (-r.since.timestamp(), r.assertion))
    offset, more = page_window(
        [
            "my-links",
            owner,
            str(identity),
            direction,
            predicate,
            str(at),
            [(str(r.assertion), r.revision) for r in links],
        ],
        len(links),
        LIMIT,
        cursor,
    )
    return g.Connections(items=links[offset : offset + LIMIT], next_cursor=more)
