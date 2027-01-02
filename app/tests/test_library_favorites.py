"""Check the real market/owner boundary and the independent task reference."""

import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from intake_support import place_file
from sqlalchemy import func, select, update
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_public_originals_db import World, ask
from test_user_data import CSV

from app.domain.public_access import PublicGate
from app.domain.user_data import Owner
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.models.user_data import (
    UserDataHolding,
    UserDataItem,
    UserDataRead,
)
from app.infrastructure.security.user_token import require_user_owner
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.library_favorites import _private
from app.interfaces.endpoints.user_library_routes import get_user_library_service
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.http.middleware.auth import get_web_current_user
from app.interfaces.http.routes import router

INTERNAL = "/api/internal/v2/user-data/"
PUBLIC = INTERNAL + "public-cards"
SAVE = INTERNAL + "favorites"
WEB = "/api/web/v1/library/"
MINE = WEB + "favorites"
REMOVE = MINE + "/remove"


@pytest.fixture
async def setup(db):
    world = World(db, gate=PublicGate())
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router, prefix="/api")
    actor = SimpleNamespace(subject="alice", app="knowmart")

    async def session():
        async with db() as s:
            yield s

    app.dependency_overrides.update(
        {
            get_db_session: session,
            get_web_current_user: lambda: actor,
            get_user_library_service: lambda: world.lib,
            require_user_owner: lambda: Owner(subject=actor.subject, app=actor.app),
        }
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        yield client, actor, world, app


def decision(key: str, revision: int = 0, version: int = 1) -> dict[str, str | int]:
    return dict(
        operation=str(uuid4()), material_id=key, version_no=version, revision=revision
    )


async def test_market_cannot_confer_access_or_break_existing_task(setup, db):
    c, actor, w, _ = setup
    m, v, _ = await w.deliver()
    private, _ = await place_file(db, w.lib, "alice", m.name, CSV)
    assert (await c.post(SAVE, json=decision(private.id))).status_code == 404
    assert (await c.get(PUBLIC, params={"q": "%"})).json()["items"] == []
    cards = await c.get(PUBLIC)
    assert "no-store" in cards.headers["cache-control"]
    assert cards.json()["items"] == [
        dict(
            material_id=m.id,
            name=m.name,
            version_no=1,
            channel="cninfo",
            revision=0,
            saved=False,
        )
    ]
    grant = await w.runs.grant_by_user(
        "alice", "knowbench", "delegation", "t", ask(v, "public", PUBLIC_OWNER)
    )
    own = decision(m.id)
    first, again = await asyncio.gather(c.post(SAVE, json=own), c.post(SAVE, json=own))
    assert first.status_code == again.status_code == 200
    assert first.json() == again.json() == dict(own, saved=True, revision=1)
    assert (await c.post(SAVE, json=decision(m.id))).status_code == 409
    assert (await c.post(SAVE, json=dict(own, version_no=2))).status_code == 409
    assert (await c.post(SAVE, json=dict(own, subject="bob"))).status_code == 422
    url = "/" + str(own["operation"])
    assert (await c.get(MINE + url)).json() == first.json()
    assert (await c.get(SAVE + url)).json() == first.json()
    actor.subject = "bob"
    assert not (await c.get(PUBLIC)).json()["items"][0]["saved"]
    assert (await c.get(MINE)).json()["items"] == []
    assert (await c.get(MINE + url)).status_code == 404
    assert (await c.get(SAVE + url)).status_code == 404
    actor.app = "knowlab"
    assert (await c.get(PUBLIC)).status_code == 403
    assert (await c.post(SAVE, json=own)).status_code == 403
    actor.subject = "alice"
    remove = decision(m.id, 1)
    result = await c.post(REMOVE, json=remove)
    assert result.json() == dict(remove, saved=False, revision=2)
    assert (await c.get(MINE)).json()["items"] == []
    assert (await c.post(REMOVE, json=remove)).json() == result.json()
    assert (await c.get(MINE + url)).json() == first.json()
    got = await w.runs.read("knowbench", "r", grant.id, m.id, None, "content")
    assert got.content == CSV
    async with db() as s:
        assert (
            await s.scalars(
                select(UserDataHolding.subject).filter_by(item_id=UUID(m.id))
            )
        ).all() == [PUBLIC_OWNER]


async def test_correction_and_withdrawal_recheck_each_basis(setup, db):
    c, actor, w, app = setup
    m, _, _ = await w.deliver(references=[("alice", "first")])
    request = decision(m.id)
    assert (await c.post(SAVE, json=request)).status_code == 200
    await w.deliver(content=CSV + b"2,3\n", revision=2, references=[("alice", "other")])
    assert (await c.get(PUBLIC)).json()["items"][0]["version_no"] == 2
    pinned = (await c.get(MINE)).json()["items"][0]
    assert (
        pinned["public"]
        and pinned["version_no"] == 1
        and [(x["version_no"], x["basis"]) for x in pinned["sources"]]
        == [(2, "reference"), (1, "reference")]
    )
    url = WEB + "public-originals/" + m.id + "/1"
    read = await c.get(url)
    assert read.content == CSV and "no-store" in read.headers["cache-control"]
    actor.subject = "bob"
    assert (await c.post(SAVE, json=decision(m.id))).status_code == 404
    assert (await c.post(SAVE, json=decision(m.id, version=2))).status_code == 200
    app.dependency_overrides[_private] = lambda: PublicGate(enabled=False)
    assert (await c.get(MINE)).json()["items"] == []
    assert (await c.get(PUBLIC)).json()["items"] == []
    assert (await c.get(url)).status_code == 404
    actor.subject = "alice"
    assert (await c.get(MINE)).json()["items"] == [dict(pinned, public=False)]
    app.dependency_overrides.pop(_private)
    async with db() as s:
        await s.execute(
            update(UserDataItem)
            .where(UserDataItem.id == UUID(m.id))
            .values(disabled_at=func.now())
        )
        await s.commit()
        assert (
            await s.scalar(
                select(func.count()).select_from(UserDataRead).filter_by(reader="alice")
            )
            == 1
        )
    assert (await c.get(MINE)).json()["items"] == []
    assert (await c.get(url)).status_code == 404
    assert (await c.post(SAVE, json=request)).json()["revision"] == 1
    assert (await c.post(REMOVE, json=decision(m.id, 1))).status_code == 200


async def test_public_withdrawal_during_download_prevents_release(
    setup, db, monkeypatch
):
    c, _, w, _ = setup
    m, _, _ = await w.deliver()
    get = w.lib.verified_blob

    async def withdraw(version):
        data = await get(version)
        async with db() as s:
            await s.execute(
                update(UserDataHolding)
                .filter_by(item_id=UUID(m.id), subject=PUBLIC_OWNER)
                .values(ended_at=func.now())
            )
            await s.commit()
        return data

    monkeypatch.setattr(w.lib, "verified_blob", withdraw)
    r = await c.get(WEB + "public-originals/" + m.id + "/1")
    assert r.status_code == 404 and CSV not in r.content
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(UserDataRead)) == 0


async def independent_public_basis(db):
    await sql(
        db,
        """
        INSERT INTO user_data_holding(id,subject,item_id,basis,license,ref,created_at)
        SELECT :id,subject,item_id,basis,license,'independent',now()
        FROM user_data_holding WHERE subject='public:disclosure'
    """,
        id=uuid4(),
    )


async def test_two_independent_public_sources_count_once(setup, db):
    c, _, world, _ = setup
    material, _, _ = await world.deliver()
    await independent_public_basis(db)
    assert len((await c.get(PUBLIC)).json()["items"]) == 1
    assert (await c.post(SAVE, json=decision(material.id))).status_code == 200
    assert len((await c.get(MINE)).json()["items"]) == 1
