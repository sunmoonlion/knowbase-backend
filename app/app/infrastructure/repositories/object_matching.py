"""The worker can attach a proven identity. It cannot establish one by inference."""

from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.messaging.durable_tasks import enqueue_task
from app.infrastructure.models.knowledge_arrival import KnowledgeArrival as Arrival
from app.infrastructure.models.user_data import UserDataVersion as Version
from app.infrastructure.repositories import object_access as access
from app.infrastructure.repositories import object_evidence as evidence
from app.infrastructure.repositories import object_scans as scans
from app.infrastructure.repositories.object_sources import (
    Edition,
    match,
    public_editions,
)


async def examine(db: AsyncSession, payload: dict[str, str]) -> None:
    lease = db.info["delivery_lease"]
    rule = UUID(payload["rule"])
    start = (
        await db.execute(
            text("""
        SELECT s.id,s.arrival,s.edition,s.batch,r.domain
          FROM graph_scan s JOIN graph_rule_event r ON r.operation=s.rule
          WHERE s.rule=:rule AND s.arrival=:arrival AND s.message=:message
            AND s.state='queued' FOR UPDATE OF s
    """),
            dict(rule=rule, arrival=UUID(payload["arrival"]), message=lease.message_id),
        )
    ).one_or_none()
    if start is None:
        return
    await access.lock(db, start.domain, start.id)
    config, active = await evidence.definition(db, start.domain, rule)
    state = "superseded"
    if active:
        state = "unavailable"
    if active and (
        not start.batch
        or await db.scalar(
            text("""
        SELECT true FROM graph_mandate m JOIN graph_operation o
            ON m.subject=o.actor AND m.assignment=o.assignment AND o.domain=m.domain
        WHERE o.operation=:batch AND m.can_edit FOR SHARE OF m
    """),
            dict(batch=start.batch),
        )
    ):
        source = (
            await db.execute(
                public_editions(start.domain)
                .where(Arrival.id == start.arrival, Version.id == start.edition)
                .with_for_update(read=True)
            )
        ).one_or_none()
        if source:
            item = Edition.model_validate(source, from_attributes=True)
            for field, value in match(config, item):
                candidate = uuid4()
                await db.execute(
                    text("""
                    INSERT INTO graph_candidate
                        (id,scan,field,entity,namespace,identifier,reliable)
                    VALUES (:id,:scan,:field,:entity,:ns,:value,:reliable)
                """),
                    dict(
                        id=candidate,
                        scan=start.id,
                        field=field.field,
                        entity=field.entity,
                        ns=field.namespace,
                        value=value,
                        reliable=field.reliable,
                    ),
                )
                if field.reliable:
                    await attach(db, start.domain, candidate)
            state = "examined"
    await db.execute(
        text("""
        UPDATE graph_scan SET state=:state,finished=clock_timestamp()
        WHERE id=:id
    """),
        dict(id=start.id, state=state),
    )


async def attach(db: AsyncSession, domain: str, candidate: UUID) -> None:
    # A link depends on a prior human claim. It is never a new authority itself.
    visible = await evidence.comparison(db, domain, candidate, "", lock=True)
    if not visible.active or visible.status != "pending" or not visible.matched:
        return
    source = visible.source
    if not source.start or not source.end:
        return
    if await db.scalar(
        text("""
        SELECT true FROM graph_candidate c
        JOIN graph_scan s ON s.id=c.scan
        JOIN graph_last_identity l ON l.candidate=c.id
        WHERE s.edition=:edition AND l.domain=:domain AND c.namespace=:ns
          AND c.field=:field AND l.action IN ('withdraw','reject','return')
    """),
        dict(
            edition=source.edition,
            domain=domain,
            ns=visible.namespace,
            field=source.field,
        ),
    ):
        return
    basis = next(
        a
        for a in visible.references
        if a.identity == visible.matched
        and a.reliable
        and a.covers((source.start, source.end))
    )
    operation = uuid4()
    await db.execute(
        text("""
        INSERT INTO graph_operation(operation,domain,rule,action,reason,request)
        VALUES(:op,:domain,:rule,'link','unique_identifier',:digest)
    """),
        dict(op=operation, domain=domain, rule=visible.rule, digest=visible.digest),
    )
    await db.execute(
        text("""
        INSERT INTO graph_identity_event
             (operation,candidate,revision,identity,authority)
        VALUES(:op,:c,:rev,:entity,:basis)
    """),
        dict(
            op=operation,
            c=candidate,
            rev=visible.revision + 1,
            entity=basis.identity,
            basis=basis.operation,
        ),
    )


async def changed(db: AsyncSession, operation: UUID, after: UUID | None = None) -> None:
    await enqueue_task(
        db,
        topic=scans.RECONCILE,
        key=str(operation),
        payload={"operation": str(operation), "after": str(after or UUID(int=0))},
        deduplication_key=f"{scans.RECONCILE}:{operation}:{after}",
    )


async def reconcile(db: AsyncSession, payload: dict[str, str]) -> None:
    operation = UUID(payload["operation"])
    record = (
        await db.execute(
            text("""
        SELECT a.domain,c.entity,c.namespace,c.identifier
          FROM graph_operation a JOIN graph_identity_event e USING(operation)
          JOIN graph_candidate c ON e.candidate=c.id
          WHERE a.operation=:op AND a.action IN ('approve','withdraw')
    """),
            dict(op=operation),
        )
    ).one_or_none()
    if not record:
        return
    await access.lock(db, record.domain, operation)
    query, _ = evidence.candidates(record.domain, lock=True)
    choices = query.subquery()
    page = (
        await db.scalars(
            select(choices.c.candidate)
            .where(
                choices.c.status == "pending",
                choices.c.candidate > UUID(payload["after"]),
                choices.c.reliable,
                choices.c.namespace == record.namespace,
                choices.c.entity == record.entity,
                choices.c.identifier == record.identifier,
            )
            .order_by(choices.c.candidate)
            .limit(scans.BATCH + 1)
        )
    ).all()
    for candidate in page[: scans.BATCH]:
        await attach(db, record.domain, candidate)
    if len(page) > scans.BATCH:
        await changed(db, operation, page[scans.BATCH - 1])
