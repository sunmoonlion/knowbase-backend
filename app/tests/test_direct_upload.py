"""Only the owner may resume the requested item from a live revision."""

from uuid import uuid4

from redis.exceptions import RedisError
from test_auth_service import FakeRedis, FakeRedisHolder, FixtureSettings
from test_durable_delivery_db import db as db
from test_user_library_http import BASE
from test_user_library_http import api as api

from app.domain.user_data import Owner
from app.infrastructure.storage import redis
from app.interfaces.http.web import cross_app
from core.config import get_settings


async def test_upload_links_follow_the_original_need(api, monkeypatch):
    client, state = api
    web = state["app"]
    store = FakeRedis()
    monkeypatch.setattr(redis, "get_redis", lambda: FakeRedisHolder(store))
    web.include_router(cross_app.router, prefix="/api")
    web.dependency_overrides[cross_app.get_web_current_user] = lambda: state["owner"]
    enabled = settings = FixtureSettings(
        cross_app_sources_json='{"knowbench":{"return_url":"https://work.example/zh-CN/workbench?ref={ref}"}}',
    )
    web.dependency_overrides[get_settings] = lambda: settings
    task = str(uuid4())
    needs = [
        dict(
            key=f"req_{i}",
            name="汇总",
            subject="org:kb-stats",
            doc_type="other_table",
            period={"kind": "none"},
            formats=["csv"],
            sources=sources,
        )
        for i, sources in enumerate([[], ["output"], ["collected"], ["upload"]])
    ]
    response = await client.post(
        f"{BASE}/resolutions",
        json={
            "consumer": "expert:qa@1",
            "contract_version": "data-request/v1",
            "params": {"task_date": "2027-01-01"},
            "needs": needs,
        },
    )
    assert response.status_code == 201, response.text
    url = f"{BASE}/resolutions/{response.json()['resolution_id']}"
    opened = await client.get(url, params={"upload_for": task})
    assert opened.status_code == 200
    assert opened.headers["cache-control"] == "private, no-store"
    links = opened.json()["upload_refs"]
    assert links.keys() == {"0", "3"} and len(set(links.values())) == 2
    assert not (await client.get(url)).json()["upload_refs"]
    assert (
        await client.get(url, params={"upload_for": task, "revision": 1})
    ).status_code == 422
    path = "/api/web/v1/cross-app/uploads/"
    link = path + links["0"]
    settings = FixtureSettings(cross_app_sources_json="{}")
    assert (await client.get(url, params={"upload_for": task})).json()[
        "upload_refs"
    ] == {}
    assert (await client.get(link)).status_code == 404
    settings = enabled
    wrong = link[:-1] + ("1" if link[-1] == "0" else "0")
    unknown = await client.get(wrong)
    assert unknown.status_code == 404
    state["owner"] = Owner("bob", "knowbench")
    other = await client.get(link)
    assert other.status_code == 404
    assert other.json()["code"] == unknown.json()["code"] == "upload_link_not_found"
    state["owner"] = Owner("alice", "knowbench")
    issued = await client.get(
        link, params={"doc_type": "law", "return_url": "https://invalid.example"}
    )
    assert issued.status_code == 200
    assert (
        issued.json()["return_url"]
        == f"https://work.example/zh-CN/workbench?ref={task}"
    )
    assert issued.json()["prefill"] == {
        "subject": "org:kb-stats",
        "doc_type": "other_table",
        "edition": "full",
    }
    assert (await client.get(link)).json() == issued.json()
    assert issued.headers["cache-control"] == "private, no-store"
    assert (await client.get(path + "bad")).status_code == 422

    async def unavailable(*args: object, **kwargs: object) -> None:
        raise RedisError()

    with monkeypatch.context() as outage:
        outage.setattr(store, "get", unavailable)
        outage.setattr(store, "set", unavailable)
        assert (await client.get(link)).status_code == 503
        assert (await client.get(url, params={"upload_for": task})).status_code == 503
        assert (await client.get(url)).status_code == 200
    archived = dict(store.values)
    store.values.clear()
    assert (await client.get(link)).status_code == 404
    store.values.update(archived)
    changed = await client.put(url + "/needs", json={"needs": [needs[1]]})
    assert changed.status_code == 201, changed.text
    assert (await client.get(link)).status_code == 404
    assert (await client.get(url, params={"upload_for": task})).json()[
        "upload_refs"
    ] == {}
    assert (
        await client.get("/api/web/v1/cross-app/origin?from=knowbench&ref=old")
    ).status_code == 404
