"""跨应用跳转的约定（app/domain/cross_app.py）：链接带来的参数不可信；回跳地址只从配置里来。"""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest
from test_auth_service import FixtureSettings

import app.interfaces.http.middleware.auth as auth_middleware
from app.domain.cross_app import (
    Source,
    Target,
    parse_sources,
    parse_targets,
)
from app.main import app
from core.config import get_settings
from tests.test_auth_routes_security import FakeAuthService, session

SOURCES = (
    '{"knowbench": {"return_url": '
    '"https://knowbench.example.test/zh-CN/workbench/back?ref={ref}"},'
    ' "knowbase": {}}'
)
TARGETS = (
    '{"knowfeed": {"web_base_url": "https://knowfeed.example.test/"},'
    ' "knowbase": {"web_base_url": "https://knowbase.example.test"}}'
)


def test_the_way_back_comes_from_configuration_only():
    task = uuid4()
    sources = parse_sources(SOURCES)
    assert (
        sources["knowbench"].back_to(task)
        == f"https://knowbench.example.test/zh-CN/workbench/back?ref={task}"
    )
    assert sources["knowbase"].back_to(task) is None


# ---------------- 配置 ----------------
def test_the_two_settings():
    assert parse_sources(SOURCES) == {
        "knowbench": Source(
            "knowbench",
            "https://knowbench.example.test/zh-CN/workbench/back?ref={ref}",
        ),
        "knowbase": Source("knowbase"),
    }
    assert parse_targets(TARGETS) == {
        "knowfeed": Target("knowfeed", "https://knowfeed.example.test"),
        "knowbase": Target("knowbase", "https://knowbase.example.test"),
    }
    assert parse_sources("{}") == {} and parse_targets("") == {}
    blank = FixtureSettings()
    assert blank.cross_app_sources() == {"knowbench": Source("knowbench")}
    assert blank.cross_app_targets() == {}
    set_up = FixtureSettings(
        cross_app_sources_json=SOURCES,
        cross_app_targets_json=TARGETS,
    )
    assert set(set_up.cross_app_sources()) == {"knowbench", "knowbase"}
    assert (
        set_up.cross_app_targets()["knowfeed"].web_base_url
        == "https://knowfeed.example.test"
    )


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        "[]",
        '{"Knowbench": {}}',
        '{"in vestment": {}}',
        '{"knowbench": []}',
        '{"knowbench": {"return_to": "https://a.example.test"}}',
        '{"knowbench": {"return_url": 1}}',
        '{"knowbench": {"return_url": "https://a.example.test/"}}',
        '{"knowbench": {"return_url": "/relative?ref={ref}"}}',
        '{"knowbench": {"return_url": "javascript:alert(1)"}}',
        '{"knowbench": {"return_url": "ftp://a.example.test/{ref}"}}',
        '{"knowbench": {"return_url": "https://u:p@a.example.test/?ref={ref}"}}',
        '{"knowbench": {"return_url": "https://a.example.test/{ref}/{ref}"}}',
        '{"knowbench": {"return_url": "https://a.example.test/{other}"}}',
        '{"knowbench": {"return_url": "https://{ref}.example.test/"}}',
        '{"knowbench": {"return_url": "https://a.example.test/ x?ref={ref}"}}',
        '{"knowbench": {"return_url": "https://a.example.test/#ref={ref}"}}',
        '{"knowbench": {"return_url": "https://a.example.test:port/?ref={ref}"}}',
    ],
)
def test_a_wrong_list_of_sources_stops_the_start(bad):
    with pytest.raises(ValueError):
        parse_sources(bad)
    with pytest.raises(ValueError):
        FixtureSettings(cross_app_sources_json=bad)


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        '{"knowfeed": {}}',
        '{"knowfeed": {"web_base_url": ""}}',
        '{"knowfeed": {"web_base_url": "knowfeed.example.test"}}',
        '{"knowfeed": {"web_base_url": "https://knowfeed.example.test/?a=1"}}',
        '{"knowfeed": {"web_base_url": "https://u:p@knowfeed.example.test"}}',
        '{"knowfeed": {"web_base_url": "https://knowfeed.example.test", "token": "x"}}',
        '{"INFO": {"web_base_url": "https://knowfeed.example.test"}}',
    ],
)
def test_a_wrong_list_of_targets_stops_the_start(bad):
    with pytest.raises(ValueError):
        parse_targets(bad)
    with pytest.raises(ValueError):
        FixtureSettings(cross_app_targets_json=bad)


# ---------------- 接口 ----------------
@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch):
    fake = FakeAuthService({"member": session("web", "profile:read")})
    monkeypatch.setattr(auth_middleware, "web_auth_service", fake)
    app.dependency_overrides[get_settings] = lambda: FixtureSettings(
        app_slug="knowbase",
        cross_app_sources_json=SOURCES,
        cross_app_targets_json=TARGETS,
    )
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_settings, None)


def client(*, cookie: bool = True) -> httpx.AsyncClient:
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )
    if cookie:
        http.cookies.set("sunmoonai_knowbase_web_sid", "member")
    return http


@pytest.mark.asyncio
async def test_where_this_application_takes_people(signed_in):
    async with client() as http:
        got = await http.get("/api/web/v1/cross-app/links")
    assert got.status_code == 200
    assert got.json() == {
        "app": "knowbase",
        "targets": {
            "knowfeed": {"web_base_url": "https://knowfeed.example.test"},
            "knowbase": {"web_base_url": "https://knowbase.example.test"},
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["links", "uploads/" + "a" * 64])
async def test_only_people_who_signed_in(signed_in, path):
    async with client(cookie=False) as http:
        got = await http.get(f"/api/web/v1/cross-app/{path}")
    assert got.status_code == 401


def test_nothing_here_changes_anything():
    methods = {
        method
        for route in app.routes
        if getattr(route, "path", "").startswith("/api/web/v1/cross-app")
        for method in getattr(route, "methods", set())
    }
    assert methods == {"GET"}
