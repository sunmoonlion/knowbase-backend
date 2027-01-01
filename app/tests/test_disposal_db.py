"""Decisions bind all material versions and their actual dependencies."""

import asyncio
from uuid import uuid4

import pytest
from disposal_support import remove_from_web
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_folders import apply
from test_library_folders import folders as folders
from test_library_web_http import WEB
from test_library_web_http import api as api
from test_user_data import CSV
from web_transfer import append_entry, upload_entry


async def upload(client):
    entry = await upload_entry(client, "draft.csv")
    mid = entry["material"]["material_id"]
    await append_entry(client, mid, CSV + b"2024,11\n")
    return mid, f"{WEB}/materials/{mid}"


@pytest.mark.asyncio
async def test_no_unreviewed_owner_delete(api, db):
    client, _, _ = api
    mid, path = await upload(client)
    rejected = await client.delete(path)
    assert rejected.status_code == 405
    assert (
        await sql(db, "SELECT deleted_at FROM user_data_item WHERE id=:id", id=mid)
        is None
    )
    assert (
        await sql(
            db,
            "SELECT count(*) FROM user_data_holding "
            "WHERE item_id=:id AND ended_at IS NULL",
            id=mid,
        )
        == 1
    )


@pytest.mark.asyncio
async def test_preview_new_holding_two_windows_and_private_recovery(api, db):
    client, state, services = api
    mid, path = await upload(client)
    url = path + "/removal"
    state["user"] = "bob"
    assert (await client.get(url)).status_code == 404
    state["user"] = "alice"
    view = await client.get(url)
    assert view.status_code == 200, view.text
    assert [v["version"] for v in view.json()["versions"]] == [1, 2]
    op = str(uuid4())
    command = dict(operation=op, preview=view.json()["preview"])
    await sql(
        db,
        """INSERT INTO user_data_holding
      (id,subject,item_id,basis,license,version_no,ref,created_at)
      VALUES(:id,'bob',:item,'purchase','self',1,'tx-private',now())""",
        id=uuid4(),
        item=mid,
    )
    blocked = await client.post(url, json=command)
    assert blocked.status_code == 409 and "bob" not in blocked.text
    assert (await client.get(path)).status_code == 200
    changed = await client.get(url)
    assert "tx-private" not in changed.text and "bob" not in changed.text
    assert changed.json()["preview"] != command["preview"]
    command = dict(operation=str(uuid4()), preview=changed.json()["preview"])
    results = await asyncio.gather(*(client.post(url, json=command) for _ in range(2)))
    assert [r.status_code for r in results] == [200, 200], [r.text for r in results]
    assert results[0].json() == results[1].json()
    receipt = results[0].json()
    key = receipt["record"]
    assert (
        receipt["operation"] == command["operation"] and receipt["state"] == "recycled"
    )
    assert (await client.get(path)).status_code == 404
    assert (
        await client.post(url, json=dict(command, operation=str(uuid4())))
    ).status_code in (404, 409)
    lookup = f"{WEB}/recycle/receipts/{command['operation']}"
    row = f"{WEB}/recycle/{key}"
    assert (await client.get(lookup)).json() == receipt
    assert (await client.get(row)).json()["revision"] == 1
    state["user"] = "bob"
    assert (await client.get(path, params={"version_no": 1})).status_code == 200
    for link in (lookup, row):
        assert (await client.get(link)).status_code == 404
    state["user"] = "alice"
    action = dict(operation=str(uuid4()), action="restore", revision=1)
    again = await client.post(row, json=action)
    assert again.status_code == 200 and again.json()["state"] == "restored", again.text
    assert (await client.get(path)).status_code == 200
    assert (await client.post(row, json=action)).json() == again.json()
    stale = await client.post(row, json=dict(action, operation=str(uuid4())))
    assert stale.status_code == 409


