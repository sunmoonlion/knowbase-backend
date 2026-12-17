"""KnowBase reads subscription orders and supply results under the current viewer."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Query, Response
from pydantic import BaseModel

from app.application.dto.center_subscriptions import (
    Subscription,
    SubscriptionPage,
    SubscriptionSummary,
    View,
)
from app.application.dto.shared_preferences import identity_digest
from app.application.dto.supply_result import SupplyResult
from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    NotFoundError,
    ServiceUnavailableError,
    UnauthorizedError,
)
from app.domain.security import BrowserSession
from app.infrastructure.external.center_reader import read_source
from app.interfaces.http.middleware.auth import (
    get_web_browser_session,
    web_auth_service,
)
from core.config import get_settings

router = APIRouter(prefix="/web/v1/library")
Login = Annotated[BrowserSession, Depends(get_web_browser_session)]
SID = Annotated[
    str, Cookie(alias=get_settings().browser_profile("web").session_cookie_name)
]


class Order(SubscriptionSummary):
    item_id: UUID


class Orders(BaseModel):
    actor_id: UUID
    items: list[Order]
    following: UUID | None = None


def _order(row: Subscription) -> Order:
    if row.kind == "project":
        raise NotFoundError()
    return Order.model_validate(row.model_dump(exclude={"revision", "project_id"}))


async def _fetch[T: Subscription | SubscriptionPage | SupplyResult](
    login: BrowserSession,
    sid: str,
    response: Response,
    tail: str,
    params: dict,
    model: type[T],
) -> tuple[UUID, T]:
    response.headers["Cache-Control"] = "private, no-store"
    p = login.principal
    settings = get_settings()
    if (
        not p.actor_id
        or not p.session_epoch
        or p.surface != "web"
        or p.app != settings.app_slug
    ):
        raise UnauthorizedError()
    audience = settings.knowfeed_user_audience.strip()
    if not audience or not settings.knowfeed_internal_origin:
        raise ServiceUnavailableError()
    token = await web_auth_service.user_token(sid, audience=audience)
    result = await read_source(
        settings.knowfeed_internal_origin,
        token,
        identity_digest(p.issuer, p.subject),
        "supply-notices" if model is SupplyResult else "subscriptions",
        tail,
        params,
        model,
    )
    if await web_auth_service.get_browser_session(sid) != login:
        raise UnauthorizedError()
    return p.actor_id, result


@router.get("/subscription-orders")
async def list_orders(
    login: Login, sid: SID, response: Response, view: View, start: UUID | None = None
) -> Orders:
    params = {"view": view, "limit": "11"}
    if start:
        params["start"] = str(start)
    actor, page = await _fetch(login, sid, response, "", params, SubscriptionPage)
    if len(page.items) > 11 or (
        start and (not page.items or page.items[0].item_id != start)
    ):
        raise ConcurrencyConflictError()
    return Orders(
        actor_id=actor,
        items=[_order(i) for i in page.items[:10]],
        following=page.items[10].item_id if len(page.items) > 10 else None,
    )


@router.get("/subscription-orders/{item}")
async def read_order(
    item: UUID,
    revision: Annotated[int, Query(ge=1)],
    login: Login,
    sid: SID,
    response: Response,
) -> Orders:
    actor, row = await _fetch(
        login, sid, response, "/record", {"pin": str(item)}, Subscription
    )
    if row.item_id != item:
        raise NotFoundError()
    if row.version != revision:
        raise ConcurrencyConflictError()
    return Orders(actor_id=actor, items=[_order(row)])


class Progress(BaseModel):
    actor_id: UUID
    result: SupplyResult


@router.get("/supply-results/{event}")
async def read_progress(
    event: UUID, login: Login, sid: SID, response: Response
) -> Progress:
    actor, notice = await _fetch(
        login, sid, response, "/" + str(event), {}, SupplyResult
    )
    if notice.event != event:
        raise NotFoundError()
    return Progress(actor_id=actor, result=notice)
