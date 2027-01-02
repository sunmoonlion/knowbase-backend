"""Only a current personal item can be selected on returning to the library."""

import re
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import Select, text

from app.application.dto.center_followup import Followup
from app.application.dto.topic_contract import Item as TopicItem
from app.application.dto.topic_contract import Kind
from app.application.dto.visit_snapshot import Snapshot, Visitor, selected
from app.application.errors.exceptions import NotFoundError
from app.domain.authorizations import AuthorizationQuery
from app.domain.security import Principal
from app.infrastructure.models.user_data import UserDataHolding as Holding
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.models.user_data import UserDataVersion as Version
from app.infrastructure.repositories import contribution_record, contributions
from app.infrastructure.repositories.authorizations import list_authorizations
from app.infrastructure.repositories.library_search import (
    held_editions,
    held_versions,
    preferred,
)
from app.infrastructure.repositories.share_scope import Context
from app.infrastructure.storage.postgres import get_postgres

PAGES = (
    r"(?:library|contributions|upload|settings|consents|subscriptions|"
    r"supply/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})"
)
SELECTORS = {
    "subscription",
    "revision",
    "category",
    "material",
    "holding_id",
    "application",
    "line",
    "after",
    "version",
    "operation",
    "view",
    "kind",
    "state",
    "days",
    "withdrawal",
    "shareOperation",
    "material_id",
    "version_no",
    "authorization_id",
}


async def inspect_position(
    p: Principal | Visitor, page: str, selectors: dict[str, str]
) -> Snapshot:
    if page == "contributions":
        return await _contribution(p.subject, selectors)
    if page.startswith("supply/"):
        if not selectors.keys() <= {"line"}:
            raise NotFoundError()
        event = _id(page.removeprefix("supply/"))
        line = _id(selectors["line"]) if selectors else event
        if selectors and line == event:
            raise NotFoundError()
        return selected(event, "delivery", line, None)
    if page == "subscriptions":
        if not selectors:
            return Snapshot("subscriptions")
        if selectors.keys() != {"subscription", "revision"}:
            raise NotFoundError()
        try:
            item = UUID(selectors["subscription"])
            version = int(selectors["revision"])
        except ValueError:
            raise NotFoundError() from None
        if version < 1 or str(version) != selectors["revision"]:
            raise NotFoundError()
        async with get_postgres().session_factory() as db:
            receipt = await db.scalar(
                text("""
                SELECT concat_ws('/', id, created_at, withdrawn_at)
                FROM user_data_use WHERE subject=:owner AND use=:scope
                ORDER BY created_at DESC LIMIT 1
                """),
                dict(owner=p.subject, scope=f"subscription:{item}@{version}"),
            )
        # The order can outlive consent. The page rechecks its exact version on entry.
        return Snapshot(receipt or "no-consent")
    if page == "consents":
        if selectors.keys() & {"material", "category"}:
            raise NotFoundError()
        filters = {
            k: v
            for k, v in selectors.items()
            if k not in {"withdrawal", "shareOperation"}
        }
        if filters.get("view") == "reads":
            filters.pop("view")
        try:
            if "withdrawal" in selectors:
                UUID(selectors["withdrawal"])
            op = (
                UUID(selectors["shareOperation"])
                if "shareOperation" in selectors
                else None
            )
            query = AuthorizationQuery.model_validate(filters)
        except (ValueError, ValidationError):
            raise NotFoundError() from None
        if op:
            if "withdrawal" in selectors or selectors.get("view") == "reads":
                raise NotFoundError()
            async with get_postgres().session_factory() as db:
                row = (
                    await db.execute(
                        text("""
                    SELECT share_id,revision FROM knowledge_share
                     WHERE operation=:op AND sender=:actor AND action<>'upstream'
                """),
                        dict(op=op, actor=p.subject),
                    )
                ).one_or_none()
            if not row:
                raise NotFoundError()
            return selected(f"{op}/{row.revision}", "authorization", row.share_id, None)
        if not query.authorization_id:
            return Snapshot("consents")
        async with get_postgres().session_factory() as db:
            found = await list_authorizations(db, p.subject, query, datetime.now(UTC))
        if not found.items:
            raise NotFoundError()
        return selected(
            sha256(found.model_dump_json(exclude={"checked_at"}).encode()).hexdigest(),
            "authorization",
            query.authorization_id,
            None,
        )
    if page != "library":
        if selectors:
            raise NotFoundError()
        return Snapshot(page)
    return await _material(p.subject, selectors)


def _id(value: str) -> UUID:
    try:
        key = UUID(value)
    except ValueError:
        raise NotFoundError() from None
    if str(key) != value.lower():
        raise NotFoundError()
    return key


async def _contribution(actor: str, fields: dict[str, str]) -> Snapshot:
    if not fields:
        return Snapshot("contributions")
    if fields.keys() == {"material", "version"}:
        return await _material(
            actor, {"material": fields["material"], "version_no": fields["version"]}
        )
    if len(fields) != 1:
        raise NotFoundError()
    kind, value = next(iter(fields.items()))
    key = _id(value)
    async with get_postgres().session_factory() as db:
        if kind == "operation":
            context = Context(db, actor, lambda: datetime.now(UTC))
            key = (await contributions.receipt(context, key)).application
        elif kind not in {"application", "after"}:
            raise NotFoundError()
        row = await contribution_record.current(db, key, actor)
        if kind == "after":
            return Snapshot("contributions")
        return selected(
            f"{key}/{row.revision}/{row.edition}/{row.operation}",
            "contribution",
            key,
            f"v{row.version} · r{row.revision}",
        )


async def _material(actor: str, fields: dict[str, str]) -> Snapshot:
    if not fields.keys() <= {"material", "category", "version_no", "holding_id"}:
        raise NotFoundError()
    if "material" not in fields:
        if "version_no" in fields or "holding_id" in fields:
            raise NotFoundError()
        return Snapshot("home")
    item = _id(fields["material"])
    version = fields.get("version_no")
    if version is not None and not re.fullmatch(r"[1-9][0-9]{0,8}", version):
        raise NotFoundError()
    request = held_versions(actor, int(version) if version else None).where(
        Item.id == item
    )
    if "holding_id" in fields:
        if not version:
            raise NotFoundError()
        request = request.where(Holding.id == _id(fields["holding_id"]))
    return await _edition(request)


async def _edition(request: Select[tuple[Item, Holding, Version]]) -> Snapshot:
    async with get_postgres().session_factory() as db:
        record = (
            (await db.execute(request.order_by(*preferred()).limit(1))).tuples().first()
        )
        if record is None:
            raise NotFoundError()
        material, holding, edition = record
        return Snapshot(
            f"{edition.id}/{edition.sha256}/{holding.id}/{material.updated_at}",
            TopicItem(kind="material", key=edition.id, name=f"v{edition.version_no}"),
            holding_id=holding.id,
        )


async def check_followup(
    owner: Visitor, kind: Kind, key: UUID, holding_id: UUID | None
) -> Followup:
    """KnowService reviews and submits the same item after the short visit expires."""
    if kind == "material" and holding_id:
        found = await _edition(
            held_editions(owner.subject).where(
                Version.id == key, Holding.id == holding_id
            )
        )
    elif kind == "contribution" and holding_id is None:
        found = await _contribution(owner.subject, {"application": str(key)})
    else:
        raise NotFoundError()
    return Followup(
        kind=kind, key=key, revision=sha256(found.revision.encode()).hexdigest()
    )
