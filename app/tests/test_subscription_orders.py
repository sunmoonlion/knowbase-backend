from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import Response

from app.application.dto.center_subscriptions import Subscription, SubscriptionPage
from app.application.dto.supply_result import SuppliedMaterial, SupplyLine
from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    NotFoundError,
    UnauthorizedError,
)
from app.interfaces.http.web import subscription_orders as api
from tests.test_auth_routes_security import session


@pytest.mark.asyncio
async def test_owner_version_and_page(monkeypatch):
    settings = api.get_settings().model_copy(
        update={
            "knowfeed_internal_origin": "https://feed.test",
            "knowfeed_user_audience": "feed-web",
        }
    )
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    login = session("web")
    login = login.model_copy(
        update={"principal": login.principal.model_copy(update={"session_epoch": 3})}
    )
    auth = AsyncMock()
    auth.get_browser_session.return_value = login
    auth.user_token.return_value = "owner"
    monkeypatch.setattr(api, "web_auth_service", auth)
    now = datetime.now(UTC)
    rows = sorted(
        [
            Subscription(
                item_id=uuid4(),
                project_id=None,
                revision="f" * 64,
                name="Owner order",
                kind="url",
                state="active",
                version=2,
                next_at=now,
                expires_at=now,
                latest_at=None,
                latest=None,
                interval_hours=24,
            )
            for _ in range(11)
        ],
        key=lambda i: i.item_id,
    )
    read = AsyncMock(return_value=SubscriptionPage(items=rows))
    monkeypatch.setattr(api, "read_source", read)
    response = Response()
    page = await api.list_orders(login, "s", response, "active")
    assert len(page.items) == 10 and page.following == rows[-1].item_id
    assert "no-store" in response.headers["Cache-Control"]
    assert "revision" not in page.model_dump_json()
    auth.user_token.assert_awaited_once_with("s", audience="feed-web")
    with pytest.raises(ConcurrencyConflictError):
        await api.list_orders(login, "s", response, "active", uuid4())
    read.return_value = rows[0]
    item = rows[0].item_id
    assert (await api.read_order(item, 2, login, "s", response)).items == page.items[:1]
    with pytest.raises(NotFoundError):
        await api.read_order(uuid4(), 2, login, "s", response)
    with pytest.raises(ConcurrencyConflictError):
        await api.read_order(item, 1, login, "s", response)
    event = uuid4()
    read.return_value = api.SupplyResult(
        event=event,
        source="subscription",
        subject=item,
        version=1,
        window=uuid4(),
        edition=2,
        state="received",
        subscription="active",
        checked=now,
        finished=now,
        found=2,
        limited=1,
        demand=uuid4(),
        status="ready",
        lines=[
            SupplyLine(
                item=uuid4(),
                status="ready",
                requested=["original"],
                issue=None,
                materials=[
                    SuppliedMaterial(material_id=uuid4(), version_no=3, readings={})
                ],
            )
        ],
    )
    progress = await api.read_progress(event, login, "s", response)
    assert progress.result.subject == item
    assert progress.result.lines[0].materials[0].version_no == 3
    assert read.await_args is not None
    assert read.await_args.args[3:5] == ("supply-notices", "/" + str(event))
    with pytest.raises(NotFoundError):
        await api.read_progress(uuid4(), login, "s", response)
    auth.get_browser_session.return_value = None
    with pytest.raises(UnauthorizedError):
        await api.read_progress(event, login, "s", response)
    read.return_value = rows[0]
    with pytest.raises(UnauthorizedError):
        await api.read_order(item, 2, login, "s", response)


@pytest.mark.asyncio
async def test_supply_bookmark_rejects_other_accounts_and_extra_selectors(monkeypatch):
    from pydantic import ValidationError

    from app.infrastructure.repositories.visit_bookmarks import Position
    from app.infrastructure.repositories.visit_position import inspect_position
    from app.interfaces.http.web import visits

    evt = uuid4()
    page = "supply/" + str(evt)
    pos = Position(locale="zh-CN", page=page, selectors={})
    with pytest.raises(ValidationError):
        Position(locale="en", page=page + "/pay", selectors={})
    principal = session("web").principal
    with pytest.raises(NotFoundError):
        await inspect_position(principal, page, {"subscription": str(uuid4())})
    snapshot = await inspect_position(principal, page, {})
    assert (
        snapshot.item and snapshot.item.key == evt and snapshot.item.kind == "delivery"
    )
    wrong = AsyncMock(side_effect=NotFoundError())
    monkeypatch.setattr(visits, "read_progress", wrong)
    login = session("web")
    response = Response()
    with pytest.raises(NotFoundError):
        await visits.current_position(pos, login, "s", response)
    wrong.assert_awaited_once_with(evt, login, "s", response)
