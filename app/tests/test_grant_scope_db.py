"""One signed run can cover two versions. Only the selected item may be withdrawn."""

import asyncio
from uuid import uuid4

import pytest
from display_support import set_display
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_user_library_http import BASE
from test_user_library_http import api as api
from web_transfer import upload_entry

from app.domain.user_data import Owner

pytestmark = pytest.mark.asyncio


async def assigned(api):
    client, state = api
    items = []
    for n in (1, 2):
        data = await upload_entry(
            client, f"report-{n}.txt", data=f"report {n}".encode()
        )
        key = data["material"]["material_id"]
        await set_display(state["library"], "alice", key, "knowbench")
        items.append(
            dict(
                material_id=key,
                version_no=1,
                sha256=data["version"]["sha256"],
                basis="display",
                basis_ref="app:knowbench",
            )
        )
    request = dict(process="delegation", ref=f"knowbench:run:{uuid4()}", items=items)
    created = await client.post(BASE + "/run-grants", json=request)
    assert created.status_code == 201, created.text
    state["service"] = "knowbench"
    root = BASE + "/run-grants/" + created.json()["grant_id"]
    return root, [root + "/materials/" + item["material_id"] for item in items]


async def test_bare_revoke_cannot_withdraw_a_whole_run(api, db):
    client, _ = api
    root, paths = await assigned(api)
    assert (await client.delete(root)).status_code == 405
    assert not await sql(
        db, "SELECT count(*) FROM user_data_run_grant WHERE revoked_at IS NOT NULL"
    )
    for path in paths:
        assert (await client.get(path + "/content?version_no=1")).status_code == 200


async def test_preview_requires_an_exact_item_and_owner(api):
    client, state = api
    root, (a, b) = await assigned(api)
    path = a + "/versions/1/use"
    response = await client.get(path)
    assert response.status_code == 200, response.text
    assert response.json()["other_items"] == 1
    assert (await client.get(a + "/versions/2/use")).status_code == 404
    for owner in (Owner("bob", "knowbench"), Owner("alice", "knowlab")):
        state["owner"] = owner
        assert (await client.get(path)).status_code == 404


async def test_knowlab_returns_only_service_grants(db):
    from test_user_runs_db import World, item, refused

    world = World(db)
    subject = "knowlab"
    material, version = await world.upload(subject)
    await set_display(world.lib, subject, material.id, "knowlab")
    items = [item(version, "display", "app:knowlab")]
    personal = await world.runs.grant_by_user(
        subject, "knowlab", "incubation", "draft:1", items
    )
    trial = await world.runs.grant_by_service(
        "knowlab", "test", subject, "trial:1", items
    )
    await refused(
        world.runs.revoke_by_service("knowlab", personal.id), 404, "grant_not_found"
    )
    await world.runs.revoke_by_service("knowlab", trial.id)
    rows = "select process from user_data_run_grant where revoked_at is"
    assert await sql(db, rows + " not null") == "test"
    assert await sql(db, rows + " null") == "incubation"
    assert not await sql(db, "select count(*) from user_data_read")


def decision(view):
    return dict(
        operation_id=str(uuid4()),
        revision=view["revision"],
        preview_id=view["preview_id"],
    )


async def test_recheck_delivery_and_withdraw_only_one_version(api, db):
    client, state = api
    root, (a, b) = await assigned(api)
    path = a + "/versions/1/use"
    first = (await client.get(path)).json()
    assert (await client.get(a + "/content?version_no=1")).status_code == 200
    endpoint = path + "/withdraw"
    assert (await client.post(endpoint, json=decision(first))).status_code == 409
    active = (await client.get(path)).json()
    assert (active["released"], active["in_flight"]) == (1, 0)
    data = decision(active)
    assert (await client.post(endpoint, json={**data, "all": True})).status_code == 422
    assert (await client.post(endpoint + "?version_no=2", json=data)).status_code == 422
    assert (await client.get(a + "/versions/2147483648/use")).status_code == 422
    state["owner"] = Owner("bob", "knowbench")
    assert (await client.post(endpoint, json=data)).status_code == 404
    state["owner"] = Owner("alice", "knowbench")
    results = await asyncio.gather(
        *(client.post(endpoint, json=data) for _ in range(2))
    )
    assert all(res.status_code == 200 for res in results), [res.text for res in results]
    result = results[0].json()
    assert result == results[1].json() == (await client.get(path)).json()
    assert (
        result["withdrawal_id"] == data["operation_id"] and result["state"] == "revoked"
    )
    assert (await client.post(endpoint, json=dict(data, revision=2))).status_code == 409
    assert (await client.get(a + "/content?version_no=1")).status_code == 404
    assert (await client.get(b + "/content?version_no=1")).content == b"report 2"
    remaining = (await client.get(root)).json()
    for key in ("items", "pins"):
        assert [r["material_id"] for r in remaining[key]] == [b.split("/")[-1]]
    other = b + "/versions/1/use"
    second = (await client.get(other)).json()
    assert second["other_items"] == 0 and second["released"] == 1
    reused = dict(decision(second), operation_id=data["operation_id"])
    assert (await client.post(other + "/withdraw", json=reused)).status_code == 409
    assert (
        await sql(
            db,
            "SELECT count(*) FROM user_data_run_grant_item "
            "WHERE withdrawal_id IS NOT NULL",
        )
        == 1
    )
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 2
    assert not await sql(
        db, "SELECT count(*) FROM outbox_message WHERE topic like '%withdraw%'"
    )


