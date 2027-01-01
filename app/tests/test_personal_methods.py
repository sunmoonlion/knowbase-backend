"""Only the two accountable source services can supply evidence for a held version."""

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from test_durable_delivery_db import db as db

from app.infrastructure.security.relation_auth import (
    require_directory_service,
    require_purchase_service,
)
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.http.middleware.auth import get_web_current_user
from app.interfaces.http.routes import router

INTERNAL = "/api/internal/v1/method-holdings"
WEB = "/api/web/v1/library/methods"


def notice(**changes: Any) -> dict[str, Any]:
    return dict(
        dict(
            operation=str(uuid4()),
            subject="alice",
            author="alice",
            method_id=str(uuid4()),
            version=1,
            digest="sha256:" + "a" * 64,
            proof="sha256:" + "b" * 64,
            kind="tool",
            issued_at="2026-12-20T12:00:00Z",
            title="核对明细",
            purpose="核对签收",
            inputs=["运单号"],
            outputs=["分仓清单"],
            conditions=["已签收"],
        ),
        **changes,
    )


@pytest.fixture
def api(db):
    app = FastAPI()
    app.include_router(router, prefix="/api")
    register_exception_handlers(app)
    user = SimpleNamespace(subject="alice")
    lab = SimpleNamespace(caller="knowlab")
    market = SimpleNamespace(caller="knowmart")

    async def session():
        async with db() as s:
            yield s

    app.dependency_overrides.update(
        {
            get_db_session: session,
            get_web_current_user: lambda: user,
            require_directory_service: lambda: lab,
            require_purchase_service: lambda: market,
        }
    )
    return (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ),
        user,
        lab,
        market,
    )


@pytest.mark.asyncio
async def test_held_method_only_from_bound_source(api):
    c, _, lab, mart = api
    assert (await c.get(WEB)).status_code == 200
    assert (await c.get(WEB)).json()["items"] == []
    n = notice()
    assert (
        await c.post(INTERNAL + "/author", json={**n, "implementation": "never"})
    ).status_code == 422
    assert (
        await c.post(INTERNAL + "/author", json={**n, "subject": "delegate"})
    ).status_code == 403
    lab.caller, mart.caller = "knowmart", "knowlab"
    for path in ("author", "market"):
        assert (await c.post(INTERNAL + "/" + path, json=n)).status_code == 403
        assert (await c.get(f"{INTERNAL}/{path}/{n['operation']}")).status_code == 403
    lab.caller = "knowlab"
    assert (
        await c.post("http://public.test" + INTERNAL + "/author", json=n)
    ).status_code == 404
    assert (await c.get(WEB)).json()["items"] == []


@pytest.mark.asyncio
async def test_same_receipt_after_loss_concurrent_delivery_and_subject_switch(api):
    c, user, *_ = api
    n = notice()
    path = INTERNAL + "/author"
    lookup = path + "/" + n["operation"]
    assert (await c.get(lookup)).status_code == 404
    a, b = await asyncio.gather(*(c.post(path, json=n) for _ in range(2)))
    assert a.status_code == b.status_code == 200
    assert (await c.get(lookup)).json() == a.json() == b.json()
    assert (await c.get(INTERNAL + "/market/" + n["operation"])).status_code == 404
    assert (await c.post(path, json={**n, "title": "改过的名称"})).status_code == 409
    receipt = a.json()
    item = (await c.get(WEB, params={"q": "运单"})).json()["items"][0]
    assert item["id"] == receipt["holding_id"]
    assert "outputs" not in item and "inputs" not in item
    detail = WEB + "/" + item["id"]
    d = (await c.get(detail)).json()
    assert d["outputs"] == n["outputs"]
    assert d["eligibility"] == "unverified"
    assert d["sources"] == ["author"]
    assert not ({"subject", "proof", "author", "operation", "definition"} & d.keys())
    user.subject = "other"
    assert (await c.get(detail)).status_code == 404
    assert (await c.get(WEB)).json()["items"] == []


