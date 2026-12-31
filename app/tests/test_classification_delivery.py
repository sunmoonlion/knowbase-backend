"""Publication and index progress belong to the authenticated consumer."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql

from app.infrastructure.security.relation_auth import require_classification_sync
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints import classification_sync
from app.interfaces.errors.exception_handlers import register_exception_handlers

BASE = "/api/internal/v2/user-data/classification"


@pytest.fixture
async def recipient(db):
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(classification_sync.router, prefix="/api")
    who = SimpleNamespace(caller="knowbench")

    async def session():
        async with db() as s:
            yield s

    app.dependency_overrides[get_db_session] = session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://127.0.0.1"
    ) as c:
        assert (await c.get(BASE)).status_code == 401
        app.dependency_overrides[require_classification_sync] = lambda: who
        yield c, who


async def test_read_and_confirm_progress(recipient, db):
    c, who = recipient
    assert (
        await c.get(BASE, headers={"host": "public.example.test"})
    ).status_code == 404
    data = (await c.get(BASE)).json()
    assert data["revision"] == 1 and data["sequence"] == 0 and data["definition"]
    assert "Wind" not in str(data)
    report = dict(
        sequence=1,
        revision=1,
        digest=data["digest"],
        applied=1,
        indexed=None,
        issue=None,
    )
    path = BASE + "/reports"
    for invalid in (
        dict(app="knowmart"),
        dict(sequence=True),
        dict(indexed=2),
        dict(unknown="private"),
    ):
        assert (await c.post(path, json={**report, **invalid})).status_code == 422
    assert (await c.post(path, json={**report, "digest": "f" * 64})).status_code == 409
    assert (await c.post(path, json=report)).status_code == 200
    instant = await sql(
        db, "SELECT checked_at FROM classification_notice WHERE app='knowbench'"
    )
    assert instant is not None
    assert (await c.post(path, json=report)).status_code == 200
    assert (
        await sql(
            db, "SELECT checked_at FROM classification_notice WHERE app='knowbench'"
        )
        == instant
    )
    assert (await c.post(path, json={**report, "indexed": 1})).status_code == 409
    assert (
        await c.post(path, json={**report, "sequence": 2, "indexed": 1})
    ).status_code == 200
    assert (await c.post(path, json=report)).status_code == 409
    assert (await c.post(path, json={**report, "sequence": 3})).status_code == 409
    state = (await c.get(BASE, params={"revision": 1})).json()
    assert (state["sequence"], state["applied"], state["indexed"]) == (2, 1, 1)
    who.caller = "knowfeed"
    assert (await c.get(BASE)).json()["sequence"] == 0
    who.caller = "knowservice"
    assert (await c.get(BASE)).status_code == 403
    assert (await c.post(path, json=report)).status_code == 403


async def test_missing_and_corrupted_releases_are_not_empty_lists(recipient, db):
    c, _ = recipient
    assert (await c.get(BASE, params={"revision": 2})).status_code == 503
    async with db() as s, s.begin():
        await s.execute(text("UPDATE classification_release SET digest=repeat('3',64)"))
    assert (await c.get(BASE)).status_code == 503
