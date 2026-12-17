"""Grant rows must neither confer access nor collapse two pins for one object."""

from datetime import timedelta

import pytest
from display_support import set_display
from test_durable_delivery_db import db as db
from test_user_runs_db import ALICE, BOB, item
from test_user_runs_db import world as world

from app.application.errors.exceptions import NotFoundError
from app.infrastructure.repositories.grant_index import read_grants
from app.interfaces.http.internal.owner_grants import record


async def test_same_material_different_purposes_and_stale_cursor(world):
    asset, version = await world.upload(ALICE)
    for app in ("knowbench", "knowlab"):
        await set_display(world.lib, ALICE, asset.id, app)
    await world.runs.grant_by_user(
        ALICE,
        "knowbench",
        "delegation",
        "ref",
        [item(version, "display", "app:knowbench")],
        ttl_seconds=600,
    )
    async with world.db() as s:
        now = world.clock.now
        grants = await read_grants(s, ALICE, now, "active", 10)
        run, second, third = grants.items
        assert run.kind == "run"
        assert second.kind == third.kind == "display"
        assert {second.recipient, third.recipient} == {"knowbench", "knowlab"}
        assert len({g.pin for g in grants.items}) == 3
        assert not (await read_grants(s, BOB, now, "active", 3)).items
        assert (await read_grants(s, ALICE, now, "expiring", 5)).items == [run]
        assert (await read_grants(s, ALICE, now, "active", 1, second.pin)).items == [
            second
        ]
        assert await record(ALICE, s, second.pin) == second
        with pytest.raises(NotFoundError):
            await record(BOB, s, second.pin)
        later = now + timedelta(seconds=600)
        assert not (await read_grants(s, ALICE, later, "active", 1, run.pin)).items
        [expired] = (await read_grants(s, ALICE, later, "history", 2)).items
        assert expired.state == "expired" and expired.revision != run.revision
        assert expired.action == "inspect"
