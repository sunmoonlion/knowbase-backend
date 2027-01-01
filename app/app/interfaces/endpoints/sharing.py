"""Material detail opens a share. Consents reopens, reads and changes its scope."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import sharing as m
from app.application.services.user_library_service import UserLibraryService
from app.application.services.user_run_service import UserRunService
from app.domain.library_reader import ReadingPage
from app.domain.security import Principal
from app.infrastructure.repositories import share_access, share_scope, sharing
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_data_errors import call
from app.interfaces.endpoints.user_library_routes import get_user_library_service
from app.interfaces.endpoints.user_run_routes import get_user_run_service
from app.interfaces.http.middleware.auth import get_web_current_user

router = APIRouter(prefix="/shares")
Library = Annotated[UserLibraryService, Depends(get_user_library_service)]
Runs = Annotated[UserRunService, Depends(get_user_run_service)]


def actor(
    user: Annotated[Principal, Depends(get_web_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    lib: Library,
    response: Response,
) -> share_scope.Context:
    response.headers["Cache-Control"] = "no-store"
    return share_scope.Context(db, user.subject, lib.now)


Actor = Annotated[share_scope.Context, Depends(actor)]


@router.get("/sources/{material}/{version}")
async def source(a: Actor, material: UUID, version: int) -> m.Offer:
    return await share_scope.offer(a, material, version)


@router.post("/preview")
async def preview(a: Actor, q: m.Request) -> m.Preview:
    return await sharing.preview(a, q)


@router.post("")
async def decide(a: Actor, cmd: m.Command) -> m.Receipt:
    return await sharing.decide(a, cmd)


@router.get("/receipts/{operation}")
async def receipt(a: Actor, operation: UUID) -> m.Receipt:
    return await sharing.receipt(a, operation)


@router.get("/{authorization}")
async def detail(a: Actor, authorization: UUID) -> m.Detail:
    return await share_scope.detail(a, authorization)


@router.post("/{authorization}/read")
async def read(
    a: Actor, authorization: UUID, q: m.Open, lib: Library, runs: Runs
) -> ReadingPage:
    return await call(lambda: share_access.read(a, authorization, q, lib, runs))


@router.get("/{authorization}/download")
async def download(
    a: Actor,
    authorization: UUID,
    revision: Annotated[int, Query(ge=1, le=2147483647)],
    lib: Library,
) -> Response:
    data, id = await call(
        lambda: share_access.download(a, authorization, revision, lib)
    )
    return Response(
        data,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": "attachment",
            "X-Read-Id": str(id),
            "X-Content-Type-Options": "nosniff",
        },
    )
