"""KnowLab freeze and KnowMart acquisition evidence, read by the owner's library."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError
from app.domain.library_search import (
    HeldMethod,
    MethodPage,
    MethodQuery,
    VisibleBranches,
)
from app.domain.method_classification import AuthorEdit, AuthorView
from app.domain.personal_methods import HoldingNotice, HoldingReceipt
from app.domain.security import Principal
from app.infrastructure.repositories.personal_methods import (
    author_classification,
    branches,
    method_detail,
    methods,
    receipt,
    receive,
)
from app.infrastructure.security.relation_auth import (
    ServiceCaller,
    require_directory_service,
    require_purchase_service,
)
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_data_errors import call as _call
from app.interfaces.http.internal.host_guard import internal_host_only
from app.interfaces.http.middleware.auth import get_web_current_user


def private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(dependencies=[Depends(private)])
internal = APIRouter(
    prefix="/internal/v1/method-holdings", dependencies=[Depends(internal_host_only)]
)
DB = Annotated[AsyncSession, Depends(get_db_session)]
Web = Annotated[Principal, Depends(get_web_current_user)]


def author(
    caller: Annotated[ServiceCaller, Depends(require_directory_service)],
) -> None:
    if caller.caller != "knowlab":
        raise ForbiddenError()


def buyer(caller: Annotated[ServiceCaller, Depends(require_purchase_service)]) -> None:
    if caller.caller != "knowmart":
        raise ForbiddenError()


@internal.post("/author", dependencies=[Depends(author)])
async def record_author(n: HoldingNotice, db: DB) -> HoldingReceipt:
    if n.subject != n.author:
        raise ForbiddenError()
    return await receive(db, "author", n)


@internal.get("/author/{operation}", dependencies=[Depends(author)])
async def author_receipt(operation: UUID, db: DB) -> HoldingReceipt:
    return await receipt(db, "author", operation)


@internal.get(
    "/author/{author_operation}/classification", dependencies=[Depends(author)]
)
async def read_method_classification(
    author_operation: UUID, db: DB, operation: UUID | None = None
) -> AuthorView:
    """KnowLab opens a held version or looks up its original classification receipt."""
    return await author_classification(db, author_operation, operation=operation)


@internal.post(
    "/author/{author_operation}/classification", dependencies=[Depends(author)]
)
async def classify_method(
    author_operation: UUID, body: AuthorEdit, db: DB
) -> AuthorView:
    """KnowLab sends a decision only after checking the author and frozen version."""
    return await _call(lambda: author_classification(db, author_operation, edit=body))


@internal.post("/market", dependencies=[Depends(buyer)])
async def record_buyer(n: HoldingNotice, db: DB) -> HoldingReceipt:
    if n.subject == n.author:
        raise ForbiddenError()
    return await receive(db, "market", n)


@internal.get("/market/{operation}", dependencies=[Depends(buyer)])
async def buyer_receipt(operation: UUID, db: DB) -> HoldingReceipt:
    return await receipt(db, "market", operation)


router.include_router(internal)


@router.get("/web/v1/library/classification-branches")
async def visible_branches(db: DB, user: Web) -> VisibleBranches:
    """The library's industry tree shows only this holder's visible branches."""
    return await _call(lambda: branches(db, user.subject))


@router.get("/web/v1/library/methods")
async def list_methods(
    db: DB, user: Web, query: Annotated[MethodQuery, Query()]
) -> MethodPage:
    return await _call(lambda: methods(db, user.subject, query))


@router.get("/web/v1/library/methods/{holding_id}")
async def detail(holding_id: UUID, db: DB, user: Web) -> HeldMethod:
    return await method_detail(db, user.subject, holding_id)
