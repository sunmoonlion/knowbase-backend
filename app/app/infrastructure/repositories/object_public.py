"""Published knowledge in the library. A location never grants access to its source."""

import json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.governed_editions import Open
from app.application.errors.exceptions import NotFoundError
from app.domain import object_assertions as g
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import conflict
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.models.user_data import UserDataRead as Read
from app.infrastructure.repositories import object_graph as graph
from app.infrastructure.repositories import object_statements, public_read
from app.infrastructure.repositories.evidence_fields import Piece


async def areas(db: AsyncSession) -> list[g.Area]:
    # A draft or an unused source code must not create a suggestion.
    rules = await db.execute(
        text("""
      SELECT DISTINCT ON (p.domain) p.domain,d.definition->'entities' AS labels
        FROM graph_rule_event p JOIN graph_rule_event d ON p.proposal=d.operation
       WHERE p.action='publish' AND EXISTS (
           SELECT FROM graph_last_identity l
            WHERE l.domain=p.domain AND l.action='approve'
       ) ORDER BY p.domain,p.revision DESC
    """)
    )
    result = []
    for row in rules:
        n = graph.names(row.domain)
        codes = list(
            await db.scalars(select(n.c.entity).distinct().order_by(n.c.entity))
        )
        if codes:
            labels = {v["code"]: v["name"] for v in row.labels}
            result.append(
                g.Area(
                    domain=row.domain,
                    entities=[
                        g.Entity(code=code, name=labels.get(code, code))
                        for code in codes
                    ],
                )
            )
    return result


async def explanation(
    db: AsyncSession,
    domain: str,
    assertion: UUID,
    at: datetime | None,
    *,
    lock: bool = False,
) -> g.Explanation:
    n = graph.names(domain, lock=lock)
    published = await graph.summary(db, domain, n, at, lock=lock, public=True)
    row = (
        await db.execute(select(published).where(published.c.assertion == assertion))
    ).one_or_none()
    if not row:
        raise NotFoundError()
    links = graph.supported(domain, lock=lock)
    c = links.c
    sources = await db.execute(
        select(links)
        .where(
            c.assertion == assertion,
            c.stance == "supports",
            c.action == "approve",
            c.revision <= row.adopted,
        )
        .order_by(c.recorded.desc(), c.id)
    )
    evidence = [g.Citation.model_validate(s, from_attributes=True) for s in sources]
    if len(evidence) != row.issued:
        raise conflict("object_sources_changed", "Check current evidence")
    summary = graph.as_summary(row, True)
    fact = await object_statements.observation(db, summary.fact, evidence)
    data = summary.model_dump(mode="json", include=set(g.Published.model_fields))
    return g.Explanation(
        **data,
        evidence=evidence,
        standard=fact,
        digest=fingerprint([data, [x.model_dump(mode="json") for x in evidence]]),
    )


async def locate(
    db: AsyncSession, domain: str, assertion: UUID, cmd: g.Locate
) -> tuple[g.Citation, Open, str]:
    view = await explanation(db, domain, assertion, cmd.at, lock=True)
    if view.digest != cmd.digest:
        raise conflict("object_sources_changed", "Check current evidence")
    proof = next((x for x in view.evidence if x.id == cmd.support), None)
    if not proof:
        raise NotFoundError()
    pin = Open(
        operation=cmd.operation, field=proof.field, pin=proof.pin, part=proof.part
    )
    version = await public_read.authorize_read(db, proof.edition, pin)
    return proof, pin, version.sha256


async def deliver(
    db: AsyncSession,
    user: str,
    domain: str,
    assertion: UUID,
    cmd: g.Locate,
    item: Piece,
) -> g.Excerpt:
    async with db.begin():
        source, pin, sha = await locate(db, domain, assertion, cmd)
        if fingerprint(item.content) != source.digest:
            raise conflict("object_sources_changed", "Read the current part again")
        lines = (
            [json.dumps(row, ensure_ascii=False) for row in json.loads(item.content)]
            if pin.field == "table"
            else item.content.splitlines()
        )
        if len(lines) < source.line:
            raise NotFoundError()
        receipt = g.Excerpt(
            operation=cmd.operation,
            domain=domain,
            assertion=assertion,
            support=cmd.support,
            edition=source.edition,
            version=source.version,
            recorded=datetime.now(UTC),
        )
        db.add(
            Read(
                id=cmd.operation,
                reader=user,
                app="knowbase",
                at=receipt.recorded,
                item_id=source.material,
                version_no=source.version,
                sha256=sha,
                owner_subject=PUBLIC_OWNER,
                operation="content" if pin.field == "original" else "rendition",
                reading={
                    "graph": receipt.model_dump(mode="json", exclude={"content"}),
                    "location": source.model_dump(
                        mode="json", include={"field", "pin", "part", "line", "digest"}
                    ),
                },
            )
        )
        return receipt.model_copy(update={"content": lines[source.line - 1]})


async def receipt(db: AsyncSession, user: str, operation: UUID) -> g.Excerpt:
    record = await db.scalar(
        select(Read.reading).where(
            Read.id == operation,
            Read.reader == user,
            Read.app == "knowbase",
            Read.owner_subject == PUBLIC_OWNER,
            Read.reader_role.is_(None),
        )
    )
    if not record or "graph" not in record:
        raise NotFoundError()
    return g.Excerpt.model_validate(record["graph"])
