"""An identity correction is scoped to the original approval and public evidence."""

import asyncio
from uuid import uuid4

from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_drop_legacy_data_db import refuses_downgrade
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import api as api
from test_object_assertions_db import decide_both, dispatch, graph, prepare
from test_object_identities_db import IDENTITIES, accept, choice, compare, drain, load
from test_object_rules_db import BASE
from test_object_web_db import RECORDS, RELATIONS, use_library
from test_user_resolution_db import world as world


def change(writer, case, label="长林", **values):
    after = choice(
        writer,
        case,
        label=label,
        basis=case["impact"]["current"].get("operation"),
        **values,
    )
    return dict(after, impact=case["impact"]["digest"])


async def setup_case(api, editor, db, world, monkeypatch):
    user, _ = use_library(api, world, monkeypatch)
    writer, reviewer, claim, source = await graph(editor, db, world, monkeypatch)
    c, actor = editor
    prepare(actor, "writer")
    key = next(
        n["candidate"] for n in (await load(c))["items"] if n["entity"] == "instrument"
    )
    return user, writer, reviewer, key, claim, source


async def test_preview_tracks_links_and_a_new_review_does_not_unpublish_an_identity(
    editor, api, db, world, monkeypatch, registry
):
    c, actor = editor
    user, writer, reviewer, key, p, source = await setup_case(
        api, editor, db, world, monkeypatch
    )
    identity = p["statement"]["subject"]
    url = RECORDS + "/" + identity
    before = (await user.get(url)).json()
    case = await compare(c, key)
    assert case["status"] == "approved" and "impact" in case
    plan = case["impact"]
    assert plan["current"]["identity"] == identity and plan["links"] == []
    first = case["history"][0]["operation"]
    prepare(actor, "reviewer")
    old = BASE + "/identity-receipts/" + first
    original = (await c.get(old)).json()
    assert original["identity"] == identity
    prepare(actor, "writer")
    stale = change(writer, case)
    await accept(c, stale)
    assert (await user.get(url)).json() == before
    assert (
        await c.post(IDENTITIES, json=choice(writer, await compare(c, key), "approve"))
    ).status_code == 403
    prepare(actor, "reviewer")
    approval = choice(reviewer, await compare(c, key), "approve")
    assert await sql(db, "select count(*) from user_data_read") == 1
    receipt = await decide_both(c, actor, reviewer, source, p)
    assert await sql(db, "select count(*) from user_data_read") == 2
    await dispatch(db, receipt)
    relations = (await user.get(RELATIONS, params={"identity": identity})).json()
    assert len(relations["items"]) == 1
    assert (await c.post(IDENTITIES, json=approval)).status_code == 409
    fresh = await compare(c, key)
    assert (
        len(fresh["impact"]["links"]) == 1
        and fresh["impact"]["digest"] != plan["digest"]
    )
    assert (
        await c.post(IDENTITIES, json=choice(reviewer, fresh, "approve"))
    ).status_code == 409
    await accept(c, choice(reviewer, fresh, "return"))
    assert (await user.get(url)).json()["label"] == before["label"]
    prepare(actor, "writer")
    live = await compare(c, key)
    edit = change(writer, live)
    for body in (
        choice(writer, live),
        dict(edit, impact="0" * 64),
        dict(edit, claim=dict(edit["claim"], basis=None)),
        change(writer, live, before["label"]),
    ):
        assert (await c.post(IDENTITIES, json=body)).status_code == 409
    first_submit, repeated = await asyncio.gather(accept(c, edit), accept(c, edit))
    assert first_submit == repeated
    assert (
        await user.get(RELATIONS, params={"identity": identity})
    ).json() == relations
    prepare(actor, "reviewer")
    pending = await compare(c, key)
    assert pending["impact"]["current"]["operation"] == first
    assert pending["history"][0]["impact"] == pending["impact"]["digest"]
    decision = choice(reviewer, pending, "approve")
    result = await accept(c, decision)
    assert result["identity"] == identity and result["revision"] == 6
    assert (await c.get(old)).json() == original
    assert await accept(c, decision) == result
    assert (
        await c.post(IDENTITIES, json=dict(decision, reason="改写理由"))
    ).status_code == 409
    await drain(db)
    active = await compare(c, key)
    assert active["impact"]["current"]["operation"] == result["operation"]
    assert active["history"][-2:] == case["history"]
    assert (await user.get(url)).json()["label"] == "长林"
    (edge,) = (await user.get(RELATIONS, params={"identity": identity})).json()["items"]
    assert (
        edge["subject_name"]["label"] == "长林"
        and edge["assertion"] == relations["items"][0]["assertion"]
    )
    assert await sql(db, "select count(*) from graph_identity") == 2
    assert await sql(db, "select count(*) from user_data_read") == 2
    await refuses_downgrade(db, "0099", "preserve identity corrections")
    assert (await c.get(old)).json() == original