@pytest.mark.asyncio
async def test_same_version_separate_evidence_and_conflicting_digest(api):
    c, *_ = api
    n = notice(author="writer")
    path = INTERNAL + "/market"
    a = (await c.post(path, json=n)).json()
    b = (await c.post(path, json={**n, "operation": str(uuid4())})).json()
    assert a["holding_id"] == b["holding_id"] and a["origin_id"] != b["origin_id"]
    assert len((await c.get(WEB)).json()["items"]) == 1
    assert (
        await c.post(
            path, json={**n, "operation": str(uuid4()), "digest": "sha256:" + "e" * 64}
        )
    ).status_code == 409
    assert (await c.get(WEB + "/" + a["holding_id"])).status_code == 409
    assert (await c.get(WEB)).json()["items"][0]["conflict"] is True
    assert (await c.get(path + "/" + n["operation"])).json()["conflict"] is True


@pytest.mark.asyncio
async def test_filter_page_and_version_identity_are_personal(api):
    c, user, *_ = api
    method = str(uuid4())
    for version in [1, 2]:
        r = await c.post(
            INTERNAL + "/author", json=notice(version=version, method_id=method)
        )
        assert r.status_code == 200
    await c.post(
        INTERNAL + "/market", json=notice(title="工具 100%_总览", author="writer")
    )
    await c.post(INTERNAL + "/author", json=notice(kind="expert", title="核对签收方案"))
    params = {"kind": "tool", "limit": 1, "source": "author", "q": "分仓"}
    page = (await c.get(WEB, params=params)).json()
    assert page["total"] == 2 and page["items"][0]["version"] == 2
    more = dict(params, cursor=page["next_cursor"])
    assert (await c.get(WEB, params=more)).json()["items"][0]["version"] == 1
    assert (await c.get(WEB, params={**more, "q": "运单"})).status_code == 409
    assert (await c.get(WEB, params={"q": "%_"})).json()["total"] == 1
    assert (await c.get(WEB, params={"kind": "expert"})).json()["total"] == 1
    assert (await c.get(WEB, params={"method_id": method})).json()["total"] == 2
    exact = {"method_id": method, "version": 1}
    result = (await c.get(WEB, params=exact)).json()
    assert result["total"] == 1 and result["items"][0]["version"] == 1
    assert (await c.get(WEB, params={**more, "version": 2})).status_code == 409
    assert (await c.get(WEB, params={"version": 0})).status_code == 422
    assert (await c.get(WEB, params={**exact, "source": "market"})).json()["total"] == 0
    assert (await c.get(WEB, params={"source": "market"})).json()["total"] == 1
    assert (await c.get(WEB, params={"cursor": "bogus"})).status_code == 409
    user.subject = "nobody"
    assert (await c.get(WEB, params=more)).status_code == 409
    user.subject = "alice"
    await c.post(INTERNAL + "/author", json=notice())
    assert (await c.get(WEB, params=more)).status_code == 409


async def test_method_filters_do_not_ignore_classification_or_guess_missing_evidence(
    api,
):
    client, user, *_ = api
    async with client:
        item = await client.post(INTERNAL + "/author", json=notice())
        assert item.status_code == 200

        async def fetch(condition, revision=1):
            return await client.get(
                WEB,
                params={
                    "classification": json.dumps(
                        {"revision": revision, "choices": [condition]}
                    )
                },
            )

        bank = {"services": ["ind_0021"]}
        result = await fetch(bank)
        assert result.status_code == 200
        assert result.json()["total"] == 0
        assert result.json()["classification_pending"] == 1
        assert (await fetch({"unclassified": True})).json()["total"] == 0
        assert (await fetch({"industry": "ind_0021"})).status_code == 422
        assert (await fetch({"services": ["ind_9999"]})).status_code == 422
        assert (await fetch({"unknown": True})).status_code == 422
        assert (await fetch(bank, 2)).status_code == 409
        assert (
            await client.get(WEB, params={"specialty": "授信评估"})
        ).status_code == 422
        user.subject = "another"
        result = await fetch(bank)
        assert result.json()["total"] == result.json()["classification_pending"] == 0


