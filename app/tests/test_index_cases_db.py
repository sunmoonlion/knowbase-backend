"""Cross-device index decisions use an assigned case and a single receipt."""

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from disposal_support import restrict
from fastapi import FastAPI, Request
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_knowledge_delivery_db import Provider, configure, message, submit
from test_origin_review_db import assigned
from test_user_runs_db import world as world

from app.application.ports.knowledge_provider import ProviderOutcomeUnknown
from app.infrastructure.messaging.delivery_handlers import get_delivery_handlers
from app.infrastructure.messaging.durable_tasks import DurableTasks
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_library_routes import get_user_library_service
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.http.middleware.auth import require_knowbase_admin
from app.interfaces.http.routes import router


@asynccontextmanager
async def browser(db, actor, *, qualifications=(), library=None):
    app = FastAPI()
    app.include_router(router, prefix="/api")
    register_exception_handlers(app)

    async def session():
        async with db() as s:
            yield s

    app.dependency_overrides[get_db_session] = session

    def principal(request: Request):
        request.state.qualifications = frozenset(qualifications)
        return actor

    app.dependency_overrides[require_knowbase_admin] = principal
    if library is not None:
        app.dependency_overrides[get_user_library_service] = lambda: library
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://knowbase/api/knowledge/"
    ) as client:
        yield client


async def pending(db, monkeypatch, *, unknown=False):
    fake = Provider("upload" if unknown else None)
    configure(monkeypatch, fake)
    if not unknown:
        fake.datasets = []
    job = await submit(db)
    runner = DurableTasks(db, handlers=get_delivery_handlers())
    mid = await message(db)
    if unknown:
        with pytest.raises(ProviderOutcomeUnknown):
            await runner.consume(mid)
    else:
        assert await runner.consume(mid)
    state = "reconciliation_required" if unknown else "external_api_error"
    case, actor = await assigned(db, monkeypatch, state)
    async with browser(db, actor) as client:
        response = await client.get("reading-indexes", params={"case": str(case)})
        assert response.status_code == 200, response.text
        [row] = response.json()["items"]
        assert row["job"] == str(job) and row["rule"] and row["version"] == 1
        assert row["purpose"] == "evidence" and row["status"] == state
        assert row["action"] == ("verify" if unknown else "retry")
        assert row["mine"] and not row["available"]
        assert "durable knowledge" not in response.text
    request = {k: row[k] for k in ("revision", "job", "action", "snapshot")}
    request.update(operation=str(uuid4()), reason="核对这份正文的原索引")
    return fake, runner, actor, request, f"index-cases/{case}"


@pytest.mark.parametrize("same", [True, False])
async def test_claimed_failure_one_dispatch_and_original_receipt(db, monkeypatch, same):
    fake, worker, actor, request, path = await pending(db, monkeypatch)
    other = request if same else {**request, "operation": str(uuid4())}
    fake.datasets = [{"id": "dataset-1", "name": "market-news"}]
    async with browser(db, actor) as client:
        one, two = await asyncio.gather(
            client.post(path, json=request), client.post(path, json=other)
        )
        assert sorted([one.status_code, two.status_code]) == (
            [200, 200] if same else [200, 404]
        )
        receipt = (one if one.is_success else two).json()
        if same:
            assert one.json() == two.json()
        assert receipt["generation"] == 1
        assert (
            await client.post(path, json={**request, "force": True})
        ).status_code == 422
        changed = {**request, "operation": receipt["operation"], "reason": "other"}
        assert (await client.post(path, json=changed)).status_code == 409
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 2
    assert await sql(db, "SELECT count(index_receipt) FROM data_case_event") == 1
    new = await sql(
        db, "SELECT id FROM outbox_message WHERE payload->>'generation'='1'"
    )
    assert new
    assert await worker.consume(new)
    assert fake.uploads == fake.parses == 1
    async with browser(db, actor) as mobile:
        reply = await mobile.get("index-receipts/" + receipt["operation"])
        assert reply.json() == receipt
        [row] = (
            await mobile.get("reading-indexes", params={"job": request["job"]})
        ).json()["items"]
        assert row["available"] and not row["action"] and not row["case"]
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 2


@pytest.mark.parametrize(
    "change", ["epoch", "actor", "snapshot", "job", "source", "revision"]
)
async def test_changed_case_never_enqueues_or_writes(db, monkeypatch, world, change):
    fake, _, actor, request, path = await pending(db, monkeypatch)
    if change == "epoch":
        await sql(db, "UPDATE auth_user SET roles='[]'")
        await sql(db, """UPDATE auth_user SET roles='["knowbase.intake"]'""")
        assert (
            await sql(db, "SELECT session_epoch FROM auth_user") != actor.session_epoch
        )
    if change == "actor":
        actor = actor.model_copy(update={"actor_id": uuid4()})
    if change == "source":
        item = await sql(db, "SELECT id FROM user_data_item")
        await restrict(db, world.lib, item)
    if change == "job":
        request["job"] = str(uuid4())
    if change == "snapshot":
        request["snapshot"] = "f" * 64
    if change == "revision":
        request["revision"] += 1
    async with browser(db, actor) as client:
        assert (await client.post(path, json=request)).status_code in {404, 409}
        assert (
            await client.get("index-receipts/" + request["operation"])
        ).status_code == 404
    assert fake.uploads == fake.parses == 0
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 1
    assert await sql(db, "SELECT count(index_receipt) FROM data_case_event") == 0
    assert (
        await sql(
            db,
            "SELECT count(*) FROM data_case WHERE closed_at IS NULL "
            "AND duty='knowbase.intake'",
        )
        == 1
    )
    assert await sql(
        db,
        "SELECT count(*) FROM data_case WHERE closed_at IS NULL "
        "AND duty='knowbase.restore_data'",
    ) == int(change == "source")


async def test_unknown_cannot_resend_and_only_original_is_checked(db, monkeypatch):
    fake, worker, actor, request, path = await pending(db, monkeypatch, unknown=True)
    fake.hide_upload = True
    async with browser(db, actor) as client:
        assert (
            await client.post(path, json={**request, "action": "retry"})
        ).status_code == 409
        assert await sql(db, "SELECT count(*) FROM outbox_message") == 1
        reply = await client.post(path, json=request)
        assert reply.status_code == 200, reply.text
        assert reply.json()["generation"] == 0
    original = await sql(db, "SELECT id FROM outbox_message WHERE payload->>'step'='0'")
    lookup = await sql(db, "SELECT id FROM outbox_message WHERE payload->>'step'='1'")
    assert original and lookup
    assert await worker.consume(original)
    with pytest.raises(ProviderOutcomeUnknown):
        await worker.consume(lookup)
    assert fake.uploads == 1 and fake.parses == 0
    assert (
        await sql(
            db,
            "SELECT count(indexed_document) FROM knowledge_ingestion_job",
        )
        == 0
    )
    fake.hide_upload = False
    assert await worker.consume(lookup)
    assert fake.uploads == fake.parses == 1
    assert (
        await sql(
            db,
            "SELECT count(indexed_document) FROM knowledge_ingestion_job",
        )
        == 1
    )