async def test_reject_or_withdraw_only_the_selected_name_basis(
    editor, api, db, world, monkeypatch, registry
):
    c, actor = editor
    user, writer, reviewer, key, p, _ = await setup_case(
        api, editor, db, world, monkeypatch
    )
    target = RECORDS + "/" + p["statement"]["subject"]
    other = RECORDS + "/" + p["statement"]["target"]
    untouched = (await user.get(other)).json()
    current = (await user.get(target)).json()
    for i in range(2):
        prepare(actor, "writer")
        case = await compare(c, key)
        assert "impact" in case
        await accept(
            c, change(writer, case, until="2026-01-01T00:00:00+08:00", ending="known")
        )
        prepare(actor, "reviewer")
        reviewing = await compare(c, key)
        if not i:
            await accept(c, choice(reviewer, reviewing, "reject"))
            assert (await user.get(target)).json() == current
        else:
            approve = choice(reviewer, reviewing, "approve")
            await accept(c, choice(reviewer, reviewing, "withdraw"))
            assert (await c.post(IDENTITIES, json=approve)).status_code == 409
            assert (await user.get(target)).status_code == 404
            assert "impact" not in await compare(c, key)
    assert (await user.get(other)).json() == untouched
    assert not await sql(db, "select count(*) from graph_personal_event")


async def test_only_corrected_period_is_used_for_matching_and_new_rights(
    api, editor, db, world, monkeypatch, registry
):
    from test_edition_selection_db import deliver
    from test_object_identities_db import file_case

    c, actor = editor
    user, _ = use_library(api, world, monkeypatch)
    writer, reviewer, key = await file_case(editor, db, world)
    initial = choice(writer, await compare(c, key))
    assert (
        await c.post(IDENTITIES, json=dict(initial, impact="1" * 64))
    ).status_code == 409
    await accept(c, initial)
    prepare(actor, "reviewer")
    result = await accept(c, choice(reviewer, await compare(c, key), "approve"))
    await drain(db)
    await deliver(world, 2)
    await drain(db)
    (second,) = [i for i in (await load(c))["items"] if i["candidate"] != key]
    assert second["status"] == "linked"
    prepare(actor, "writer")
    check = await compare(c, key)
    assert len(check["impact"]["references"]) == 1
    original = check["impact"]["current"]
    end = "2026-01-01T00:00:00+08:00"
    pending = change(writer, check, original["label"], ending="known", until=end)
    await accept(c, pending)
    profile = RECORDS + "/" + result["identity"]
    assert (await user.get(profile, params=dict(at=end))).status_code == 200
    prepare(actor, "reviewer")
    decision = choice(reviewer, await compare(c, key), "approve")
    await sql(
        db,
        "update graph_mandate set assignment=:value where assignment=:old",
        value=uuid4(),
        old=reviewer,
    )
    assert (await c.post(IDENTITIES, json=decision)).status_code == 409
    assert (await user.get(profile, params=dict(at=end))).status_code == 200
    reviewer = str(
        await sql(db, "select assignment from graph_mandate where subject='reviewer'")
    )
    approved = await accept(c, choice(reviewer, await compare(c, key), "approve"))
    assert approved["identity"] == result["identity"]
    assert (await user.get(profile, params=dict(at=end))).status_code == 404
    assert (
        await user.get(profile, params=dict(at=original["since"]))
    ).status_code == 200
    assert (await compare(c, second["candidate"]))["status"] == "pending"
    await drain(db)
    later = await compare(c, second["candidate"])
    assert later["status"] == "pending" and not later["matched"]
    assert (
        await c.get(BASE + "/identity-receipts/" + result["operation"])
    ).json() == result
    assert not await sql(db, "select count(*) from user_data_read")
