from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import Response

from app.application.dto.center_subscriptions import Subscription, SubscriptionPage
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
    auth.get_browser_session.return_value = None
    with pytest.raises(UnauthorizedError):
        await api.read_order(item, 2, login, "s", response)
