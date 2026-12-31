"""KnowMart adds a locator as the signed-in user. KnowBase owns the full lifecycle."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError
from app.application.services.user_library_service import UserLibraryService
from app.domain.library_favorites import (
    FavoriteCards,
    FavoriteDecision,
    FavoriteReceipt,
    PublicCards,
)
from app.domain.public_access import PublicGate
from app.domain.security import Principal
from app.domain.user_data import Owner
from app.infrastructure.repositories import library_favorites as repo
from app.infrastructure.security.public_access import public_gate
from app.infrastructure.security.user_token import require_user_owner
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_data_errors import call
from app.interfaces.endpoints.user_library_routes import get_user_library_service
from app.interfaces.http.internal.host_guard import internal_host_only
from app.interfaces.http.middleware.auth import get_web_current_user
from core.config import get_settings


def _private(response: Response) -> PublicGate:
    response.headers["Cache-Control"] = "private, no-store"
    return public_gate(get_settings())


def _market(owner: Annotated[Owner, Depends(require_user_owner)]) -> str:
    if owner.app != "knowmart":
        raise ForbiddenError(code="user_token_app_denied")
    return owner.subject


router = APIRouter(dependencies=[Depends(_private)])
market = APIRouter(
    prefix="/internal/v2/user-data",
    dependencies=[Depends(internal_host_only)],
    tags=["内部-资料库"],
)
web = APIRouter(prefix="/web/v1/library", tags=["Web 资料库"])
DB = Annotated[AsyncSession, Depends(get_db_session)]
Gate = Annotated[PublicGate, Depends(_private)]
Buyer = Annotated[str, Depends(_market)]
User = Annotated[Principal, Depends(get_web_current_user)]
Page = Annotated[int, Query(ge=1, le=1000000)]


@market.get("/public-cards")
async def cards(
    subject: Buyer,
    db: DB,
    gate: Gate,
    page: Page = 1,
    q: Annotated[str, Query(max_length=100)] = "",
) -> PublicCards:
    return await repo.originals(db, subject, gate, q, page)


@market.post("/favorites")
async def save(
    req: FavoriteDecision, subject: Buyer, db: DB, gate: Gate
) -> FavoriteReceipt:
    return await repo.decide(db, subject, gate, req, save=True)


@market.get("/favorites/{operation}")
async def saved(operation: UUID, subject: Buyer, db: DB) -> FavoriteReceipt:
    return await repo.lookup(db, subject, operation)


@web.get("/favorites")
async def favorites(user: User, db: DB, gate: Gate, page: Page = 1) -> FavoriteCards:
    return await repo.favorites(db, user.subject, gate, page)


@web.post("/favorites/remove")
async def remove(
    req: FavoriteDecision, user: User, db: DB, gate: Gate
) -> FavoriteReceipt:
    return await repo.decide(db, user.subject, gate, req, save=False)


@web.get("/favorites/{operation}")
async def receipt(operation: UUID, user: User, db: DB) -> FavoriteReceipt:
    return await repo.lookup(db, user.subject, operation)


@web.get("/public-originals/{item}/{version}")
async def original(
    item: UUID,
    version: int,
    user: User,
    db: DB,
    gate: Gate,
    library: Annotated[UserLibraryService, Depends(get_user_library_service)],
) -> Response:
    pin = await repo.public_version(db, user.subject, gate, item, version)
    content = await call(lambda: library.verified_blob(pin))
    await repo.release(db, user.subject, gate, pin)
    return Response(
        content,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": "attachment",
            "X-Content-Type-Options": "nosniff",
        },
    )


router.include_router(market)
router.include_router(web)