async def test_method_tags_are_scoped_to_the_authors_origin_and_recovered_by_operation(
    api, db
):
    from sqlalchemy import text

    c, user, caller, _ = api
    n = notice()
    initial = (await c.post(INTERNAL + "/author", json=n)).json()
    victim = notice(method_id=n["method_id"], author=n["author"], subject="reader")
    market = (await c.post(INTERNAL + "/market", json=victim)).json()
    branches = "/api/web/v1/library/classification-branches"
    assert (await c.get(branches)).json() == {"revision": 1, "services": {}}
    detail = WEB + "/" + initial["holding_id"]
    path = INTERNAL + "/author/" + n["operation"] + "/classification"
    body = dict(
        operation=str(uuid4()),
        expected_revision=0,
        classification_revision=1,
        payload_sha256=initial["payload_sha256"],
        service_industries=["ind_0021"],
        specialties=[],
    )
    assert (await c.get(path)).json()["assignment"] is None
    assert (
        await c.get(path, params={"operation": body["operation"]})
    ).status_code == 404
    assert (
        await c.post(path.replace(n["operation"], victim["operation"]), json=body)
    ).status_code == 404
    caller.caller = "knowmart"
    assert (await c.post(path, json=body)).status_code == 403
    assert (await c.get(path)).status_code == 403
    caller.caller = "knowlab"
    for change, status in [
        (dict(expected_revision=1), 409),
        (dict(payload_sha256=market["payload_sha256"]), 409),
        (dict(specialties=["spc_1111"]), 422),
        (dict(service_industries=["ind_0021"] * 2), 422),
        (dict(industry="ind_0021"), 422),
        (dict(classification_revision=2), 409),
    ]:
        assert (await c.post(path, json={**body, **change})).status_code == status
    assert (await c.get(path)).json()["assignment"] is None
    a, b = await asyncio.gather(*(c.post(path, json=body) for _ in range(2)))
    assert a.status_code == b.status_code == 200, a.text
    original = a.json()
    assert original == b.json() and original["operation"] == body["operation"]
    assert (
        await c.post(path, json={**body, "service_industries": []})
    ).status_code == 409
    assert (await c.get(detail)).json()["classification"] == original["assignment"]
    assert (await c.get(branches)).json() == {
        "revision": 1,
        "services": {"ind_0021": []},
    }
    assert original["assignment"] == dict(
        revision=1,
        classification_revision=1,
        affiliations={"ind_0021": []},
        paths=["银行"],
    )

    def read(key):
        return {"classification": json.dumps({"revision": 1, "choices": [key]})}

    assert (await c.get(WEB, params=read({"services": ["ind_0021"]}))).json()[
        "total"
    ] == 1
    assert (await c.get(WEB, params=read({"services": ["ind_0022"]}))).json()[
        "total"
    ] == 0
    user.subject = "reader"
    assert (await c.get(branches)).json()["services"] == {}
    for key in ({"services": ["ind_0021"]}, {"unclassified": True}):
        page = (await c.get(WEB, params=read(key))).json()
        assert page["total"] == 0 and page["classification_pending"] == 1
    assert (await c.get(WEB + "/" + market["holding_id"])).json()[
        "classification"
    ] is None
    user.subject = "alice"
    results = await asyncio.gather(
        *(
            c.post(
                path,
                json={
                    **body,
                    "operation": str(uuid4()),
                    "expected_revision": 1,
                    "service_industries": [],
                },
            )
            for _ in range(2)
        )
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    assert (await c.get(path)).json()["assignment"]["revision"] == 2
    assert (await c.get(branches)).json()["services"] == {}
    assert (await c.get(WEB, params=read({"unclassified": True}))).json()["total"] == 1
    assert (
        await c.get(path, params={"operation": body["operation"]})
    ).json() == original
    assert (await c.post(path, json=body)).json() == original
    assert (await c.get(INTERNAL + "/author/" + n["operation"])).json() == initial
    async with db() as session:
        assert (
            await session.scalar(
                text("select count(*) from personal_method_classification")
            )
            == 2
        )
    await c.post(INTERNAL + "/author", json={**n, "digest": "sha256:" + "e" * 64})
    assert (await c.get(path)).status_code == 409
    assert (await c.post(path, json=body)).status_code == 409
    assert (await c.get(WEB)).json()["items"][0]["classification"] is None
