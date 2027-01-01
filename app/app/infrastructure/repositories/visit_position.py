"""Only a current personal item can be selected on returning to the library."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import text

from app.application.dto.visit_snapshot import Snapshot, Visitor, selected
from app.application.errors.exceptions import NotFoundError
from app.domain.authorizations import AuthorizationQuery
from app.domain.security import Principal
from app.infrastructure.repositories.authorizations import list_authorizations
from app.infrastructure.storage.postgres import get_postgres

PAGES = (
    r"(?:library|upload|settings|consents|subscriptions|"
    r"supply/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})"
)
SELECTORS = {
    "subscription",
    "revision",
    "category",
    "material",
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
    if page.startswith("supply/"):
        if selectors:
            raise NotFoundError()
        # The browser session rechecks ownership at both ends of the visit.
        # No order information, including its identifier, goes to the service hall.
        return Snapshot("supply")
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
    if not selectors.keys() <= {"material", "category"}:
        raise NotFoundError()
    if "material" not in selectors:
        return Snapshot("home")
    try:
        item = UUID(selectors["material"])
    except ValueError:
        raise NotFoundError() from None
    async with get_postgres().session_factory() as db:
        row = (
            await db.execute(
                text("""
            SELECT concat_ws('/',current_version,updated_at), name
            FROM user_data_item WHERE id=:item AND owner_subject=:owner
              AND deleted_at IS NULL AND disabled_at IS NULL AND purged_at IS NULL
        """),
                dict(item=item, owner=p.subject),
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError()
        return selected(row[0], "material", item, row[1])
