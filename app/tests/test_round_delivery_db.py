"""The exact subscription delivery must exist, be complete and still be held."""

import asyncio
from datetime import date
from uuid import uuid4

from original_sample import report_origin
from test_drop_legacy_data_db import refuses_downgrade
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_edition_selection_db import deliver, resolve
from test_library_web_http import INTERNAL
from test_library_web_http import api as api
from test_user_resolution_db import ALICE, BOB, MAOTAI
from test_user_resolution_db import world as world

from app.domain.edition_request import Cycle, Selection
from app.domain.user_library import SubscriptionScope

BASE = INTERNAL + "/supply-checks/rounds/"


async def delivery(world, db):
    subscription, number, demand, event, member = [uuid4() for _ in range(5)]
    scope = SubscriptionScope(
        by="description",
        starts_on=date(2026, 5, 1),
        ends_on=date(2027, 4, 10),
        purpose="包内实交检查",
        subjects=(MAOTAI,),
        doc_types=("annual_report",),
    )
    await world.lib.subscribe(ALICE, str(subscription), 1, scope, "user:knowfeed")
    material, version, _ = await deliver(world, 1)
    await world.lib.add_public_references(
        "knowfeed", material.id, 1, [(ALICE, f"demand:{demand}:s1")]
    )
    handoff = await sql(
        db, "select handoff from knowledge_arrival where sha256=:s", s=version.sha256
    )
    proof = dict(
        subscription=str(subscription),
        number=str(number),
        subject=ALICE,
        event=str(event),
        demand=str(demand),
        consent_revision=1,
        delivery_revision=2,
        expected=1,
        members=[
            dict(
                member=str(member),
                line="s1",
                material_id=material.id,
                version_no=1,
                sha256=version.sha256,
                handoff=str(handoff),
            )
        ],
    )
    cycle = Cycle(
        subscription=subscription, number=number, member=member, delivery_revision=2
    )
    return proof, cycle


async def test_only_the_complete_approved_round_is_selectable(api, world, db):
    client, identity, _ = api
    proof, cycle = await delivery(world, db)
    url = BASE + proof["event"]
    choice = Selection(mode="subscription", cycle=cycle)
    identity["service"] = "knowbench"
    assert (await client.post(url, json=proof)).status_code == 403
    assert (await client.get(url)).status_code == 403
    identity["service"] = "knowfeed"
    assert (await client.get(url)).json() is None
    for bad, status in [
        ({"expected": 2}, 422),
        ({"subject": BOB}, 404),
        ({"consent_revision": 2}, 404),
        ({"demand": str(uuid4())}, 404),
        (
            {
                "members": [
                    proof["members"][0] | {"handoff": str(report_origin().handoff)}
                ]
            },
            404,
        ),
    ]:
        assert (await client.post(url, json=proof | bad)).status_code == status
    assert (await resolve(world, choice)).items[0].reason == "delivery_missing"
    assert await sql(db, "select count(*) from round_delivery") == 0
    a, b = await asyncio.gather(*(client.post(url, json=proof) for _ in range(2)))
    assert a.status_code == b.status_code == 200, a.text
    await refuses_downgrade(db, "0090", "preserve confirmed subscription deliveries")
    assert a.json() == b.json() == (await client.get(url)).json()
    assert (
        await client.post(url, json=proof | {"demand": str(uuid4())})
    ).status_code == 409
    assert await sql(db, "select count(*) from round_member") == 1
    await deliver(world, 2)
    selected = (await resolve(world, choice)).items[0]
    (chosen,) = selected.chosen
    assert chosen.version_no == 1 and chosen.finding.cycle == cycle
    assert chosen.finding.expires is None
    for field, value in [
        ("number", uuid4()),
        ("delivery_revision", 1),
        ("member", uuid4()),
    ]:
        other = Selection(
            mode="subscription", cycle=cycle.model_copy(update={field: value})
        )
        assert (await resolve(world, other)).items[0].reason == "delivery_missing"
    await sql(
        db,
        """update user_data_holding set ended_at=now(),end_reason='withdrawn'
            where id in (select holding from round_member)""",
    )
    assert (await resolve(world, choice)).items[0].reason == "delivery_missing"
    assert (await client.get(url)).json() == a.json()
    assert await sql(db, "select count(*) from user_data_run_grant") == 0
