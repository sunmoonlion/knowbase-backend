"""Personal organization confers no read rights."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.library_folders import (
    FolderDecision,
    FolderImpact,
    FolderReceipt,
    FolderTree,
    Organize,
)
from app.domain.security import Principal
from app.infrastructure.repositories import library_folders
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.http.middleware.auth import get_web_current_user

router = APIRouter(prefix="/web/v1/library/folders", tags=["Web 资料库"])
DB = Annotated[AsyncSession, Depends(get_db_session)]
User = Annotated[Principal, Depends(get_web_current_user)]


@router.get("")
async def folders(user: User, db: DB) -> FolderTree:
    return await library_folders.tree(db, user.subject)


@router.post("/preview")
async def preview(req: Organize, user: User, db: DB) -> FolderImpact:
    return await library_folders.preview(db, user.subject, req)


@router.post("/decisions")
async def decide(decision: FolderDecision, user: User, db: DB) -> FolderReceipt:
    return await library_folders.decide(db, user.subject, decision)


@router.get("/decisions/{operation}")
async def receipt(operation: UUID, user: User, db: DB) -> FolderReceipt:
    return await library_folders.lookup(db, user.subject, operation)
