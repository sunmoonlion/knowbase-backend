"""Detail and multi-select both confirm a single preview per owned original."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import disposal as m
from app.application.services.user_library_service import UserLibraryService
from app.domain.security import Principal
from app.infrastructure.repositories import clearance, recycle
from app.infrastructure.repositories.disposal_actions import Actions
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_data_errors import call
from app.interfaces.endpoints.user_library_routes import get_user_library_service
from app.interfaces.http.middleware.auth import get_web_current_user
from core.config import get_settings

router = APIRouter()


def owner(
    user: Annotated[Principal, Depends(get_web_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    response: Response,
) -> Actions:
    response.headers["Cache-Control"] = "no-store"
    return Actions(db, user.subject)


Owner = Annotated[Actions, Depends(owner)]
Library = Annotated[UserLibraryService, Depends(get_user_library_service)]


@router.get("/materials/{material}/removal")
async def review_removal(material: UUID, a: Owner, lib: Library) -> m.Preview:
    scope = await recycle.review(
        a.db, a.actor, material, lib.now(), get_settings().user_data_recycle_days
    )
    return scope.view


@router.post("/materials/{material}/removal")
async def remove_original(
    material: UUID, a: Owner, lib: Library, cmd: m.Remove
) -> m.Receipt:
    return await recycle.remove(
        a, material, cmd, lib.now(), get_settings().user_data_recycle_days
    )


@router.post("/recycle/search")
async def recycled(a: Owner, query: m.Search) -> m.Page:
    return await recycle.search(a, query)


@router.get("/recycle/receipts/{operation}")
async def owner_disposal_receipt(a: Owner, operation: UUID) -> m.Receipt:
    return await a.receipt(operation)


@router.get("/recycle/{record}")
async def owner_disposal(a: Owner, record: UUID, lib: Library) -> m.Detail:
    return await recycle.detail(a, record, lib.now())


@router.post("/recycle/{record}")
async def owner_disposal_decision(
    a: Owner, record: UUID, lib: Library, cmd: m.Restore | m.Clear | m.Stop
) -> m.Receipt:
    if isinstance(cmd, m.Stop):
        return await clearance.stop(a, record, cmd, lib.now())
    if isinstance(cmd, m.Clear):
        return await clearance.confirm(a, record, cmd, lib.now())
    return await call(lambda: recycle.restore(a, record, cmd, lib.now(), lib))