async def test_inflight_cannot_be_delivered_after_item_withdrawal(api, db, monkeypatch):
    client, state = api
    _, (a, b) = await assigned(api)
    fetched, finish = asyncio.Event(), asyncio.Event()
    original = state["runs"]._fetch

    async def slow(key, sha):
        data = await original(key, sha)
        fetched.set()
        await asyncio.wait_for(finish.wait(), 10)
        return data

    path = a + "/versions/1/use"
    before = (await client.get(path)).json()
    monkeypatch.setattr(state["runs"], "_fetch", slow)
    pending = asyncio.create_task(client.get(a + "/content?version_no=1"))
    try:
        await asyncio.wait_for(fetched.wait(), 10)
        during = (await client.get(path)).json()
        assert during["in_flight"] == 1 and during["released"] == 0
        assert (await client.get(b + "/versions/1/use")).json()["in_flight"] == 0
        assert (
            await client.post(path + "/withdraw", json=decision(before))
        ).status_code == 409
        result = await client.post(path + "/withdraw", json=decision(during))
        assert result.status_code == 200, result.text
    finally:
        finish.set()
    denied = await pending
    assert denied.status_code == 403 and b"report 1" not in denied.content
    assert await sql(db, "SELECT released FROM user_data_run_access") is False
    assert not await sql(db, "SELECT count(*) FROM user_data_read")
    assert (await client.get(path)).json() == result.json()


async def test_session_may_not_reissue_a_withdrawn_grant_from_display(db):
    from display_support import withdraw_input
    from test_user_runs_db import World, refused

    world = World(db)
    material, version = await world.upload("alice")
    await set_display(world.lib, "alice", material.id, "knowbench")
    session = await world.runs.register_session("alice", "knowbench")
    args = ("alice", "knowbench", session.id, material.id)
    grant, _, _ = await world.runs.session_read(*args)
    await withdraw_input(world.runs, "alice", grant)
    await refused(world.runs.session_read(*args), 403, "grant_required")
    assert await sql(db, "SELECT count(*) FROM user_data_run_grant") == 1
    assert not await sql(db, "SELECT count(*) FROM user_data_read")
    from test_user_runs_db import item

    renewed = await world.runs.grant_by_user(
        "alice",
        "knowbench",
        "session",
        session.id,
        [item(version, "display", "app:knowbench")],
    )
    active, _, _ = await world.runs.session_read(*args)
    assert active.id == renewed.id and active.id != grant.id


async def test_no_implicit_version_switch_after_a_partial_withdrawal(db):
    from intake_support import place_file
    from test_user_runs_db import World, item, refused

    from app.domain.run_consent import ReadWithdrawal, RunTarget

    world = World(db)
    material, v1 = await world.upload("alice")
    _, v2 = await place_file(
        world.db, world.lib, "alice", None, b"a,b\n1,2", base=(material.id, 1)
    )
    for n in (1, 2):
        await set_display(world.lib, "alice", material.id, "knowbench", version_no=n)
    grant = await world.runs.grant_by_user(
        "alice",
        "knowbench",
        "delegation",
        "task-1",
        [item(v, "display", "app:knowbench") for v in (v1, v2)],
    )
    args = ("knowbench", "app", grant.id, material.id)
    await refused(world.runs.read(*args, None, "content"), 422, "version_required")
    owner = Owner("alice", "knowbench")
    target = RunTarget(grant_id=grant.id, material_id=material.id, version_no=1)
    before = await world.runs.run_use(owner, target)
    await world.runs.run_use(
        owner, target, ReadWithdrawal(**decision(before.model_dump()))
    )
    await refused(world.runs.read(*args, None, "content"), 422, "version_required")
    assert (await world.runs.read(*args, 2, "content")).content == b"a,b\n1,2"
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 1
