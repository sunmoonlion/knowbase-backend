"""Only a current personal item can be selected on returning to the library."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import text

from app.application.errors.exceptions import NotFoundError
from app.domain.authorizations import AuthorizationQuery
from app.domain.security import Principal
from app.infrastructure.repositories.authorizations import list_authorizations
from app.infrastructure.storage.postgres import get_postgres

PAGES = r"(?:library|upload|settings|consents|subscriptions)"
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
    "material_id",
    "version_no",
    "authorization_id",
}


async def revision(p: Principal, page: str, selectors: dict[str, str]) -> str:
    if page == "subscriptions":
        if not selectors:
            return "subscriptions"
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
        return receipt or "no-consent"
    if page == "consents":
        if selectors.keys() & {"material", "category"}:
            raise NotFoundError()
        filters = {k: v for k, v in selectors.items() if k != "withdrawal"}
        if filters.get("view") == "reads":
            filters.pop("view")
        try:
            if "withdrawal" in selectors:
                UUID(selectors["withdrawal"])
            query = AuthorizationQuery.model_validate(filters)
        except (ValueError, ValidationError):
            raise NotFoundError() from None
        if not query.authorization_id:
            return "consents"
        async with get_postgres().session_factory() as db:
            found = await list_authorizations(db, p.subject, query, datetime.now(UTC))
        if not found.items:
            raise NotFoundError()
        return sha256(
            found.model_dump_json(exclude={"checked_at"}).encode()
        ).hexdigest()
    if not selectors.keys() <= {"material", "category"}:
        raise NotFoundError()
    if "material" not in selectors:
        return "home"
    try:
        item = UUID(selectors["material"])
    except ValueError:
        raise NotFoundError() from None
    async with get_postgres().session_factory() as db:
        value = await db.scalar(
            text("""
            SELECT concat_ws('/',current_version,updated_at)
            FROM user_data_item WHERE id=:item AND owner_subject=:owner
              AND deleted_at IS NULL AND disabled_at IS NULL AND purged_at IS NULL
        """),
            dict(item=item, owner=p.subject),
        )
        if value is None:
            raise NotFoundError()
        return str(value)
