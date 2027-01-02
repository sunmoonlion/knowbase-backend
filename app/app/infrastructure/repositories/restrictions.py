"""Serialize source restrictions with grant issue and final delivery."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    ColumnElement,
    Select,
    SQLColumnExpression,
    Uuid,
    and_,
    any_,
    column,
    exists,
    func,
    literal,
    select,
    table,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.user_data import not_found
from app.domain.user_library import PUBLIC_OWNER
from app.domain.user_runs import InputSet, denied
from app.infrastructure.models.user_data import ApprovedReading, UserDataRendition
from app.infrastructure.models.user_data import (
    UserDataHolding as Holding,
)
from app.infrastructure.models.user_data import (
    UserDataItem as Item,
)
from app.infrastructure.models.user_data import (
    UserDataVersion as Version,
)

_active = table("edition_limit", column("edition"), column("facet"), column("value"))


_retiring = table("retiring_edition", column("edition"), column("state"))


_released = table("released_owner_edition", column("edition"))


def owner_retains(edition: SQLColumnExpression[UUID]) -> ColumnElement[bool]:
    return ~exists().where(_released.c.edition == edition)


def covers(holding, number) -> ColumnElement[bool]:
    return func.holding_covers(holding.version_no, holding.revoked_versions, number)


def usable(edition) -> ColumnElement[bool]:
    return ~exists().where(_retiring.c.edition == edition)


def enabled(edition: SQLColumnExpression[UUID]) -> ColumnElement[bool]:
    return ~exists().where(_active.c.edition == edition, _active.c.facet == "disable")


def public_original(*, lock: bool = False) -> ColumnElement[bool]:
    """One eligible edition even if several independent holdings cover it."""
    claims = (
        select(Holding.id)
        .where(
            Holding.item_id == Item.id,
            Holding.subject == PUBLIC_OWNER,
            Holding.basis == "collect",
            Holding.ended_at.is_(None),
            covers(Holding, Version.version_no),
        )
        .correlate(Item, Version)
    )
    if lock:
        claims = claims.with_for_update(read=True)
    return and_(
        Item.owner_subject == PUBLIC_OWNER,
        Item.content_origin == "disclosure",
        Item.deleted_at.is_(None),
        Item.disabled_at.is_(None),
        Item.purged_at.is_(None),
        Item.provenance["channel"].astext != "",
        Item.provenance["channel_doc_id"].astext != "",
        usable(Version.id),
        enabled(Version.id),
        claims.exists(),
    )


def permitted_reading() -> ColumnElement[bool]:
    return usable(ApprovedReading.version_id) & ~exists().where(
        _active.c.edition == ApprovedReading.version_id,
        _active.c.facet == "reading",
        _active.c.value == ApprovedReading.kind,
    )


def current_readings(
    versions: list[UUID], kind: str
) -> Select[tuple[UserDataRendition]]:
    return (
        select(UserDataRendition)
        .join(ApprovedReading)
        .where(
            permitted_reading(),
            ApprovedReading.version_id == any_(literal(versions, type_=ARRAY(Uuid))),
            ApprovedReading.kind == kind,
            ApprovedReading.current,
            UserDataRendition.status == "ready",
        )
        .with_for_update(read=True)
    )


async def require_allowed(
    db: AsyncSession,
    version: UUID,
    *,
    kind: str | None = None,
    purpose: str | None = None,
) -> list[str]:
    exclusions: list[str] = []
    for facet, value in await db.execute(
        text("SELECT facet,value FROM edition_limit WHERE edition=:version ORDER BY 2"),
        dict(version=version),
    ):
        if (
            facet == "disable"
            or (facet == "reading" and value == kind)
            or (facet == "purpose" and value == purpose)
        ):
            raise denied("use_restricted", "This use is restricted")
        if facet == "reading":
            exclusions.append(value)
    return exclusions


async def lock_inputs(
    db: AsyncSession, inputs: InputSet, purpose: str, processing: str | None
) -> dict[tuple[str, int], list[str]]:
    """A grant can never acquire a reading excluded when it was issued."""
    exclusions = {}
    for pin in sorted(inputs.pins, key=lambda p: (p.material_id, p.version_no)):
        version = await db.scalar(
            text("""
           SELECT v.id FROM user_data_version v JOIN user_data_item i ON i.id=v.item_id
            WHERE v.item_id=:item AND v.version_no=:number AND v.sha256=:digest
             AND i.disabled_at IS NULL AND i.purged_at IS NULL
             AND NOT EXISTS(SELECT FROM retiring_edition e WHERE e.edition=v.id)
            FOR UPDATE OF i
        """),
            dict(item=UUID(pin.material_id), number=pin.version_no, digest=pin.sha256),
        )
        if not version:
            raise not_found("version")
        exclusions[pin.material_id, pin.version_no] = await require_allowed(
            db, version, kind=processing or pin.rendition_kind, purpose=purpose
        )
    return exclusions


async def require_branch(
    db: AsyncSession, grant: UUID, item: UUID, version: int, kind: str | None
) -> None:
    """Called with the grant locked, after any slow storage operation."""
    ok = await db.scalar(
        text("""
      SELECT 1 FROM user_data_run_grant_item i
       WHERE i.grant_id=:grant AND i.item_id=:item AND i.version_no=:version
        AND i.revoked_at IS NULL AND NOT (coalesce(:kind,'')=ANY(i.revoked_readings))
        AND NOT EXISTS (
           SELECT FROM edition_limit l JOIN user_data_version v ON v.id=l.edition
           WHERE v.item_id=i.item_id AND v.version_no=i.version_no
             AND l.facet='reading' AND l.value=:kind)
    """),
        dict(grant=grant, item=item, version=version, kind=kind),
    )
    if not ok:
        raise denied(
            "grant_inactive", "This grant no longer covers the requested reading"
        )


async def withdraw_branches(
    db: AsyncSession,
    record: UUID,
    at: datetime,
    *,
    owner: str | None = None,
    purpose: str | None = None,
    kind: str | None = None,
) -> None:
    """Keep prior reads and any independent branches of a multi-material grant."""
    values = dict(record=record, at=at, owner=owner, purpose=purpose, kind=kind)
    ids = list(
        await db.scalars(
            text("""
      SELECT g.id FROM user_data_run_grant g
        JOIN user_data_run_grant_item i ON g.id=i.grant_id
        JOIN user_data_version v ON v.item_id=i.item_id AND v.version_no=i.version_no
        JOIN disposal_target t ON t.edition=v.id AND t.record=:record
       WHERE g.revoked_at IS NULL AND i.revoked_at IS NULL AND g.expires_at>:at
        AND (CAST(:purpose AS text) IS NULL OR g.process=:purpose)
        AND (CAST(:owner AS text) IS NULL OR
             (g.beneficiary=:owner AND i.basis IN ('display','processing','platform')))
       ORDER BY g.id FOR UPDATE OF g
    """),
            values,
        )
    )
    if not ids:
        return
    params = {**values, "ids": ids}
    if kind:
        change = "revoked_readings=array_append(i.revoked_readings,CAST(:kind AS text))"
    else:
        change = "revoked_at=:at,revoke_record=:record"
    await db.execute(
        text(f"""
       UPDATE user_data_run_grant_item i SET {change}
       FROM disposal_target t JOIN user_data_version v ON v.id=t.edition
       WHERE t.record=:record AND i.item_id=v.item_id AND i.version_no=v.version_no
        AND i.grant_id=ANY(:ids) AND i.revoked_at IS NULL
        AND NOT (coalesce(:kind,'')=ANY(i.revoked_readings))
        AND (CAST(:owner AS text) IS NULL
             OR i.basis IN ('display','processing','platform'))
    """),
        params,
    )
    if not kind:
        await db.execute(
            text("""
           UPDATE user_data_run_grant g
              SET revoked_at=:at,revoke_reason='material_unavailable'
           WHERE g.id=ANY(:ids) AND g.revoked_at IS NULL AND NOT EXISTS (
             SELECT FROM user_data_run_grant_item i
              WHERE i.grant_id=g.id AND i.revoked_at IS NULL)
        """),
            params,
        )
