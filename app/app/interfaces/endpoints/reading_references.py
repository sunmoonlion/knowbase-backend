"""KnowBench checks short-lived, user-issued references."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends

from app.application.errors.exceptions import ForbiddenError
from app.domain.reading_reference import (
    ReadingOffer,
    ReadingReference,
    ReferenceReceipt,
)
from app.domain.user_data import Owner
from app.infrastructure.repositories import reading_references as repo
from app.infrastructure.security.user_token import require_user_owner
from app.interfaces.endpoints.reading_marks import DB, User, private
from app.interfaces.http.internal.host_guard import internal_host_only

router = APIRouter(dependencies=[Depends(private)], tags=["资料选区"])
PATH = "/web/v1/library/reading-references"


@router.post(PATH)
async def offer(req: ReadingOffer, user: User, db: DB) -> ReferenceReceipt:
    return await repo.issue(db, user.subject, req)


@router.get(PATH + "/{operation}")
async def lookup(operation: UUID, user: User, db: DB) -> ReferenceReceipt:
    return await repo.receipt(db, user.subject, operation)


@router.post(PATH + "/{operation}/withdraw")
async def withdraw(operation: UUID, user: User, db: DB) -> ReferenceReceipt:
    return await repo.receipt(db, user.subject, operation, withdraw=True)


@router.get(
    "/internal/v2/user-data/reading-references/{reference}",
    dependencies=[Depends(internal_host_only)],
)
async def resolve(
    reference: UUID, user: Annotated[Owner, Depends(require_user_owner)], db: DB
) -> ReadingReference:
    if user.app != "knowbench":
        raise ForbiddenError(code="user_token_app_denied")
    return await repo.resolve(db, user.subject, reference)
