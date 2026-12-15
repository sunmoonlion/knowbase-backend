"""Only a current personal item can be selected on returning to the library."""

from uuid import UUID

from sqlalchemy import text

from app.application.errors.exceptions import NotFoundError
from app.domain.security import Principal
from app.infrastructure.storage.postgres import get_postgres

PAGES = r"(?:library|upload|settings|consents)"
SELECTORS = {"category", "material"}


async def revision(p: Principal, page: str, selectors: dict[str, str]) -> str:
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
