"""Choose the exact version, then use the existing public reader."""

from uuid import UUID

from sqlalchemy import ColumnElement, Select, Text, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.governed_editions import Delivery
from app.application.errors.exceptions import NotFoundError
from app.domain import object_assertions as g
from app.domain.chart_of_accounts import CHART, CHART_VERSION, standard_unit
from app.domain.object_rules import Record
from app.domain.security import Principal
from app.domain.user_data import conflict
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.models.user_data import (
    ApprovedReading,
)
from app.infrastructure.models.user_data import UserDataRead as Read
from app.infrastructure.models.user_data import (
    UserDataRendition as Rendition,
)
from app.infrastructure.repositories import object_access
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.repositories.object_evidence import evidence
from app.infrastructure.repositories.object_scans import BATCH
from app.infrastructure.repositories.standard_fields import (
    Raw,
    Standard,
    Version,
    mapped_row,
)
from app.infrastructure.repositories.standard_meanings import traces


async def sources(
    db: AsyncSession, domain: str, q: str, page: int, edition: UUID | None
) -> g.Sources:
    s = evidence(domain).c
    query = select(
        s.arrival, s.edition, s.material, s.version, s.channel, s.disclosed, s.origin
    )
    if edition:
        query = query.where(s.edition == edition)
    if q:
        fields = [cast(s.material, Text), cast(s.edition, Text), s.channel, s.described]
        fields.extend(
            s.origin[k].astext
            for k in ("issuer", "publication", "revision", "evidence")
        )
        query = query.where(or_(*(k.icontains(q, autoescape=True) for k in fields)))
    results = (
        await db.execute(
            query.order_by(s.disclosed.desc().nulls_last(), s.edition, s.arrival)
            .offset((page - 1) * BATCH)
            .limit(BATCH + 1)
        )
    ).all()
    items = []
    pins: dict[UUID, list[g.Reading]] = {}
    if results:
        readings = await db.execute(
            select(
                Rendition.version_id,
                Rendition.kind,
                Rendition.id,
                Rendition.rendition_no,
            )
            .join(ApprovedReading)
            .where(
                ApprovedReading.current,
                Rendition.version_id.in_([r.edition for r in results[:BATCH]]),
                Rendition.status == "ready",
                Rendition.kind.in_(("text", "pages", "table")),
            )
            .order_by(Rendition.kind)
        )
        for row in readings:
            pins.setdefault(row.version_id, []).append(
                g.Reading(field=row.kind, pin=row.id, number=row.rendition_no)
            )
    for r in results[:BATCH]:
        items.append(
            g.Source(
                arrival=r.arrival,
                edition=r.edition,
                material=r.material,
                version=r.version,
                disclosed=r.disclosed,
                channel=r.channel,
                publication=r.origin.get("publication"),
                issuer=r.origin.get("issuer"),
                original=r.origin.get("revision") or str(r.arrival),
                evidence=r.origin["evidence"],
                readings=pins.get(r.edition, []),
            )
        )
    return g.Sources(items=items, more=len(results) > BATCH)


class ReadLocation(Record):
    domain: str
    assignment: UUID
    arrival: UUID
    lines: list[int]
    rows: list[int]
    digest: str


async def read_location(
    db: AsyncSession, user: Principal, domain: str, assignment: UUID, read: UUID
) -> tuple[ReadLocation, Delivery]:
    area = Assigned(db, user, duty="knowbase.knowledge")
    await object_access.assigned(db, user, domain, assignment)
    area.actor_scope()
    row = await db.scalar(
        select(Read.reading).where(
            Read.id == read,
            Read.reader == "staff:" + str(user.actor_id),
            Read.reader_role == "knowledge",
            Read.owner_subject == PUBLIC_OWNER,
        )
    )
    if not row or "citation" not in row:
        raise NotFoundError()
    scope = ReadLocation.model_validate(row["citation"])
    grant = Delivery.model_validate(row["governance"])
    if scope.domain != domain or scope.assignment != assignment:
        raise NotFoundError()
    s = evidence(domain, lock=True).c
    if not await db.scalar(
        select(s.arrival).where(s.arrival == scope.arrival, s.edition == grant.edition)
    ):
        raise NotFoundError()
    if grant.field != "original" and not await db.scalar(
        current_reading(grant.edition, grant.pin, grant.field).with_for_update(
            read=True
        )
    ):
        raise conflict("object_reading_changed", "Review the approved reading")
    return scope, grant


def current_reading(
    edition: UUID | ColumnElement, pin: UUID | ColumnElement, field: str | ColumnElement
) -> Select[tuple[UUID]]:
    return (
        select(Rendition.id)
        .join(ApprovedReading)
        .where(
            ApprovedReading.current,
            Rendition.id == pin,
            Rendition.kind == field,
            Rendition.status == "ready",
            Rendition.version_id == edition,
        )
    )


async def position(
    db: AsyncSession,
    user: Principal,
    domain: str,
    assignment: UUID,
    read: UUID,
    line: int,
) -> g.Position:
    scope, part = await read_location(db, user, domain, assignment, read)
    if line not in scope.lines:
        raise conflict(
            "object_location_changed", "Locate a line inside the selected part"
        )
    return g.Position(
        arrival=scope.arrival,
        edition=part.edition,
        field=part.field,
        pin=part.pin,
        part=part.part,
        line=line,
        digest=scope.digest,
    )


async def facts(
    db: AsyncSession, user: Principal, domain: str, assignment: UUID, read: UUID
) -> list[g.Fact]:
    area, grant = await read_location(db, user, domain, assignment, read)
    if grant.field != "table":
        return []
    return await standard(db, grant.edition, grant.pin, area.rows)


async def standard(
    db: AsyncSession, edition: UUID, pin: UUID, rows: list[int]
) -> list[g.Fact]:
    values = (
        await db.execute(
            select(Raw.ordinal, Standard)
            .select_from(Raw)
            .join(Standard, mapped_row())
            .join(
                Version,
                (Version.id == edition)
                & (Version.item_id == Raw.item_id)
                & (Version.version_no == Raw.version_no),
            )
            .where(Raw.rendition_id == pin, Raw.ordinal.in_(rows))
            .order_by(Raw.ordinal, Standard.code, Standard.id)
        )
    ).all()
    allowed = await traces(db, {v.rule for _, v in values})
    return [
        observation(v, rows.index(n) + 1)
        for n, v in values
        if v.chart_version == CHART_VERSION
        and v.code in CHART
        and (v.rule not in allowed or allowed[v.rule].available)
    ]


def observation(v: Standard, line: int) -> g.Fact:
    return g.Fact(
        fact=v.id,
        line=line,
        rule=v.rule,
        code=v.code,
        period=v.period_end,
        duration=v.duration,
        unit=standard_unit(v.code),
        currency=v.currency,
        amount=format(v.value, "f"),
        consolidation=v.consolidation,
    )
