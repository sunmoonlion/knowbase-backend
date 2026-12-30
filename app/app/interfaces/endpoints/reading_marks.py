"""Only the signed-in reader can retrieve their marks and receipts."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.reading_marks import Decision, Mark, MarkReceipt
from app.domain.security import Principal
from app.infrastructure.repositories import reading_marks
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.http.middleware.auth import get_web_current_user


def private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(
    prefix="/web/v1/library", tags=["Web 资料库"], dependencies=[Depends(private)]
)
DB = Annotated[AsyncSession, Depends(get_db_session)]
User = Annotated[Principal, Depends(get_web_current_user)]


@router.get("/materials/{item_id}/versions/{version_no}/marks")
async def marks(item_id: UUID, version_no: int, user: User, db: DB) -> list[Mark]:
    return await reading_marks.list_for(db, user.subject, item_id, version_no)


@router.post("/marks")
async def change(decision: Decision, user: User, db: DB) -> MarkReceipt:
    return await reading_marks.save(db, user.subject, decision)


@router.get("/marks/{operation}")
async def lookup(operation: UUID, user: User, db: DB) -> MarkReceipt:
    return await reading_marks.receipt(db, user.subject, operation)
