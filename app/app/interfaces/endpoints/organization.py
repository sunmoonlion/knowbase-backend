"""Version details, Advanced settings and recovery of an owner's original decision."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError
from app.domain.library_organization import (
    Action,
    Automatic,
    Overview,
    Preview,
    Receipt,
    Selection,
)
from app.domain.organization_delivery import EXCERPT, Excerpt, Release
from app.domain.security import Principal
from app.infrastructure.repositories import (
    organization_actions,
    organization_source,
    organization_views,
)
from app.infrastructure.security.relation_auth import (
    ServiceCaller,
    require_organization_service,
)
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_data_errors import call
from app.interfaces.http.internal.host_guard import internal_host_only
from app.interfaces.http.middleware.auth import get_web_current_user


def private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/organization", dependencies=[Depends(private)])
DB = Annotated[AsyncSession, Depends(get_db_session)]
User = Annotated[Principal, Depends(get_web_current_user)]


@router.get("")
async def organization_history(
    user: User,
    db: DB,
    work: UUID | None = None,
    after: UUID | None = None,
) -> Overview:
    return await call(
        lambda: organization_views.overview(db, user.subject, work=work, after=after)
    )


@router.post("/preview")
async def organization_preview(
    body: Selection | Automatic, user: User, db: DB
) -> Preview:
    return await call(lambda: organization_source.preview(db, user.subject, body))


@router.get("/receipts/{operation}")
async def organization_receipt(operation: UUID, user: User, db: DB) -> Receipt:
    receipt = await call(
        lambda: organization_views.receipt(db, user.subject, operation)
    )
    assert receipt is not None
    return receipt


@router.post("/actions")
async def decide_organization(action: Action, user: User, db: DB) -> Receipt:
    return await call(lambda: organization_actions.apply(db, user.subject, action))


internal = APIRouter(
    dependencies=[Depends(internal_host_only), Depends(private)],
)


@internal.post(EXCERPT.removeprefix("/api"))
async def authorized_organization_excerpt(
    body: Release,
    db: DB,
    caller: Annotated[ServiceCaller, Depends(require_organization_service)],
) -> Excerpt:
    if caller.caller != "knowbench":
        raise ForbiddenError()
    return await call(lambda: organization_source.excerpt(db, body))
