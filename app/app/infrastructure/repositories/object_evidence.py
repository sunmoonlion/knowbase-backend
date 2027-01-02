"""Visibility starts with an approved source and the exact live public edition."""

from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import (
    ColumnElement,
    Integer,
    String,
    case,
    column,
    exists,
    func,
    select,
    table,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import NotFoundError
from app.domain import object_identities as i
from app.domain import object_rules as g
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import conflict
from app.infrastructure.models.user_data import UserDataVersion as Version
from app.infrastructure.repositories.object_sources import (
    Edition,
    match,
    public_editions,
)

published = table(
    "graph_rule_event",
    column("operation"),
    column("domain"),
    column("action"),
    column("proposal"),
    column("definition", JSONB),
)
scan = table(
    "graph_scan",
    *[
        column(field)
        for field in ("id", "batch", "arrival", "rule", "edition", "state", "finished")
    ],
)
claim = table(
    "graph_candidate",
    *[
        column(field)
        for field in ("id", "scan", "field", "entity", "namespace", "reliable")
    ],
    column("identifier", String),
)
last = table(
    "graph_last_identity",
    column("candidate"),
    column("authority"),
    column("revision", Integer),
    column("action", String),
)
issued = table(
    "graph_current_name",
    *[
        column(k)
        for k in (
            "operation",
            "candidate",
            "identity",
            "label",
            "since",
            "until",
            "ending",
            "precision",
            "domain",
            "recorded",
        )
    ],
)


def evidence(domain: str, *, lock: bool = False):
    query = public_editions(domain, lock=lock).add_columns(
        Version.item_id.label("material"), Version.version_no.label("version")
    )
    return (query.with_for_update(read=True) if lock else query).subquery()


def visible(domain: str, *, lock: bool = False):
    source = evidence(domain, lock=lock)
    joined = (
        source.join(
            scan,
            (scan.c.arrival == source.c.arrival) & (scan.c.edition == source.c.edition),
        )
        .join(
            published,
            (published.c.operation == scan.c.rule)
            & (published.c.domain == domain)
            & (published.c.action == "publish"),
        )
        .join(claim, claim.c.scan == scan.c.id)
    )
    return source, joined


def zone(rule: ColumnElement) -> ColumnElement[str]:
    pub, draft = published.alias(), published.alias()
    return (
        select(draft.c.definition["zone"].astext)
        .select_from(pub.join(draft, pub.c.proposal == draft.c.operation))
        .where(pub.c.operation == rule)
        .scalar_subquery()
    )


def approvals(domain: str, *, lock: bool = False):
    source, joined = visible(domain, lock=lock)
    return (
        select(
            issued.c.operation,
            issued.c.identity,
            issued.c.label,
            zone(scan.c.rule).label("zone"),
            issued.c.since,
            issued.c.until,
            issued.c.ending,
            issued.c.precision,
            claim.c.namespace,
            claim.c.identifier,
            claim.c.entity,
            claim.c.reliable,
            source.c.edition,
            issued.c.recorded,
            claim.c.field,
            source.c.material,
            source.c.version,
            source.c.arrival,
        )
        .select_from(joined.join(issued, issued.c.candidate == claim.c.id))
        .where(issued.c.domain == domain)
    )


def candidates(domain: str, *, lock: bool = False):
    source, joined = visible(domain, lock=lock)
    live = approvals(domain).subquery()
    status = case(
        (last.c.action == "submit", "submitted"),
        (last.c.action == "approve", "approved"),
        (last.c.action == "return", "returned"),
        (last.c.action == "reject", "rejected"),
        (last.c.action == "withdraw", "withdrawn"),
        (
            (last.c.action == "link")
            & exists().where(live.c.operation == last.c.authority),
            "linked",
        ),
        else_="pending",
    )
    return select(
        claim.c.id.label("candidate"),
        func.coalesce(last.c.revision, 0).label("revision"),
        status.label("status"),
        claim.c.entity,
        claim.c.namespace,
        claim.c.reliable,
        claim.c.identifier,
        source.c.edition,
        source.c.version,
    ).select_from(joined.outerjoin(last, last.c.candidate == claim.c.id)), source


async def history(
    db: AsyncSession, candidate: UUID
) -> tuple[list[i.Event], str | None]:
    rows = await db.execute(
        text("""
        SELECT operation,a.actor,a.action,e.revision,a.recorded,a.reason,e.proposal,
          e.label,e.since,e.until,e.ending,e.precision,e.authority,e.identity,e.impact
        FROM graph_identity_event e JOIN graph_operation a USING(operation)
        WHERE e.candidate=:c ORDER BY revision DESC
    """),
        dict(c=candidate),
    )
    result = []
    actor = None
    for row in rows:
        if not result:
            actor = row.actor
        result.append(
            i.Event(
                impact=row.impact,
                operation=row.operation,
                revision=row.revision,
                action=row.action,
                recorded=row.recorded,
                reason=row.reason,
                proposal=row.proposal,
                identity=row.identity,
                claim=i.Proposal(
                    label=row.label,
                    since=row.since,
                    until=row.until,
                    ending=row.ending,
                    precision=row.precision,
                    basis=row.authority,
                )
                if row.label
                else None,
            )
        )
    return result, actor


async def references(
    db: AsyncSession,
    domain: str,
    entity: str,
    namespace: str,
    identifier: str,
    *,
    lock: bool = False,
) -> list[i.Authority]:
    query = (
        approvals(domain, lock=lock)
        .where(
            claim.c.entity == entity,
            claim.c.namespace == namespace,
            claim.c.identifier == identifier,
        )
        .order_by(issued.c.operation)
    )
    result = await db.execute(query)
    return [i.Authority.model_validate(row, from_attributes=True) for row in result]


def identify(
    candidates: list[i.Authority], window: tuple[datetime, datetime] | None
) -> tuple[UUID | None, bool]:
    if not window:
        return None, False
    hits = {a.identity for a in candidates if a.reliable and a.covers(window)}
    overlaps = {
        a.identity
        for a in candidates
        if a.reliable and (not a.until or a.until > window[0]) and a.since < window[1]
    }
    if len(hits) == 1 and overlaps == hits:
        return next(iter(hits)), False
    return None, bool(overlaps)


async def definition(db: AsyncSession, domain: str, rule: UUID) -> tuple[g.Rule, bool]:
    row = (
        await db.execute(
            text("""
       SELECT draft.definition, p.operation=(
          SELECT operation FROM graph_rule_event
          WHERE domain=:domain AND action!='save' ORDER BY revision DESC LIMIT 1
       ) AS active
       FROM graph_rule_event p JOIN graph_rule_event draft ON draft.operation=p.proposal
       WHERE p.domain=:domain AND p.operation=:rule AND p.action='publish'
    """),
            dict(domain=domain, rule=rule),
        )
    ).one_or_none()
    if not row:
        raise NotFoundError()
    return g.Rule.model_validate(row.definition), row.active


async def comparison(
    db: AsyncSession, domain: str, candidate: UUID, subject: str, *, lock: bool = False
) -> i.Comparison:
    query, source = candidates(domain, lock=lock)
    row = (
        await db.execute(
            query.add_columns(
                scan.c.rule,
                claim.c.field,
                source.c.arrival,
                source.c.channel,
                source.c.origin,
                source.c.disclosed,
                source.c.described,
                source.c.subject,
                source.c.sha256,
                source.c.material,
            ).where(claim.c.id == candidate)
        )
    ).one_or_none()
    if not row:
        raise NotFoundError()
    pin = Edition.model_validate(row, from_attributes=True)
    rule, active = await definition(db, domain, row.rule)
    if not pin.origin.evidence or pin.value(row.field) != row.identifier:
        raise conflict("object_evidence_changed", "Check the current edition")
    window = pin.window(ZoneInfo(rule.zone))
    loc = i.Evidence(
        arrival=pin.arrival,
        edition=pin.edition,
        material=row.material,
        version=row.version,
        channel=pin.channel,
        kind=pin.origin.kind,
        evidence=pin.origin.evidence,
        field=row.field,
        start=window[0] if window else None,
        end=window[1] if window else None,
        original=pin.origin.revision or str(pin.arrival),
        publication=pin.origin.publication,
    )
    refs = await references(
        db, domain, row.entity, row.namespace, row.identifier, lock=lock
    )
    events, actor = await history(db, candidate)
    if len(events) != row.revision:
        raise conflict("object_identity_changed", "Check the current revision")
    applicable = (
        window
        and window[0] >= rule.since
        and (not rule.until or window[1] <= rule.until)
    )
    target, conflict_found = (
        identify(refs, window) if row.reliable and applicable else (None, False)
    )
    values = {
        value
        for field, value in match(rule, pin)
        if field.reliable and field.namespace == row.namespace
    }
    if len(values) > 1:
        target, conflict_found = None, True
    digest = fingerprint(
        [
            str(candidate),
            row.revision,
            str(row.rule),
            pin.model_dump(mode="json"),
            [a.model_dump(mode="json") for a in refs],
        ]
    )
    return i.Comparison(
        **i.Candidate.model_validate(row, from_attributes=True).model_dump(),
        rule=row.rule,
        active=active,
        zone=rule.zone,
        source=loc,
        references=refs,
        history=events,
        digest=digest,
        own=actor == subject,
        conflict=conflict_found,
        matched=target,
    )
