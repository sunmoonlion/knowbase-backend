"""KnowLab freeze and KnowMart acquisition evidence, read by the owner's library."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError
from app.domain.personal_methods import (
    HeldMethod,
    HoldingNotice,
    HoldingReceipt,
    Kind,
    MethodPage,
    Source,
)
from app.domain.security import Principal
from app.infrastructure.repositories.personal_methods import (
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


@internal.post("/market", dependencies=[Depends(buyer)])
async def record_buyer(n: HoldingNotice, db: DB) -> HoldingReceipt:
    if n.subject == n.author:
        raise ForbiddenError()
    return await receive(db, "market", n)


@internal.get("/market/{operation}", dependencies=[Depends(buyer)])
async def buyer_receipt(operation: UUID, db: DB) -> HoldingReceipt:
    return await receipt(db, "market", operation)


router.include_router(internal)


@router.get("/web/v1/library/methods")
async def list_methods(
    db: DB,
    user: Web,
    kind: Kind | None = None,
    source: Source | None = None,
    q: Annotated[str, Query(max_length=200)] = "",
    order: Literal["recent", "name"] = "recent",
    limit: Annotated[int, Query(ge=1, le=50)] = 30,
    cursor: Annotated[str | None, Query(max_length=100)] = None,
    method_id: UUID | None = None,
    version: Annotated[int | None, Query(ge=1, le=2147483647)] = None,
) -> MethodPage:
    return await methods(
        db,
        user.subject,
        kind=kind,
        source=source,
        q=q.strip(),
        order=order,
        limit=limit,
        cursor=cursor,
        method_id=method_id,
        version=version,
    )


@router.get("/web/v1/library/methods/{holding_id}")
async def detail(holding_id: UUID, db: DB, user: Web) -> HeldMethod:
    return await method_detail(db, user.subject, holding_id)
