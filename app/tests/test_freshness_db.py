"""Freshness requirements govern a use, never a lifetime property of a file."""

import asyncio
from uuid import uuid4

from intake_support import place_file
from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_drop_legacy_data_db import refuses_downgrade
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_user_resolution_db import ALICE, annual
from test_user_resolution_db import world as world

BASE = "/api/admin/v1/user-data/verification"
KEY = dict(doc_type="annual_report", purpose="delegation")
POLICY = dict(
    modes=["latest", "as_of"],
    default_seconds=900,
    maximum_seconds=1800,
    changes=["release", "correction", "withdrawal"],
    evidence=["history"],
    groups=[dict(sources=["issuer", "archive"], combine=True)],
    allow_known=False,
)


def action(snapshot, kind, **fields):
    return dict(
        **KEY,
        operation=str(uuid4()),
        expected=snapshot["revision"],
        impact=snapshot["impact"]["digest"],
        action=kind,
        reason="核对原披露、更正及撤回",
        **fields,
    )


async def test_no_default_from_an_unassigned_or_unknown_rule(editor):
    client, actor = editor
    assert (await client.get(BASE)).status_code == 200
    assert (await client.get(BASE)).json() == []
    assert (await client.get(BASE + "/preview", params=KEY)).status_code == 403
    actor.roles = ("knowbase.intake",)
    assert (await client.get(BASE)).status_code == 403


async def authorize(db, actor, subject, **rights):
    actor.subject = subject
    actor.issuer = "https://login.example"
    await sql(
        db,
        """
        INSERT INTO verification_scope(subject,doc_type,purpose,can_edit,can_publish)
        VALUES(:actor,:doc_type,:purpose,:edit,:publish)
        """,
        actor=subject,
        **KEY,
        **rights,
    )


async def preview(client):
    response = await client.get(BASE + "/preview", params=KEY)
    assert response.status_code == 200, response.text
    return response.json()


async def recorded(client, command):
    response = await client.post(BASE, json=command)
    assert response.status_code == 200, response.text
    row = response.json()
    assert row["operation"] == command["operation"]
    assert row["revision"] == command["expected"] + 1
    return row


async def drafted(editor, db):
    client, actor = editor
    await authorize(db, actor, "writer", edit=True, publish=True)
    snapshot = await preview(client)
    assert snapshot["active"] is snapshot["last"] is None
    command = action(snapshot, "save", requirements=POLICY)
    draft = await recorded(client, command)
    assert draft == await recorded(client, command)
    return command, draft


async def test_each_published_requirement_binds_its_author_and_preview(
    editor, db, registry, world
):
    client, actor = editor
    command, draft = await drafted(editor, db)
    snapshot = await preview(client)
    assert snapshot["last"] == draft and snapshot["active"] is None
    assert snapshot["contributed"]
    publication = action(snapshot, "publish")
    assert (await client.post(BASE, json=publication)).status_code == 403
    assert (
        await client.post(BASE, json=command | {"reason": "变更"})
    ).status_code == 409
    await authorize(db, actor, "reviewer", edit=False, publish=True)
    assert (
        await client.post(BASE, json=action(snapshot, "save", requirements=POLICY))
    ).status_code == 403
    assert not registry.calls
    await world.report(ALICE, 2025)
    await world.resolve([annual(count=2)])
    assert (await client.post(BASE, json=publication)).status_code == 409
    current = await preview(client)
    assert current["impact"]["materials"] == current["impact"]["pending"] == 1
    assert not current["contributed"] and current["impact"]["methods"] == 0
    publication = action(current, "publish")
    registry.eligible = False
    assert (await client.post(BASE, json=publication)).status_code == 403
    registry.eligible = True
    registry.delay = 16
    assert (await client.post(BASE, json=publication)).status_code == 503
    registry.delay = 0
    release = await recorded(client, publication)
    calls = len(registry.calls)
    assert release == await recorded(client, publication)
    assert len(registry.calls) == calls
    assert registry.calls[-1].kind == "freshness"
    assert registry.calls[-1].scope == current["impact"]["digest"]
    await refuses_downgrade(
        db, "0089", "preserve verification requirements and assignments"
    )
    check = await preview(client)
    assert check["active"] == release
    assert release["proposal"] == draft["operation"]
    assert release["requirements"] == POLICY
    stop = await recorded(client, action(check, "retire"))
    assert (await preview(client))["active"] is None
    assert stop["proposal"] == draft["operation"]
    url = BASE + "/receipts/" + publication["operation"]
    assert (await client.get(url, params={"expected": 1})).json() == release
    assert (await client.get(url, params={"expected": 2})).status_code == 404
    actor.subject = "writer"
    assert (await client.get(url, params={"expected": 1})).status_code == 404
    assert await sql(db, "SELECT count(*) FROM verification_event") == 3


