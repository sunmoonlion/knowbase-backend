"""Pin the exact upstream basis and each approved reading under the edition lock."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, TypeAdapter
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.application.dto import sharing as m
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.library_reader import original_readable
from app.infrastructure.models.auth import AuthUser
from app.infrastructure.models.user_data import UserDataHolding as Holding
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.models.user_data import UserDataVersion as Version
from app.infrastructure.repositories.restrictions import covers, owner_retains, usable

Pins = dict[m.Reading, m.Pin]


class Grant(BaseModel):
    share_id: UUID
    revision: int
    sender: str
    recipient: str
    recipient_binding: UUID
    title: str
    edition: UUID
    holding: UUID | None
    parent: UUID | None
    parent_revision: int | None
    terms: m.Terms
    pins: Pins
    ended: bool
    impact: m.Impact
    notice: m.Notice

    def state(self, at: datetime) -> Literal["active", "ended", "expired"]:
        if self.ended:
            return "ended"
        return "expired" if self.terms.until <= at else "active"


@dataclass(frozen=True)
class Context:
    db: AsyncSession
    actor: str
    now: Callable[[], datetime]


@dataclass(frozen=True)
class Asset:
    item: Item
    version: Version
    grant: Grant | None

    @property
    def title(self) -> str:
        return self.grant.title if self.grant else self.item.name

    @property
    def readable(self) -> bool:
        return original_readable(self.version.media_type)


def stale() -> AppException:
    return AppException("share_changed", 409, "Review the current source and scope.")


async def lock(a: Context, source: tuple[UUID, int] | UUID) -> Asset:
    stmt = select(Item, Version).join(Version, Version.item_id == Item.id)
    if isinstance(source, tuple):
        stmt = stmt.where(
            Item.id == source[0],
            Version.version_no == source[1],
            Item.owner_subject == a.actor,
        )
    else:
        stmt = stmt.where(
            Version.id
            == text("""(SELECT edition FROM knowledge_share
           WHERE share_id=:key AND revision=1 AND :actor IN(sender,recipient))
           """).bindparams(key=source, actor=a.actor)
        )
    row = (await a.db.execute(stmt.with_for_update(of=Item))).one_or_none()
    if not row:
        raise NotFoundError()
    grant = None
    if isinstance(source, UUID):
        g = (
            (
                await a.db.execute(
                    text("""
            SELECT *,terms || jsonb_build_object('until',expires_at) AS scope
            FROM current_share WHERE share_id=:id
        """),
                    dict(id=source),
                )
            )
            .mappings()
            .one()
        )
        grant = Grant.model_validate({**g, "terms": g["scope"]})
    return Asset(row[0], row[1], grant)


async def recipient(a: Context, account: str) -> AuthUser:
    sender = aliased(AuthUser)
    candidates = (
        await a.db.scalars(
            select(AuthUser)
            .join(
                sender,
                (sender.issuer == AuthUser.issuer)
                & (sender.organization == AuthUser.organization),
            )
            .where(
                sender.active,
                sender.surface == "web",
                sender.subject == a.actor,
                AuthUser.active,
                AuthUser.surface == "web",
                AuthUser.username == account,
            )
            .limit(2)
            .with_for_update(read=True)
        )
    ).all()
    if len(candidates) != 1 or candidates[0].subject == a.actor:
        raise ForbiddenError()
    return candidates[0]


async def binding(a: Context, g: Grant) -> str | None:
    return await a.db.scalar(
        select(AuthUser.username)
        .where(
            AuthUser.id == g.recipient_binding,
            AuthUser.active,
            AuthUser.surface == "web",
            AuthUser.subject == g.recipient,
        )
        .with_for_update(read=True)
    )


async def pins(a: Context, asset: Asset) -> Pins:
    """Only new decisions use today's default. Existing grants keep their exact pins."""
    g = asset.grant
    values = await a.db.scalar(
        text("""
        SELECT coalesce(jsonb_object_agg(kind,pin),'{}'::jsonb)
          FROM shareable_reading r
         WHERE r.edition=:edition AND CASE WHEN CAST(:id AS uuid) IS NULL
               THEN r.preferred ELSE EXISTS(SELECT FROM current_share s
                     WHERE s.share_id=:id AND s.pins->r.kind=r.pin) END
    """),
        dict(edition=asset.version.id, id=g.share_id if g else None),
    )
    return TypeAdapter(Pins).validate_python(values)


