"""The web transfer can stop between any two chunks or after the final commit."""

import asyncio
from datetime import timedelta

import pytest
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import api as api
from test_user_data import CSV
from web_transfer import WEB, address, details, review, save, stage

from app.domain.library_intake import PART
from app.domain.user_data import UserDataError


@pytest.mark.parametrize("lost", [0, 1])
async def test_lost_part_receipt_is_observed_without_another_storage_write(
    api, db, monkeypatch, lost
):
    client, who, services = api
    store = services.library.objects
    original = store.put
    writes = []

    async def interrupted(key, content, media):
        writes.append(key)
        await original(key, content, media)
        if key.endswith(f"/parts/{lost}"):
            raise UserDataError(503, "storage_failed", "lost acknowledgement")

    monkeypatch.setattr(store, "put", interrupted)
    url = address()
    batch = url.rsplit("/", 1)[0]
    data = b"a,b\n" * (PART // 4) + CSV
    assert (await client.post(url, json=details(data))).status_code == 200
    for index in range(lost + 1):
        part = await client.put(
            f"{url}/parts/{index}", content=data[index * PART : (index + 1) * PART]
        )
        assert part.status_code == (503 if index == lost else 200)
    who["user"] = "bob"
    assert (await client.get(batch)).status_code == 404
    who["user"] = "alice"

    async def unavailable(key):
        raise UserDataError(503, "storage_failed", "no evidence")

    with monkeypatch.context() as failure:
        failure.setattr(store, "get", unavailable)
        recovery = await client.get(batch)
        assert recovery.status_code == 200
        pending = recovery.json()[0]
        assert pending["state"] == "unconfirmed" and pending["missing"] == []
    assert len(writes) == lost + 1
    checked = (await client.get(batch)).json()[0]
    assert checked["missing"] == ([] if lost else [1])
    assert checked["received"] == (len(data) if lost else PART)
    assert await sql(db, "SELECT state FROM library_upload") == "transferring"
    assert await sql(db, "SELECT count(*) FROM user_data_item") == 0
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 0
    if not lost:
        last = await client.put(url + "/parts/1", content=data[PART:])
        assert last.json()["state"] == "ready"
    else:
        assert checked["state"] == "ready"
    receipt = await save(client, url)
    assert receipt["version_no"] == 1 and not receipt["process"]
    assert (await client.get(batch)).json()[0]["receipt"] == receipt
    assert len([k for k in writes if "/parts/" in k]) == 2
    assert await sql(db, "SELECT count(*) FROM user_data_item") == 1


async def test_unknown_part_never_overwrites_a_different_staged_value(api, monkeypatch):
    client, _, services = api
    url = address()
    assert (await client.post(url, json=details())).status_code == 200
    store = services.library.objects

    async def fail(key, content, media):
        store.data[key] = content
        raise UserDataError(503, "storage_failed", "lost")

    monkeypatch.setattr(store, "put", fail)
    assert (await client.put(url + "/parts/0", content=CSV)).status_code == 503
    assert (await client.get(url.rsplit("/", 1)[0])).json()[0]["state"] == "ready"
    assert (
        await client.put(url + "/parts/0", content=b"x" * len(CSV))
    ).status_code == 409
    assert list(store.data.values()) == [CSV]


async def test_uncertain_or_invalid_part_never_hides_another_receipt(api, monkeypatch):
    client, _, services = api
    url = address()
    batch = url.rsplit("/", 1)[0]
    saved = await save(client, await stage(client, url=url))
    other = batch + "/" + address().rsplit("/", 1)[1]
    assert (await client.post(other, json=details(path="other.csv"))).status_code == 200
    store = services.library.objects
    with monkeypatch.context() as failure:

        async def unavailable(key):
            raise UserDataError(503, "storage_failed", "no evidence")

        failure.setattr(store, "get", unavailable)
        snapshot = await client.get(batch)
        assert snapshot.status_code == 200
        original, blocked = sorted(snapshot.json(), key=lambda x: x["receipt"] is None)
        assert original["receipt"] == saved
        assert blocked["state"] == "unconfirmed" and not blocked["missing"]
    assert (
        await client.put(other + "/parts/0", content=b"x" * len(CSV))
    ).status_code == 409
    original, invalid = sorted(
        (await client.get(batch)).json(), key=lambda x: x["receipt"] is None
    )
    assert original["receipt"] == saved and invalid["state"] == "invalid"
    assert not invalid["missing"] and not invalid["receipt"]
    assert (await client.get(other + "/review")).status_code == 409
    assert (await client.delete(other)).json()["state"] == "removed"


async def test_transfer_withdraw_and_owner(api):
    client, who, _ = api
    url = address()
    batch = url.rsplit("/", 1)[0]
    assert (await client.get(batch)).status_code == 404
    for path in (
        "../private.csv",
        "a/./file.csv",
        "/my.csv",
        r"C:\users\my.csv",
        "a//my.csv",
        "a/.. /my.csv",
        "C:/my.csv",
        "file.exe",
    ):
        assert (await client.post(url, json=details(path=path))).status_code == 422
    data = b"abc,def\n" * 600000
    meta = details(data)
    begin = await client.post(url, json=meta)
    assert begin.status_code == 200, begin.text
    size = begin.json()["part_size"]
    assert 0 < size < len(data)
    assert (await client.post(url, json=details())).status_code == 409
    part = url + "/parts/0"
    assert (await client.put(part, content=data[: size - 1])).status_code == 422
    assert (await client.put(part, content=data[:size])).status_code == 200
    ack = await client.put(part, content=data[:size])
    assert ack.json()["received"] == size
    assert (await client.put(part, content=b"x" * size)).status_code == 409
    assert (await client.get(url + "/review")).status_code == 409
    assert (await client.get(batch)).json()[0]["missing"][0] == 1
    who["user"] = "bob"
    for endpoint in (batch, url + "/review"):
        assert (await client.get(endpoint)).status_code == 404
    assert (await client.put(part, content=data[:size])).status_code == 404
    assert (await client.delete(url)).status_code == 404
    who["user"] = "alice"
    assert (await client.delete(url)).json()["state"] == "removed"
    assert (await client.post(url, json=meta)).json()["state"] == "removed"
    assert (await client.put(part, content=data[:size])).status_code == 409


async def test_read_receipt_not_a_second_save(api, monkeypatch):
    from app.infrastructure.repositories.user_library import SqlUserLibraryRepository

    async def nested_connection(self):
        raise AssertionError("use the transaction that locked this upload")

    monkeypatch.setattr(SqlUserLibraryRepository, "classification", nested_connection)
    client, _, services = api
    url = await stage(client)
    req = {"action": "new", "review": (await review(client, url))["review"]}
    a, b = await asyncio.gather(
        *(client.post(url + "/save", json=req) for _ in range(2))
    )
    assert a.status_code == b.status_code == 200, (a.text, b.text)
    assert a.json() == b.json()
    item = (await client.get(url.rsplit("/", 1)[0])).json()[0]
    assert item["state"] == "saved" and item["receipt"] == a.json()
    assert (
        await client.post(url + "/save", json=dict(req, process=True))
    ).status_code == 409
    assert (await client.delete(url)).status_code == 409
    assert (await services.library.usage("alice"))[0] == len(CSV)
    services.clock.now += timedelta(days=2)
    assert (await client.get(url.rsplit("/", 1)[0])).json()[0]["receipt"] == a.json()


async def test_compare_old_renamed_version_without_private_disclosure(api):
    client, who, _ = api
    saved = await save(client, await stage(client))
    key = saved["material_id"]
    another = await stage(client, CSV + b"new,11\n")
    await save(client, another, action="append", material_id=key, expected_version=1)
    renamed = await stage(client, path="另一个名字.csv")
    choices = (await review(client, renamed))["candidates"]
    assert len(choices) == 1
    assert choices[0]["same_content"] and not choices[0]["same_name"]
    assert choices[0]["version_no"] == 1 and choices[0]["material_id"] == key
    assert choices[0]["next_version"] is None
    who["user"] = "bob"
    assert not (await review(client, await stage(client)))["candidates"]


async def test_expiry_checks_the_file_and_reclaims_only_staging(db, api):
    from app.infrastructure.repositories.staging_cleanup import clean

    client, _, services = api
    library = services.library
    url = address()
    assert (await client.post(url, json=details())).status_code == 200
    assert (
        await client.put(url + "/parts/0", content=b"a" * len(CSV))
    ).status_code == 409
    assert (await client.get(url.rsplit("/", 1)[0])).json()[0]["received"] == 0
    services.clock.now += timedelta(days=1)
    assert (await client.put(url + "/parts/0", content=CSV)).status_code == 409
    assert (await client.get(url.rsplit("/", 1)[0])).json()[0]["state"] == "expired"
    other = await stage(client)
    async with db() as session:
        assert await clean(session, library.now(), library.objects, library.prefix) == 1
        assert await clean(session, library.now(), library.objects, library.prefix) == 0
    assert list(services.library.objects.data.values()) == [CSV]
    assert (await client.get(other.rsplit("/", 1)[0])).json()[0]["state"] == "ready"


async def test_reference_same_file_and_stale_decision_preserves_original(db, api):
    from app.infrastructure.repositories.staging_cleanup import clean

    client, _, services = api
    library = services.library
    saved = await save(client, await stage(client))
    key = saved["material_id"]
    existing = await stage(client, path="新目录/另一份.csv")
    ref = await save(
        client, existing, action="reference", material_id=key, expected_version=1
    )
    assert ref["version_no"] == 1 and ref["action"] == "reference"
    new = await stage(client, CSV + b"a,8\n")
    old = await stage(client, CSV + b"a,9\n")
    prior = await review(client, old)
    choice = dict(action="append", material_id=key, expected_version=1)
    denied = await client.post(
        old + "/save", json={**choice, "review": prior["review"], "action": "reference"}
    )
    assert denied.status_code == 422
    await save(client, new, **choice)
    rejected = await client.post(
        old + "/save", json={**choice, "review": prior["review"]}
    )
    assert rejected.status_code == 409
    assert (await review(client, old))["candidates"][0]["version_no"] == 2
    async with db() as session:
        assert await clean(session, library.now(), library.objects, library.prefix) == 3
    assert (
        await client.get(f"{WEB}/materials/{key}/versions/1/content")
    ).content == CSV
    assert (
        await client.get(f"{WEB}/materials/{key}/versions/2/content")
    ).content == CSV + b"a,8\n"
    assert len(library.objects.data) == 3


async def test_filing_checks_selected_directory_and_rollback(db, api):
    from uuid import uuid4

    from app.infrastructure.models.library_folders import LibraryFolder

    client, _, _ = api
    target = uuid4()
    async with db() as session, session.begin():
        session.add(LibraryFolder(id=target, name="订单", subject="alice"))
    url = await stage(client)
    request = dict(
        action="new",
        review=(await review(client, url))["review"],
        folder=str(target),
        folder_path=["旧名"],
    )
    assert (await client.post(url + "/save", json=request)).status_code == 409
    assert (await client.get(f"{WEB}/materials")).json()["total"] == 0
    receipt = await save(
        client, url, folder=str(target), folder_path=["订单"], process=True
    )
    assert receipt["folder"] == str(target)
    assert (await client.get(f"{WEB}/materials?folder={target}")).json()["total"] == 1


@pytest.mark.parametrize("target", ["internal", "internal-version", "web-version"])
async def test_whole_file_writes_cannot_bypass_transfer(api, db, target: str) -> None:
    from app.domain.user_data import Owner
    from app.interfaces.endpoints import user_library_routes

    client, _, services = api
    overrides = services.api.dependency_overrides
    overrides[user_library_routes.require_user_owner] = lambda: Owner(
        "alice", "knowbench"
    )
    old = await save(client, await stage(client))
    mid = old["material_id"]
    base = WEB if target == "web-version" else "/api/internal/v2/user-data"
    url = base + "/materials"
    params = {"name": "new.csv", "process": "true"}
    if target != "internal":
        url += f"/{mid}/versions"
        params["expected_version"] = "1"

    def store_keys() -> set[str]:
        return set(services.library.objects.data)

    async def effects() -> dict[str, int]:
        counts = {}
        for table in (
            "library_upload",
            "user_data_item",
            "user_data_version",
            "user_data_holding",
            "user_data_use",
            "user_data_material_log",
            "reading_attempt",
            "outbox_message",
        ):
            value = await sql(db, f"SELECT count(*) FROM {table}")
            assert isinstance(value, int)
            counts[table] = value
        return counts

    before, keys = await effects(), store_keys()
    result = await client.post(url, params=params, content=CSV + b"5,5\n")
    assert (result.status_code, await effects(), store_keys() == keys) == (
        404 if target == "internal" else 405,
        before,
        True,
    )


async def test_detail_target_cannot_be_changed_or_borrowed(api, db) -> None:
    client, state, services = api
    first = await save(client, await stage(client, CSV, "old.csv"))
    second = await save(client, await stage(client, CSV, "other.csv"))
    base = {"material_id": first["material_id"], "version_no": 1}
    other = {**base, "material_id": second["material_id"]}
    content = CSV + b"77,22\n"
    meta = {**details(content, "other.csv"), "base": base}
    state["user"] = "bob"
    keys = set(services.library.objects.data)
    denied = await client.post(address(), json=meta)
    assert denied.status_code == 404
    state["user"] = "alice"
    assert (
        await client.post(address(), json={**meta, "base": {**base, "version_no": 2}})
    ).status_code == 404
    assert await sql(db, "select count(*) from library_upload") == 2
    assert set(services.library.objects.data) == keys

    url = address()
    reserved = await client.post(url, json=meta)
    assert reserved.status_code == 200 and reserved.json()["base"] == base
    for replacement in (other, None):
        changed = await client.post(url, json={**meta, "base": replacement})
        assert changed.status_code == 409
    assert (await client.put(url + "/parts/0", content=content)).status_code == 200
    stamp = await review(client, url)
    assert [r["material_id"] for r in stamp["candidates"] if r["next_version"]] == [
        first["material_id"]
    ]
    stolen = await client.post(
        url + "/save",
        json={
            "review": stamp["review"],
            "action": "append",
            "material_id": second["material_id"],
            "expected_version": 1,
            "process": True,
        },
    )
    assert stolen.status_code == 422
    state["user"] = "bob"
    assert (await client.get(url + "/review")).status_code == 404
    assert (await client.get(url.rsplit("/", 1)[0])).status_code == 404
    state["user"] = "alice"
    await sql(
        db,
        "update user_data_holding set ended_at=now(),end_reason='withdrawal' "
        "where item_id=:mid",
        mid=base["material_id"],
    )
    staged = set(services.library.objects.data)
    denied = await client.post(
        url + "/save",
        json={
            "action": "append",
            "material_id": base["material_id"],
            "expected_version": 1,
            "review": stamp["review"],
            "process": True,
        },
    )
    assert denied.status_code == 404
    assert not (await review(client, url))["candidates"]
    assert set(services.library.objects.data) == staged
    assert await sql(db, "select count(*) from user_data_version") == 2
    assert await sql(db, "select count(*) from reading_attempt") == 0
    assert (await client.get(url.rsplit("/", 1)[0])).json()[0]["base"] == base
    separate = await save(client, url)
    assert separate["material_id"] not in {base["material_id"], other["material_id"]}


@pytest.mark.parametrize("lost", ["before", "after", "replaced"])
async def test_lost_cleanup_never_reissues_the_chunk_delete(api, db, monkeypatch, lost):
    from app.infrastructure.repositories.staging_cleanup import clean

    client, _, services = api
    library = services.library
    store = library.objects
    saved = await save(client, await stage(client))
    [chunk] = [k for k in store.data if k.endswith("/parts/0")]
    calls = []
    remove = store.delete

    async def lose(key):
        calls.append(key)
        if lost != "before":
            await remove(key)
        if lost == "replaced":
            store.data[key] = b"new content"
        if len(calls) == 1:
            raise TimeoutError

    monkeypatch.setattr(store, "delete", lose)
    for _ in range(2):
        async with db() as session:
            await clean(session, library.now(), store, library.prefix)
        services.clock.now += timedelta(minutes=4)
    assert calls == [chunk]
    assert (await sql(db, "SELECT cleaned FROM library_upload")) == (lost == "after")
    if lost == "replaced":
        assert store.data[chunk] == b"new content"
    assert (
        await client.get(f"{WEB}/materials/{saved['material_id']}/versions/1/content")
    ).content == CSV


async def test_prior_pending_staging_is_only_checked_and_cannot_block_the_next_upload(
    api, db
):
    from app.infrastructure.repositories.staging_cleanup import clean

    client, _, services = api
    library = services.library
    store = library.objects
    await save(client, await stage(client))
    [prior] = [k for k in store.data if k.endswith("/parts/0")]
    await sql(db, "UPDATE library_upload SET cleanup=jsonb_build_object('prior',true)")
    await save(client, await stage(client, CSV + b"2026,3\n"))
    async with db() as session:
        assert await clean(session, library.now(), store, library.prefix) == 1
        assert await clean(session, library.now(), store, library.prefix) == 0
        assert [k for k in store.data if k.endswith("/parts/0")] == [prior]
        store.data.pop(prior)
        assert await clean(session, library.now(), store, library.prefix) == 1
