"""每份展示和对应的批次结果一起落库，查原号不重新办理。"""

import asyncio
from uuid import uuid4

import pytest
from display_support import set_display
from disposal_support import remove_from_web
from intake_support import place_file
from test_durable_delivery_db import db as db
from test_library_web_http import WEB
from test_library_web_http import api as api
from test_user_data import CSV

from app.infrastructure.repositories import display

URL = WEB + "/display/decisions"


async def prepare(client, services):
    materials = [
        (await place_file(services.db, services.library, "alice", f"{index}.csv", CSV))[
            0
        ]
        for index in range(3)
    ]
    request = dict(
        app="knowbench",
        visible=True,
        targets=[dict(material_id=str(m.id), version_no=1) for m in materials],
    )
    response = await client.post(WEB + "/display/preview", json=request)
    assert response.status_code == 200
    preview = response.json()
    return materials, dict(
        request=request,
        operation_id=str(uuid4()),
        checks=preview["checks"],
        preview_id=preview["preview_id"],
    )


async def test_revoked_item_does_not_block_siblings(api):
    client, state, s = api
    async with client:
        (a, b, c), action = await prepare(client, s)
        await remove_from_web(client, b.id)
        confirmed = await client.post(URL, json=action)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["outcomes"] == ["changed", "unavailable", "changed"]
        assert [len(await s.library.uses("alice", m.id)) for m in (a, c)] == [1, 1]
        assert (await client.post(URL, json=action)).json() == confirmed.json()
        assert (
            await client.get(f"{URL}/{action['operation_id']}")
        ).json() == confirmed.json()

        repeated = await client.post(WEB + "/display/preview", json=action["request"])
        assert [r["state"] for r in repeated.json()["checks"]] == [
            "unchanged",
            "unavailable",
            "unchanged",
        ]
        assert repeated.json()["checks"][1]["revision"] is None
        assert (
            await client.post(URL, json=action | {"checks": repeated.json()["checks"]})
        ).status_code == 409
        assert (await client.post(URL, json=action | {"checks": []})).status_code == 422


async def test_interrupt_after_write_does_not_publish_uncommitted_row(api, monkeypatch):
    client, state, s = api
    async with client:
        (a, b, c), action = await prepare(client, s)
        lookup = f"{URL}/{action['operation_id']}"
        resume = lookup + "/continue"
        original = display._apply

        async def interrupted(session, subject, action, index, at):
            result = await original(session, subject, action, index, at)
            if index == 1:
                await session.flush()
                raise RuntimeError("test interrupt")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(display, "_apply", interrupted)
            with pytest.raises(RuntimeError, match="test interrupt"):
                await client.post(URL, json=action)
        partial = (await client.get(lookup)).json()
        assert partial["outcomes"] == ["changed", "pending", "pending"]
        assert (await client.post(URL, json=action)).json() == partial
        assert [len(await s.library.uses("alice", m.id)) for m in (a, b, c)] == [
            1,
            0,
            0,
        ]
        state["user"] = "bob"
        assert (await client.get(lookup)).status_code == 404
        assert (await client.post(resume)).status_code == 404
        state["user"] = "alice"
        await set_display(s.library, "alice", a.id, "knowbench", False)
        await set_display(s.library, "alice", b.id, "knowbench")
        await set_display(s.library, "alice", b.id, "knowbench", False)
        responses = await asyncio.gather(client.post(resume), client.post(resume))
        done = (await client.get(lookup)).json()
        assert all(r.json() == done for r in responses)
        assert done["outcomes"] == ["changed", "review", "changed"]
        assert [len(await s.library.uses("alice", m.id)) for m in (a, b, c)] == [
            0,
            0,
            1,
        ]


async def test_stop_display_only_changes_previewed_versions(api):
    client, _, s = api
    async with client:
        (a, b, c), action = await prepare(client, s)
        await set_display(s.library, "alice", b.id, "knowbench")
        receipt = await client.post(URL, json=action)
        assert receipt.json()["outcomes"] == ["changed", "review", "changed"]
        await set_display(s.library, "alice", c.id, "knowbench", False)
        request = receipt.json()["request"] | {"visible": False}
        preview = (await client.post(WEB + "/display/preview", json=request)).json()
        await set_display(s.library, "alice", a.id, "knowbench", False)
        result = await client.post(
            URL,
            json=dict(
                request=request,
                checks=preview["checks"],
                preview_id=preview["preview_id"],
                operation_id=str(uuid4()),
            ),
        )
        assert result.json()["outcomes"] == ["review", "changed", "unchanged"]
        assert not await s.library.column("alice", "knowbench")