async def own(
    a: Context, item: UUID, version: int, holding: UUID | None = None
) -> tuple[Asset, m.Own]:
    asset = await lock(a, (item, version))
    i = asset.item
    if i.content_origin != "upload" or i.deleted_at or i.disabled_at or i.purged_at:
        raise NotFoundError()
    stmt = (
        select(Holding.id)
        .join(Version, Version.item_id == Holding.item_id)
        .where(
            Version.id == asset.version.id,
            owner_retains(Version.id),
            usable(Version.id),
            Holding.subject == a.actor,
            Holding.basis == "upload",
            Holding.ended_at.is_(None),
            covers(Holding, Version.version_no),
        )
    )
    if holding:
        stmt = stmt.where(Holding.id == holding)
    basis = (
        await a.db.execute(stmt.with_for_update(read=True, of=Holding))
    ).scalar_one_or_none()
    if not basis:
        raise NotFoundError()
    return asset, m.Own(material=item, version=version, holding=basis)


async def offer(a: Context, item: UUID, version: int) -> m.Offer:
    async with a.db.begin():
        asset, basis = await own(a, item, version)
        available = await pins(a, asset)
        if not available:
            raise ForbiddenError()
        return m.Offer(
            source=basis,
            title=asset.title,
            readings=list(available),
            original_readable=asset.readable,
        )


async def detail(a: Context, authorization: UUID) -> m.Detail:
    async with a.db.begin():
        asset = await lock(a, authorization)
        g = asset.grant
        assert g
        issued = g.sender == a.actor
        account = await binding(a, g)
        if not issued and not account:
            raise NotFoundError()
        state = g.state(a.now())
        available = await pins(a, asset) if state == "active" and account else {}
        status = "unverified" if state == "active" and not available else state
        show = bool(issued and g.holding and not asset.item.purged_at) or bool(
            available
        )
        latest = (
            await a.db.scalar(
                text("""
            SELECT operation FROM knowledge_share WHERE share_id=:id AND sender=:actor
              AND action<>'upstream' ORDER BY revision DESC LIMIT 1
        """),
                dict(id=authorization, actor=a.actor),
            )
            if issued
            else None
        )
        return m.Detail(
            authorization=authorization,
            revision=g.revision,
            direction="issued" if issued else "received",
            state=status,
            title=asset.title if show else None,
            recipient=account if issued else None,
            version=asset.version.version_no,
            material=asset.item.id if show else None,
            original_readable=show and asset.readable,
            terms=g.terms if show else None,
            notice=g.notice if issued else None,
            available=list(available),
            pins=g.pins if show else {},
            latest=latest,
        )


def limit(terms: m.Terms, upper: m.Terms) -> m.Terms | None:
    common: list[m.Reading] = [k for k in terms.readings if k in upper.readings]
    if not common:
        return None
    return m.Terms(
        readings=common,
        until=min(terms.until, upper.until),
        use="download"
        if terms.use == upper.use == "download" and "original" in common
        else "read",
        onward=terms.onward and upper.onward,
    )


async def descendants(a: Context, root: Grant) -> list[Grant]:
    rows = await a.db.execute(
        text("""
        WITH RECURSIVE branches AS (
           SELECT c.*,1 AS depth FROM current_share c WHERE parent=:root
           UNION ALL
           SELECT c.*,b.depth+1 FROM branches b JOIN current_share c
             ON c.parent=b.share_id
        ) SELECT *,terms||jsonb_build_object('until',expires_at) AS scope
          FROM branches WHERE NOT ended AND expires_at>:at ORDER BY depth,share_id
    """),
        dict(root=root.share_id, at=a.now()),
    )
    return [
        Grant.model_validate({**row, "terms": row["scope"]}) for row in rows.mappings()
    ]


async def check_ancestry(a: Context, g: Grant, target: str) -> None:
    if not g.terms.onward or not await binding(a, g):
        raise ForbiddenError()
    loop = await a.db.scalar(
        text("""
        WITH RECURSIVE chain AS (
          SELECT share_id,parent,sender FROM current_share WHERE share_id=:root
          UNION ALL
          SELECT p.share_id,p.parent,p.sender FROM current_share p
           JOIN chain ON chain.parent=p.share_id
        ) SELECT EXISTS(SELECT FROM chain WHERE sender=:subject)
    """),
        dict(root=g.share_id, subject=target),
    )
    if loop:
        raise ForbiddenError()
