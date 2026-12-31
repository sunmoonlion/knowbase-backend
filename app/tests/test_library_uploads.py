"""The web transfer can stop between any two chunks or after the final commit."""

import asyncio
from datetime import timedelta

from test_durable_delivery_db import db as db
from test_library_web_http import api as api
from test_user_data import CSV
from web_transfer import WEB, address, details, review, save, stage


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
    assert choices[0]["append"] is False
    who["user"] = "bob"
    assert not (await review(client, await stage(client)))["candidates"]


async def test_expiry_checks_the_file_and_reclaims_only_staging(db, api):
    from app.infrastructure.repositories.library_transfers import clean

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
    from app.infrastructure.repositories.library_transfers import clean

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