async def test_racing_edits_cannot_replace_the_last_confirmed_draft(
    editor, db, registry
):
    client, actor = editor
    _, draft = await drafted(editor, db)
    await authorize(db, actor, "second", edit=True, publish=True)
    view = await preview(client)
    one, two = await asyncio.gather(
        *(
            client.post(
                BASE,
                json=action(view, "save", requirements=POLICY | {"default_seconds": n}),
            )
            for n in (0, 30)
        )
    )
    assert sorted([one.status_code, two.status_code]) == [200, 409]
    actor.subject = "writer"
    view = await preview(client)
    assert view["contributed"] and view["last"]["operation"] != draft["operation"]
    assert (await client.post(BASE, json=action(view, "publish"))).status_code == 403
    assert not registry.calls
    assert await sql(db, "SELECT count(*) FROM verification_event") == 2


async def test_assignment_revoked_between_remote_verification_and_commit(
    editor, db, registry, monkeypatch
):
    client, actor = editor
    await drafted(editor, db)
    await authorize(db, actor, "reviewer", edit=False, publish=True)
    request = action(await preview(client), "publish")
    original = registry.request_json

    async def revoke(*args, **kwargs):
        await sql(db, "DELETE FROM verification_scope WHERE subject='reviewer'")
        return await original(*args, **kwargs)

    monkeypatch.setattr(registry, "request_json", revoke)
    assert (await client.post(BASE, json=request)).status_code == 403
    assert await sql(db, "SELECT count(*) FROM verification_event") == 1


async def test_incoherent_evidence_rules_are_rejected(editor, db):
    client, actor = editor
    await authorize(db, actor, "writer", edit=True, publish=True)
    snapshot = await preview(client)
    for changes in (
        dict(groups=POLICY["groups"] * 2),
        dict(evidence=["snapshot"]),
        dict(maximum_seconds=0),
        dict(default_seconds=True),
        dict(changes=[]),
        dict(modes=["latest", "latest"]),
        dict(channel_priority=["issuer"]),
    ):
        request = action(snapshot, "save", requirements=POLICY | changes)
        assert (await client.post(BASE, json=request)).status_code == 422
    assert not await sql(db, "SELECT count(*) FROM verification_event")


async def test_equal_material_counts_do_not_approve_a_replaced_version(
    editor, db, world, registry
):
    client, actor = editor
    material, _ = await world.report(ALICE, 2025)
    await drafted(editor, db)
    await authorize(db, actor, "verifier", edit=False, publish=True)
    old = await preview(client)
    await place_file(
        db, world.lib, ALICE, None, b"Revenue,Cost\n2,1\n", base=(material.id, 1)
    )
    current = await preview(client)
    assert current["impact"]["materials"] == old["impact"]["materials"] == 1
    assert current["impact"]["digest"] != old["impact"]["digest"]
    assert (await client.post(BASE, json=action(old, "publish"))).status_code == 409
    assert not registry.calls