@pytest.mark.asyncio
async def test_restore_revalidates_bytes_and_expires_prior_preview(api, db):
    client, _, services = api
    item = await upload_entry(client, "memo.csv")
    mid = item["material"]["material_id"]
    url = f"{WEB}/materials/{mid}/removal"
    preview = (await client.get(url)).json()["preview"]
    record = (await remove_from_web(client, mid))["record"]
    detail = f"{WEB}/recycle/{record}"
    objects = services.library.objects.data
    key = await sql(
        db, "SELECT object_key FROM user_data_version WHERE item_id=:id", id=mid
    )
    content = objects[key]
    objects[key] = b"wrong bytes"
    failed = await client.post(
        detail, json=dict(action="restore", operation=str(uuid4()), revision=1)
    )
    assert failed.status_code == 503 and failed.json()["code"] == "storage_mismatch"
    assert (await client.get(detail)).json()["revision"] == 1
    objects[key] = content
    restore = await asyncio.gather(
        *(
            client.post(
                detail, json=dict(action="restore", operation=str(uuid4()), revision=1)
            )
            for _ in range(2)
        )
    )
    assert sorted(r.status_code for r in restore) == [200, 409]
    stale = await client.post(url, json=dict(preview=preview, operation=str(uuid4())))
    assert stale.status_code == 409
    receipt = await append_entry(client, mid, CSV + b"2025,81\n")
    assert receipt["version_no"] == 2
    old = (await client.get(detail)).json()
    assert [v["version"] for v in old["versions"]] == [1]
    assert not old["recoverable"] and [a["action"] for a in old["history"]] == [
        "restore",
        "remove",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [True, False])
async def test_restore_only_original_surviving_folders(db, folders, remaining):
    client, _, _ = folders
    item = await upload_entry(client)
    mid = item["material"]["material_id"]
    targets = [dict(material_id=mid, version_no=1)]
    old = (await apply(client, "create", name="原目录"))["selected"]
    await apply(client, "add", destination=old, targets=targets)
    if remaining:
        other = (await apply(client, "create", name="留用"))["selected"]
        await apply(client, "add", destination=other, targets=targets)
    receipt = await remove_from_web(client, mid)
    link = f"{WEB}/recycle/{receipt['record']}"
    assert "原目录" in (await client.get(link)).json()["folders"]
    await apply(client, "delete", folder=old)
    replaced = (await apply(client, "create", name="原目录"))["selected"]
    assert replaced != old
    done = await client.post(
        link, json=dict(action="restore", operation=str(uuid4()), revision=1)
    )
    assert done.status_code == 200, done.text
    for folder, count in ((replaced, 0), (other if remaining else "unfiled", 1)):
        listing = await client.get(f"{WEB}/materials", params=dict(folder=folder))
        assert listing.json()["total"] == count


@pytest.mark.asyncio
async def test_recycle_search_stable_ties_and_personal_access(api):
    client, state, services = api
    ids = []
    for i in range(3):
        item = await upload_entry(
            client, f"Memo {i}.csv", data=CSV + f"2024,{i}\n".encode()
        )
        receipt = await remove_from_web(client, item["material"]["material_id"])
        ids.append(receipt["record"])
    url = f"{WEB}/recycle/search"
    d = services.clock().date().isoformat()
    q = dict(state="recycled", name="memo", limit=2, start=d, end=d)
    page = await client.post(url, json=q)
    assert page.status_code == 200, page.text
    first = page.json()
    expected = sorted(ids, reverse=True)
    assert [r["record"] for r in first["records"]] == expected[:2]
    assert first["after"] == expected[1]
    last = (await client.post(url, json=dict(q, after=first["after"]))).json()
    assert [r["record"] for r in last["records"]] == expected[2:] and last[
        "after"
    ] is None
    for changes in (
        dict(name="%"),
        dict(state="restored"),
        dict(end="2020-01-02", start="2020-01-01"),
    ):
        assert not (await client.post(url, json=dict(q, **changes))).json()["records"]
    assert (await client.post(url, json=dict(q, end="2020-01-01"))).status_code == 422
    state["user"] = "bob"
    assert not (await client.post(url, json=q)).json()["records"]
    assert (
        await client.post(url, json=dict(q, after=first["after"]))
    ).status_code == 409
