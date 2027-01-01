"""A private supply copy has its own disposition and its own evidence."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from disposal_support import request_clear
from original_sample import private_origin
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import INTERNAL, WEB
from test_library_web_http import api as api
from test_user_runs_db import world as world

from app.infrastructure.repositories.clearance_steps import advance

pytestmark = pytest.mark.asyncio


async def collected(world, db):
    proof = private_origin()
    [delivery] = await world.lib.deliver_collected(
        "knowfeed",
        "test",
        "id",
        "sample.pdf",
        b"%PDF-1.7\ncollected",
        [{"subject": "alice", "item_ref": "confirmed:item-1"}],
        origin=proof,
    )
    material = SimpleNamespace(id=UUID(str(delivery["material_id"])))
    order = await request_clear(db, world, material)
    assert order.state == "clearing"
    return order, proof


async def test_no_irreversible_step_before_the_supply_check(world, db):
    await collected(world, db)
    assert await advance(db, world.objects, world.lib.now()) == 0


@pytest.mark.parametrize("result", ["cleared", "retained", "stopped"])
async def test_only_knowfeed_can_confirm_one_delivery_and_no_late_restart(
    world, db, api, result
):
    order, proof = await collected(world, db)
    client, identity, _ = api
    path = INTERNAL + "/supply-checks"
    identity["service"] = "knowbench"
    assert (await client.get(path)).status_code == 403
    identity["service"] = "knowfeed"
    response = await client.get(path)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    [check] = response.json()
    op = check["operation"]
    assert (
        str(order.record) == check["record"] and str(proof.handoff) == check["handoff"]
    )
    assert (
        check["revision"] == order.revision
        and check["origin_revision"] == check["handoff"]
    )
    assert (await client.get(path, params={"after": op})).json() == []
    url = path + "/" + op
    assert (await client.get(url)).json() is None
    keep = result == "retained"
    now = world.lib.now()
    data = dict(
        check=check,
        delivery=str(uuid4()),
        generation=str(uuid4()),
        observed=now.isoformat(),
        state="retained" if keep else "cleared",
        retirement=None if keep else str(uuid4()),
        keep_until=(now + timedelta(days=29)).isoformat() if keep else None,
    )
    identity["service"] = "knowbench"
    assert (await client.post(url, json=data)).status_code == 403
    assert (await client.get(url)).status_code == 403
    identity["service"] = "knowfeed"
    for change in [
        {"revision": 77},
        {"owner": "bob"},
        {"version_no": 2},
        {"digest": "a" * 64},
        {"handoff": str(uuid4())},
    ]:
        assert (
            await client.post(url, json=dict(data, check=check | change))
        ).status_code == 409
    assert (await client.post(url, json=data | {"erase": True})).status_code == 422
    assert (
        await client.post(
            url, json=data | {"observed": (now - timedelta(hours=2)).isoformat()}
        )
    ).status_code == 422
    assert await advance(db, world.objects, now) == 0
    link = f"{WEB}/recycle/{order.record}"
    if result == "stopped":
        stopped = await client.post(
            link,
            json=dict(action="stop", revision=order.revision, operation=str(uuid4())),
        )
        assert stopped.status_code == 200, stopped.text
        assert (await client.post(url, json=data)).status_code == 409
        assert (await client.get(url)).status_code == 409
        assert await advance(db, world.objects, now) == 0
        return
    responses = await asyncio.gather(*(client.post(url, json=data) for _ in range(2)))
    assert all(r.status_code == 200 for r in responses), responses[0].text
    original = (await client.get(url)).json()
    assert original == responses[0].json() == responses[1].json()
    assert (
        await client.post(url, json=data | {"generation": str(uuid4())})
    ).status_code == 409
    assert (await client.get(path)).json() == []
    assert await advance(db, world.objects, now) == 7
    assert (await client.get(url)).json() == original
    detail = (await client.get(link)).json()
    assert detail["state"] == result, detail
    step = next(s for s in detail["steps"] if s["operation"] == op)
    assert step["state"] == result and bool(step["keep_until"]) == keep
    assert all(
        str(v) not in str(detail)
        for v in (
            data["delivery"],
            data["generation"],
            check["digest"],
            check["handoff"],
        )
    )
    assert (
        await sql(
            db,
            "SELECT count(*) FROM disposal_step_event WHERE operation=:op",
            op=UUID(op),
        )
        == 1
    )
