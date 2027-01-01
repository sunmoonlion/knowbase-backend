"""目录只改变本人归属，验证多目录、逐项回执、跨人和并发冲突。"""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from intake_support import place_file
from test_durable_delivery_db import db as db
from test_user_data import CSV, Clock, MemoryObjects

from app.application.services.user_library_service import UserLibraryService
from app.infrastructure.repositories.user_library import SqlUserLibraryRepository
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.user_library_routes import get_user_library_service
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.http.middleware.auth import get_web_current_user
from app.interfaces.http.routes import router

F = "/api/web/v1/library/folders"
M = "/api/web/v1/library/materials"
pytestmark = pytest.mark.asyncio


@pytest.fixture
async def folders(db):
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router, prefix="/api")
    user = SimpleNamespace(subject="alice")
    lib = UserLibraryService(
        SqlUserLibraryRepository(lambda: db), MemoryObjects(), prefix="p", clock=Clock()
    )

    async def session():
        async with db() as s:
            yield s

    app.dependency_overrides.update(
        {
            get_db_session: session,
            get_web_current_user: lambda: user,
            get_user_library_service: lambda: lib,
        }
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        yield client, user, lib


async def prepare(c, action, **args):
    tree = await c.get(F)
    assert tree.status_code == 200, tree.text
    request = {"action": action, "revision": tree.json()["revision"], **args}
    result = await c.post(F + "/preview", json=request)
    assert result.status_code == 200, result.text
    return {
        "request": request,
        "preview_id": result.json()["preview_id"],
        "operation_id": str(uuid4()),
    }, result.json()


async def apply(c, action, **args):
    decision, _ = await prepare(c, action, **args)
    result = await c.post(F + "/decisions", json=decision)
    assert result.status_code == 200, result.text
    return result.json()


async def test_folders_remove_last_only_and_check_subtree_before_deleting(db, folders):
    c, user, lib = folders
    m, _ = await place_file(db, lib, "alice", "food.csv", CSV)
    targets = [{"material_id": m.id, "version_no": 1}]

    async def count(folder):
        return (await c.get(M, params={"folder": folder})).json()["total"]

    assert await count("unfiled") == 1
    a = (await apply(c, "create", name=" 甲 "))["selected"]
    child = (await apply(c, "create", name="季度", destination=a))["selected"]
    b = (await apply(c, "create", name="乙"))["selected"]
    assert await count(a) == 0
    await apply(c, "add", destination=child, targets=targets)
    assert await count(child) == 1 and await count("unfiled") == 0
    stale, preview = await prepare(c, "delete", folder=a)
    assert set(preview["subtree"]) == {a, child}
    assert (preview["affected"], preview["unfiled"]) == (1, 1)
    await apply(c, "add", destination=b, targets=targets)
    assert (await apply(c, "add", destination=b, targets=targets))["results"][0][
        "status"
    ] == "unchanged"
    assert (await c.post(F + "/decisions", json=stale)).status_code == 409
    assert await count(child) == 1 and await count(b) == 1
    decision, preview = await prepare(c, "delete", folder=a)
    assert (preview["affected"], preview["unfiled"]) == (1, 0)
    one, two = await asyncio.gather(
        *(c.post(F + "/decisions", json=decision) for _ in range(2))
    )
    assert one.status_code == two.status_code == 200 and one.json() == two.json()
    assert one.json()["selected"] is None
    receipt = F + "/decisions/" + decision["operation_id"]
    assert (await c.get(receipt)).json() == one.json()
    assert (
        await c.post(
            F + "/decisions", json={**stale, "operation_id": decision["operation_id"]}
        )
    ).status_code == 409
    assert (await c.get(M, params={"folder": child})).status_code == 404
    assert await count(b) == 1 and await count("unfiled") == 0
    user.subject = "bob"
    assert (await c.get(receipt)).status_code == 404
    assert (await c.get(F)).json()["items"] == []
    assert (await c.get(M, params={"folder": b})).status_code == 404
    assert (
        await c.post(
            F + "/preview",
            json={"action": "create", "revision": 0, "name": "丙", "destination": b},
        )
    ).status_code == 404
    user.subject = "alice"
    await apply(c, "remove", folder=b, targets=targets)
    assert await count("unfiled") == 1
    assert (await c.get(M + "/" + m.id + "/versions/1/content")).content == CSV


async def test_folders_reject_cycles_collisions_and_partial_move_keeps_other_paths(
    db,
    folders,
):
    c, user, lib = folders
    a = (await apply(c, "create", name="甲"))["selected"]
    b = (await apply(c, "create", name="乙", destination=a))["selected"]
    revision = (await c.get(F)).json()["revision"]

    async def preview(**args):
        return (
            await c.post(F + "/preview", json={"revision": revision, **args})
        ).status_code

    assert await preview(action="create", name="  ") == 422
    assert await preview(action="create", name=" 甲 ") == 409
    assert await preview(action="move", folder=a, destination=b) == 422
    assert await preview(action="move", folder=b, destination=b) == 422
    assert (
        await preview(
            action="transfer",
            destination=b,
            targets=[{"material_id": str(uuid4()), "version_no": 1}],
        )
        == 422
    )
    await apply(c, "rename", folder=b, name="月报")
    await apply(c, "move", folder=b)
    assert {
        i["name"] for i in (await c.get(F)).json()["items"] if i["parent"] is None
    } == {"甲", "月报"}
    m, _ = await place_file(db, lib, "alice", "annual.csv", CSV)
    other, _ = await place_file(db, lib, "alice", "quarter.csv", CSV)
    private, _ = await place_file(db, lib, "bob", "bob.csv", CSV)
    targets = [{"material_id": i.id, "version_no": 1} for i in [m, other, private]]
    await apply(c, "add", destination=a, targets=targets[:1])
    await apply(c, "add", destination=b, targets=targets[:1])
    moved = await apply(c, "transfer", folder=a, destination=b, targets=targets)
    assert [r["status"] for r in moved["results"]] == [
        "changed",
        "missing_source",
        "unavailable",
    ]
    assert (await c.get(M, params={"folder": a})).json()["total"] == 0
    assert (await c.get(M, params={"folder": b})).json()["total"] == 1
    assert (await c.get(M)).json()["total"] == 2


async def test_folders_competing_changes_and_revocation_after_preview(db, folders):
    c, user, lib = folders
    m, _ = await place_file(
        db, lib, "seller", "sample.csv", CSV, license_="sale", attest=True
    )
    await lib.purchase("seller", m.id, "alice", "deal")
    a = (await apply(c, "create", name="个人"))["selected"]
    request, _ = await prepare(
        c, "add", destination=a, targets=[{"material_id": m.id, "version_no": 1}]
    )
    await lib.revoke_purchase("seller", m.id, "alice", "deal")
    assert (await c.post(F + "/decisions", json=request)).status_code == 409
    assert (await c.get(M, params={"folder": a})).json()["total"] == 0
    x, _ = await prepare(c, "rename", folder=a, name="甲")
    y, _ = await prepare(c, "rename", folder=a, name="乙")
    replies = await asyncio.gather(
        *(c.post(F + "/decisions", json=req) for req in [x, y])
    )
    assert sorted(r.status_code for r in replies) == [200, 409]


async def test_delete_preview_counts_only_currently_visible_unfiled_and_rechecks_them(
    db,
    folders,
):
    c, user, lib = folders
    user.subject = "bob"
    folder = (await apply(c, "create", name="本月"))["selected"]
    items = []
    for ref in ("one", "two"):
        m, _ = await place_file(
            db, lib, "alice", ref + ".csv", CSV, license_="sale", attest=True
        )
        await lib.purchase("alice", m.id, "bob", ref)
        items.append(m.id)
    await apply(
        c,
        "add",
        destination=folder,
        targets=[{"material_id": i, "version_no": 1} for i in items],
    )
    a, b = items
    await lib.purchase("alice", b, "bob", "second-basis")
    await lib.revoke_purchase("alice", a, "bob", "one")
    assert (await c.get(M, params={"folder": folder})).json()["total"] == 1
    decision, impact = await prepare(c, "delete", folder=folder)
    # 两条目录关系都要清除，只有仍能查看的一份会进入未归档。
    assert (impact["affected"], impact["unfiled"]) == (2, 1)
    await lib.revoke_purchase("alice", b, "bob", "second-basis")
    _, still_held = await prepare(c, "delete", folder=folder)
    assert still_held == impact
    await lib.purchase("alice", a, "bob", "three")
    await lib.revoke_purchase("alice", b, "bob", "two")
    assert (await c.post(F + "/decisions", json=decision)).status_code == 409
    await apply(c, "delete", folder=folder)
    rows = (await c.get(M, params={"folder": "unfiled"})).json()["items"]
    assert [row["material"]["material_id"] for row in rows] == [a]
