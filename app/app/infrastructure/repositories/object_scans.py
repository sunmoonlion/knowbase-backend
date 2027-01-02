"""Register one durable check per authorized arrival and published rule."""

from uuid import UUID, uuid4

from sqlalchemy import exists, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain import object_identities as i
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.messaging.durable_tasks import enqueue_task
from app.infrastructure.models.knowledge_arrival import KnowledgeArrival as Arrival
from app.infrastructure.models.user_data import UserDataVersion as Version
from app.infrastructure.repositories import object_evidence as e
from app.infrastructure.repositories.object_sources import Edition, public_editions

EXAMINE = "identity.examine.v1"
RECONCILE = "identity.reconcile.v1"
BATCH = 16


async def active(db: AsyncSession, domain: str) -> tuple[UUID, int] | None:
    row = (
        await db.execute(
            text("""
      SELECT operation,revision,action FROM graph_rule_event
      WHERE domain=:d AND action!='save' ORDER BY revision DESC LIMIT 1
    """),
            dict(d=domain),
        )
    ).one_or_none()
    if not row or row.action != "publish":
        return None
    return row.operation, row.revision


async def _queue(
    db: AsyncSession, rule: UUID, arrival: UUID, edition: UUID, batch: UUID | None
) -> None:
    key = uuid4()
    message = await enqueue_task(
        db,
        topic=EXAMINE,
        key=str(edition),
        payload={"rule": str(rule), "arrival": str(arrival)},
        deduplication_key=f"{EXAMINE}:{rule}:{arrival}:{batch}",
    )
    await db.execute(
        text("""
      INSERT INTO graph_scan(id,batch,rule,arrival,edition,message)
      VALUES(:id,:batch,:rule,:arrival,:edition,:message)
      ON CONFLICT(message) DO NOTHING
    """),
        dict(
            id=key,
            batch=batch,
            rule=rule,
            arrival=arrival,
            edition=edition,
            message=message,
        ),
    )


async def delivered(db: AsyncSession, arrival: UUID, edition: UUID) -> None:
    # Bind at delivery. A later publication needs a separate confirmed survey.
    rules = await db.scalars(
        text("""
        SELECT r.operation FROM knowledge_arrival a
        JOIN graph_source s ON s.channel=a.evidence->'provenance'->>'channel'
             AND s.kind=a.evidence->'origin'->>'kind'
        JOIN LATERAL (
          SELECT operation,action FROM graph_rule_event
          WHERE domain=s.domain AND action!='save' ORDER BY revision DESC LIMIT 1
        ) r ON r.action='publish'
        WHERE a.id=:a AND a.version_id=:v AND a.realm='disclosure'
          AND a.evidence->'origin'->>'evidence' IS NOT NULL ORDER BY s.domain
    """),
        dict(a=arrival, v=edition),
    )
    for rule in rules:
        await _queue(db, rule, arrival, edition, None)


async def preview(
    db: AsyncSession, domain: str, rule: UUID, *, lock: bool = False
) -> tuple[i.Preview, list[Edition]]:
    query = (
        public_editions(domain, lock=lock)
        .add_columns(Version.item_id, Version.version_no)
        .where(
            ~exists().where(
                e.scan.c.rule == rule,
                e.scan.c.arrival == Arrival.id,
                e.scan.c.state != "unavailable",
            )
        )
        .order_by(Version.id, Arrival.id)
        .limit(BATCH + 1)
    )
    rows = await db.execute(query.with_for_update(read=True) if lock else query)
    data = rows.all()
    editions = [Edition.model_validate(row, from_attributes=True) for row in data]
    page = editions[:BATCH]
    digest = fingerprint([domain, str(rule), [v.model_dump(mode="json") for v in page]])
    return i.Preview(
        editions=[
            i.Sample(
                edition=v.edition,
                channel=v.channel,
                publication=v.origin.publication,
                disclosed=v.disclosed,
                material=row.item_id,
                version=row.version_no,
            )
            for v, row in zip(page, data[:BATCH], strict=True)
        ],
        digest=digest,
        more=len(editions) > BATCH,
    ), page


async def register(db: AsyncSession, command: i.Scan, page: list[Edition]) -> None:
    for item in page:
        await _queue(db, command.rule, item.arrival, item.edition, command.operation)


async def coverage(
    db: AsyncSession, domain: str, rule: UUID, batch: UUID | None = None
) -> i.Coverage:
    source = e.evidence(domain)
    job = e.scan.c
    query = (
        select(job.state)
        .select_from(
            e.scan.join(
                source,
                (job.arrival == source.c.arrival) & (job.edition == source.c.edition),
            )
        )
        .where(job.rule == rule)
    )
    if batch:
        query = query.where(job.batch == batch)
    # A completed stop can be followed by a separately confirmed survey.
    current = (
        query.distinct(job.edition)
        .order_by(job.edition, job.finished.desc().nulls_first(), job.id)
        .subquery()
    )
    state = current.c.state
    row = (
        await db.execute(
            select(
                func.count().label("registered"),
                func.count().filter(state == "examined").label("examined"),
                func.count().filter(state == "queued").label("queued"),
                func.count()
                .filter(state.in_(["unavailable", "superseded"]))
                .label("stopped"),
            ).select_from(current)
        )
    ).one()
    return i.Coverage.model_validate(row, from_attributes=True)


async def board(
    db: AsyncSession, domain: str, search: str, page: int, status: i.Status | None
) -> i.Board:
    current = await active(db, domain)
    query, _ = e.candidates(domain)
    records = query.subquery()
    listing = select(records)
    if status:
        listing = listing.where(records.c.status == status)
    if search:
        listing = listing.where(records.c.identifier.icontains(search, autoescape=True))
    rows = (
        await db.execute(
            listing.order_by(records.c.identifier, records.c.candidate)
            .limit(BATCH + 1)
            .offset(BATCH * (page - 1))
        )
    ).all()
    return i.Board(
        rule=current[0] if current else None,
        revision=current[1] if current else None,
        preview=(await preview(db, domain, current[0]))[0] if current else None,
        coverage=await coverage(db, domain, current[0]) if current else i.Coverage(),
        items=[
            i.Candidate.model_validate(row, from_attributes=True)
            for row in rows[:BATCH]
        ],
        more=len(rows) > BATCH,
    )
