"""The application, each submitted copy and the public basis have separate lifetimes."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy.exc import DBAPIError
from test_drop_legacy_data_db import _run
from test_durable_delivery_db import ROOT as BACKEND
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import WEB
from test_library_web_http import api as api
from test_user_facts_db import world as world
from web_transfer import upload_entry

pytestmark = pytest.mark.asyncio
ROOT = WEB + "/contributions"


def draft(source, **fields):
    return {
        "action": "save",
        "operation": str(uuid4()),
        "application": str(uuid4()),
        "revision": 0,
        "material": source["material"]["material_id"],
        "version": 1,
        "title": "五月简报",
        "body": "五月共收到三笔。",
        "source": "本人统计的公开摘要",
        "permission": "creator",
        "evidence": "我创作并允许免费公开所选部分。核验用编号 5179",
        **fields,
    }


async def post(client, command, status=200):
    response = await client.post(ROOT, json=command)
    assert response.status_code == status, response.text[:240]
    return response.json()


async def detail(client, key):
    result = await client.get(f"{ROOT}/{key}")
    assert result.status_code == 200, result.text[:120]
    assert "no-store" in result.headers["cache-control"]
    return result.json()


def decision(snapshot, action="submit"):
    return dict(
        operation=str(uuid4()),
        application=snapshot["application"],
        action=action,
        revision=snapshot["revision"],
        preview=snapshot["preview"],
    )


async def test_nothing_is_shared_by_an_upload_or_a_missing_license(api, db):
    client, state, _ = api
    source = await upload_entry(client, "personal-secret.csv")
    empty = await client.get(ROOT)
    assert empty.status_code == 200, empty.text
    assert empty.json() == {"items": [], "after": None}
    form = draft(source, permission="unknown", evidence="")
    saved = await post(client, form)
    assert saved["state"] == "draft" and saved["revision"] == 1
    assert await post(client, form) == saved
    await post(client, dict(form, title="同号变稿"), 409)
    key = form["application"]
    op = ROOT + "/receipts/" + form["operation"]
    assert (await client.get(op)).json() == saved
    first = await detail(client, key)
    assert "permission" in first["missing"]
    assert first["disclosure"] == {
        "title": form["title"],
        "body": form["body"],
        "source": form["source"],
        "signature": None,
        "attachment": None,
    }
    assert "personal-secret" not in str(first)
    await post(client, decision(first), 409)
    assert not await sql(db, "select count(*) from data_case")
    state["user"] = "bob"
    assert (await client.get(ROOT)).json() == empty.json()
    assert (await client.get(ROOT + "/" + key)).status_code == 404
    assert (await client.get(op)).status_code == 404
    await post(client, draft(source), 404)
    await post(client, decision(first), 404)


async def test_owner_checks_the_exact_copy_and_withdraws_one_submission(api, db):
    client, state, _ = api
    source = await upload_entry(client, "private-path.csv")
    form = draft(source)
    key = form["application"]
    await post(client, form)
    current = await detail(client, key)
    assert not current["missing"]
    assert "5179" not in str(current["disclosure"])
    submit = decision(current)
    await post(client, dict(submit, preview="0" * 64), 409)
    await post(client, dict(submit, unknown="body"), 422)
    assert not await sql(db, "select count(*) from data_case")
    accepted, same = await asyncio.gather(post(client, submit), post(client, submit))
    assert accepted == same and accepted["state"] == "pending"
    assert (
        await sql(
            db, "select count(*) from data_case where duty='knowbase.contribution'"
        )
        == 1
    )
    await post(client, dict(form, revision=1, operation=str(uuid4())), 409)
    pending = await detail(client, key)
    withdrawn = await post(client, decision(pending, "withdraw"))
    assert withdrawn["state"] == "withdrawn"
    assert await post(client, submit) == accepted
    assert (await detail(client, key))["state"] == "withdrawn"
    assert not await sql(db, "select count(*) from data_case where closed_at is null")
    assert not await sql(db, "select count(*) from contribution_event")
    assert (
        await client.get(f"{WEB}/materials/{form['material']}?version_no=1")
    ).status_code == 200


async def test_material_filter_and_page_positions_stay_personal(api, db):
    client, state, _ = api
    source = await upload_entry(client, "same.csv")
    app = draft(source)
    await post(client, app)
    other = draft(await upload_entry(client, "same.csv", data=b"a,b\n8,9\n"))
    await post(client, other)
    first = (await client.get(ROOT + "?limit=1")).json()
    assert first["after"] == other["application"]
    second = (await client.get(ROOT + "?after=" + first["after"])).json()
    assert second["items"][0]["application"] == app["application"]
    assert second["after"] is None
    assert (await client.get(ROOT + "?material=" + app["material"])).json() == second
    state["user"] = "bob"
    assert not (await client.get(ROOT + "?after=" + first["after"])).json()["items"]


async def test_downgrade_refuses_to_destroy_a_contribution_or_its_draft(api, db):
    client, _, _ = api
    cmd = draft(await upload_entry(client, "retain.csv"))
    receipt = await post(client, cmd)
    migration = next((BACKEND / "alembic/versions").glob("*_0086_contributions.py"))
    with pytest.raises(DBAPIError, match="cannot erase a contribution or its review"):
        async with db() as s, s.begin():
            await (await s.connection()).run_sync(_run, [migration], "downgrade")
    assert (await client.get(ROOT + "/receipts/" + cmd["operation"])).json() == receipt
    assert (await detail(client, cmd["application"]))["disclosure"]["title"] == cmd[
        "title"
    ]
