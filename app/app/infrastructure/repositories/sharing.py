"""Preview and append a decision and its consequences for descendants."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from pydantic import TypeAdapter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import sharing as m
from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.messaging.durable_tasks import enqueue_task
from app.infrastructure.repositories.share_scope import (
    Asset,
    Context,
    Grant,
    Pins,
    binding,
    check_ancestry,
    descendants,
    limit,
    lock,
    own,
    pins,
    recipient,
    stale,
)

NOTIFY = "knowledge.sharing.v1"


@dataclass(frozen=True)
class Plan:
    preview: m.Preview
    decision: Grant
    children: list[Grant]


async def _impact(
    a: Context,
    asset: Asset,
    subject: str,
    previous: Grant | None,
    children: list[Grant],
) -> m.Impact:
    keys = [str(c.share_id) for c in children]
    if previous:
        keys.append(str(previous.share_id))
    reads, downloads = (
        await a.db.execute(
            text("""
        SELECT count(*),count(*) FILTER(WHERE reading->>'delivery'='download')
        FROM user_data_read WHERE item_id=:item AND version_no=:version
          AND reading->>'share'=ANY(CAST(:ids AS text[]))
    """),
            dict(item=asset.item.id, version=asset.version.version_no, ids=keys),
        )
    ).one()
    independent = await a.db.scalar(
        text("""
        SELECT EXISTS(
          SELECT FROM user_data_holding
           WHERE item_id=:item AND subject=:subject AND ended_at IS NULL
              AND holding_covers(version_no,revoked_versions,:version) AND :owner
          UNION ALL
          SELECT FROM current_share WHERE edition=:edition AND recipient=:subject
           AND sender=:actor AND NOT ended AND expires_at>:at
           AND share_id::text<>ALL(CAST(:ids AS text[])))
    """),
        dict(
            subject=subject,
            owner=asset.item.owner_subject == a.actor,
            actor=a.actor,
            item=asset.item.id,
            edition=asset.version.id,
            version=asset.version.version_no,
            at=a.now(),
            ids=keys,
        ),
    )
    return m.Impact(
        affected=len(children),
        delivered=reads,
        downloads=downloads,
        independent=bool(independent),
    )


def _selected(terms: m.Terms, available: Pins, asset: Asset) -> Pins:
    if any(kind not in available for kind in terms.readings):
        raise ForbiddenError()
    if "original" in terms.readings and terms.use == "read" and not asset.readable:
        raise ForbiddenError()
    return {k: available[k] for k in terms.readings}


async def _plan(a: Context, q: m.Request) -> Plan:
    children: list[Grant] = []
    previous = None
    if isinstance(q, m.Give):
        parent = None
        holding = None
        source = q.source
        if isinstance(source, m.Own):
            asset, _ = await own(a, source.material, source.version, source.holding)
            holding = source.holding
        else:
            asset = await lock(a, source.authorization)
            parent = asset.grant
            if not parent or parent.recipient != a.actor:
                raise NotFoundError()
            if parent.revision != source.revision or parent.state(a.now()) != "active":
                raise stale()
            if limit(q.terms, parent.terms) != q.terms:
                raise ForbiddenError()
        target = await recipient(a, q.recipient)
        if parent:
            await check_ancestry(a, parent, target.subject)
        selected = _selected(q.terms, await pins(a, asset), asset)
        account = q.recipient
        impact = await _impact(a, asset, target.subject, None, children)
        decision = Grant(
            share_id=uuid4(),
            revision=1,
            sender=a.actor,
            recipient=target.subject,
            recipient_binding=target.id,
            title=asset.title,
            edition=asset.version.id,
            holding=holding,
            parent=parent.share_id if parent else None,
            parent_revision=parent.revision if parent else None,
            terms=q.terms,
            pins=selected,
            ended=False,
            impact=impact,
            notice="queued",
        )
    else:
        asset = await lock(a, q.authorization)
        previous = asset.grant
        if not previous or previous.sender != a.actor:
            raise NotFoundError()
        if q.revision != previous.revision or previous.state(a.now()) != "active":
            raise stale()
        account = await binding(a, previous)
        children = await descendants(a, previous)
        impact = await _impact(a, asset, previous.recipient, previous, children)
        decision = previous.model_copy(
            update=dict(revision=q.revision + 1, notice="queued", impact=impact)
        )
        if isinstance(q, m.Narrow):
            if (
                not account
                or limit(q.terms, previous.terms) != q.terms
                or limit(previous.terms, q.terms) == previous.terms
            ):
                raise ForbiddenError()
            decision.pins = _selected(q.terms, await pins(a, asset), asset)
            decision.terms = q.terms
        else:
            decision.ended = True
    if decision.terms.until <= a.now():
        raise stale()
    proof = fingerprint(
        dict(
            command=q.model_dump(mode="json"),
            account=account,
            decision=decision.model_dump(mode="json", exclude={"share_id"}),
            license=asset.item.license if decision.holding else None,
            children=[(str(c.share_id), c.revision) for c in children],
        )
    )
    return Plan(
        m.Preview(
            title=decision.title,
            recipient=account,
            version=asset.version.version_no,
            terms=None if decision.ended else decision.terms,
            previous=previous.terms if previous else None,
            pins=decision.pins,
            impact=impact,
            preview=proof,
        ),
        decision,
        children,
    )


async def preview(a: Context, q: m.Request) -> m.Preview:
    async with a.db.begin():
        return (await _plan(a, q)).preview


async def _append(
    db: AsyncSession, g: Grant, op: UUID, action: str, digest: str, at: datetime
) -> None:
    await db.execute(
        text("""
        INSERT INTO knowledge_share(share_id,revision,operation,command_digest,
            action,decided_at,
            sender,recipient,recipient_binding,edition,title,holding,
            parent,parent_revision,
            pins,terms,expires_at,ended,impact)
        VALUES(:share_id,:revision,:op,:digest,:action,:at,
            :sender,:recipient,:recipient_binding,
            :edition,:title,:holding,:parent,:parent_revision,CAST(:pins AS jsonb),
            CAST(:terms AS jsonb),:until,:ended,CAST(:impact AS jsonb))
    """),
        dict(
            share_id=g.share_id,
            revision=g.revision,
            op=op,
            digest=digest,
            action=action,
            at=at,
            sender=g.sender,
            recipient=g.recipient,
            recipient_binding=g.recipient_binding,
            edition=g.edition,
            title=g.title,
            holding=g.holding,
            parent=g.parent,
            parent_revision=g.parent_revision,
            pins=TypeAdapter(Pins).dump_json(g.pins).decode(),
            terms=g.terms.model_dump_json(exclude={"until"}),
            until=g.terms.until,
            ended=g.ended,
            impact=g.impact.model_dump_json(),
        ),
    )
    await enqueue_task(
        db,
        topic=NOTIFY,
        key=str(g.share_id),
        payload={"event": str(op)},
        deduplication_key=f"{NOTIFY}:{op}",
    )


async def _lookup(a: Context, op: UUID, digest: str | None = None) -> m.Receipt | None:
    found = (
        (
            await a.db.execute(
                text("""
       SELECT share_id AS authorization,revision,operation,action,decided_at AS at,
              impact,command_digest,sender,CASE WHEN NOT ended THEN
              terms||jsonb_build_object('until',expires_at) END AS terms
         FROM knowledge_share WHERE operation=:op
    """),
                dict(op=op),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not found:
        return None
    if found["sender"] != a.actor or found["action"] == "upstream":
        raise NotFoundError()
    if digest and found["command_digest"] != digest:
        raise stale()
    return m.Receipt.model_validate({key: found[key] for key in m.Receipt.model_fields})


async def receipt(a: Context, op: UUID) -> m.Receipt:
    result = await _lookup(a, op)
    if not result:
        raise NotFoundError()
    return result


def _propagate(plan: Plan) -> list[Grant]:
    changed = {plan.decision.share_id: plan.decision}
    for g in plan.children:
        assert g.parent
        upper = changed[g.parent]
        restricted = (
            limit(g.terms, upper.terms)
            if upper.terms.onward and not upper.ended
            else None
        )
        g.parent_revision = upper.revision
        g.revision += 1
        g.notice = "queued"
        g.impact = m.Impact(affected=0, delivered=0, downloads=0, independent=False)
        if restricted:
            g.terms = restricted
            g.pins = {k: g.pins[k] for k in restricted.readings}
        else:
            g.ended = True
        changed[g.share_id] = g
    return plan.children


async def decide(a: Context, cmd: m.Command) -> m.Receipt:
    digest = fingerprint(cmd.model_dump(mode="json"))
    async with a.db.begin():
        await a.db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            dict(key=f"share:{cmd.operation}"),
        )
        prior = await _lookup(a, cmd.operation, digest)
        if prior:
            return prior
        plan = await _plan(a, cmd.request)
        at = a.now()
        if cmd.preview != plan.preview.preview or plan.decision.terms.until <= at:
            raise stale()
        await _append(
            a.db, plan.decision, cmd.operation, cmd.request.action, digest, at
        )
        for child in _propagate(plan):
            await _append(a.db, child, uuid4(), "upstream", digest, at)
        return await receipt(a, cmd.operation)
