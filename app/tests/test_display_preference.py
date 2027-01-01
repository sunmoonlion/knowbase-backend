"""展示偏好只影响本人确认范围内的后续新资料。"""

import asyncio
from uuid import uuid4

from intake_support import place_file
from test_durable_delivery_db import db as db
from test_library_web_http import WEB
from test_library_web_http import api as api
from test_user_data import CSV

URL = WEB + "/display-preference"


async def test_owner_decides_per_source_and_app(api):
    client, state, s = api
    async with client:
        old = await place_file(s.db, s.library, "alice", "a.csv", CSV)
        initial = await client.get(URL)
        assert initial.status_code == 200
        assert initial.json() == {
            "revision": 0,
            "operation_id": None,
            "decided_at": None,
            "upload": [],
            "collected": [],
        }
        decision = dict(
            operation_id=str(uuid4()), revision=0, upload=["knowbench"], collected=[]
        )
        for bad in (
            dict(upload=["knowmart"]),
            dict(upload=["knowlab"] * 2),
            dict(extra=True),
        ):
            assert (await client.put(URL, json=decision | bad)).status_code == 422
        assert (
            await client.put(WEB + "/account", json={"default_display": True})
        ).status_code == 404
        saved = await client.put(URL, json=decision)
        assert saved.status_code == 200
        receipt = saved.json()
        assert receipt["decided_at"] and receipt["revision"] == 1
        assert receipt["operation_id"] == decision["operation_id"]
        mat, _ = await place_file(s.db, s.library, "alice", "b.csv", CSV)
        await place_file(
            s.db, s.library, "alice", None, CSV + b"2024,11\n", base=(mat.id, 1)
        )
        assert await s.library.uses("alice", old[0].id) == []
        uses = await s.library.uses("alice", mat.id)
        assert [(row.use, row.version_no) for row in uses] == [("app:knowbench", 1)]
        assert uses[0].scope["revision"] == 1
        assert (
            await client.put(URL, json=decision | dict(upload=[]))
        ).status_code == 409
        actions = [
            decision | dict(operation_id=str(uuid4()), revision=1, upload=[])
            for _ in range(2)
        ]
        responses = await asyncio.gather(*(client.put(URL, json=a) for a in actions))
        assert sorted(r.status_code for r in responses) == [200, 409]
        assert (await client.put(URL, json=decision)).json() == receipt
        item, _ = await place_file(s.db, s.library, "alice", "c.csv", CSV)
        assert not await s.library.uses("alice", item.id)
        assert len(await s.library.uses("alice", mat.id)) == 1
        query = {"operation_id": decision["operation_id"]}
        assert (await client.get(URL, params=query)).json() == receipt
        assert (await client.get(URL)).json()["revision"] == 2
        state["user"] = "bob"
        assert (await client.get(URL, params=query)).status_code == 404
        assert (await client.get(URL)).json()["revision"] == 0
