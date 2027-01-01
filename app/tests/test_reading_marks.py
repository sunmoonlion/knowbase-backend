"""A private mark is evidence of an exact selection, never a right to the source."""

import asyncio
from uuid import uuid4

from intake_support import place_file
from test_index_reader_db import deliver_text, published
from test_index_reader_db import engine as engine
from test_library_web_http import WEB
from test_library_web_http import api as api
from test_library_web_http import db as db

MARKS = WEB + "/marks"


def change(**fields):
    return {"operation": str(uuid4()), "expected": 0, **fields}


async def test_only_returned_text_and_original_holding_can_be_marked(api, db, engine):
    c, state, services = api
    lib = services.library
    content = "first\n涨📈价\nlast".encode()
    item, ver = await place_file(
        db,
        lib,
        "alice",
        "memo.txt",
        content,
        process=True,
        license_="sale",
        attest=True,
    )
    await deliver_text(services, content)
    await published(db)
    old = await lib.purchase("alice", item.id, "bob", "first")
    await lib.purchase("alice", item.id, "bob", "second")
    path = f"{WEB}/materials/{item.id}/versions/1"
    state["user"] = "bob"
    read = await c.post(
        path + "/reader",
        params={"holding_id": old.id},
        json={"sha256": ver.sha256, "term": "价", "search_id": str(uuid4())},
    )
    assert read.status_code == 200
    proof = read.json()["read_id"]
    draft = change(
        action="highlight", read_id=proof, number=2, start=1, end=3, note="private"
    )
    for wrong in [{"number": 3}, {"end": 4}, {"start": 3}, {"read_id": str(uuid4())}]:
        r = await c.post(MARKS, json={**draft, **wrong})
        assert r.status_code in (404, 422)
    state["user"] = "alice"
    assert (await c.post(MARKS, json=draft)).status_code == 404
    state["user"] = "bob"
    saved = await c.post(MARKS, json=draft)
    assert saved.status_code == 200, saved.text
    assert "private" not in saved.text
    own = await c.get(path + "/marks")
    assert own.json()[0]["note"] == "private" and "涨" not in own.text
    receipt = MARKS + "/" + draft["operation"]
    state["user"] = "alice"
    assert (await c.get(path + "/marks")).json() == []
    assert (await c.get(receipt)).status_code == 404
    await lib.revoke_purchase("alice", item.id, "bob", "first")
    state["user"] = "bob"
    assert (
        await c.post(MARKS, json={**draft, "operation": str(uuid4())})
    ).status_code == 404
    assert (
        (await c.post(MARKS, json=draft)).json()
        == saved.json()
        == (await c.get(receipt)).json()
    )
    assert (await c.post(MARKS, json={**draft, "note": "changed"})).status_code == 409
    assert (await c.get(path + "/marks")).json() == own.json()


async def test_revision_race_remove_and_pinned_position(api, db):
    from sqlalchemy import select

    from app.infrastructure.models.reading_mark import ReadingMarkRecord as Record

    c, _, services = api
    item, ver = await place_file(
        db, services.library, "alice", "memo.txt", b"a\nb\nccc"
    )
    base = f"{WEB}/materials/{item.id}/versions/"
    path = base + "1"
    page = (
        await c.post(
            path + "/reader", json={"sha256": ver.sha256, "seek": 3, "limit": 2}
        )
    ).json()
    assert page["offset"] == 2 and page["rows"][0]["number"] == 3
    for wrong in [{"seek": 4}, {"seek": 1, "term": "c"}]:
        assert (
            await c.post(path + "/reader", json={"sha256": ver.sha256, **wrong})
        ).status_code in {409, 422}
    index = {"read_id": page["read_id"], "number": 3}
    save = change(action="position", **index)

    async def post(body):
        return await c.post(MARKS, json=body)

    a, b = await asyncio.gather(post(save), post(save))
    assert a.status_code == 200 and a.json() == b.json()
    assert (await post(change(action="position", **index))).status_code == 409
    position = (await post(change(action="position", expected=1, **index))).json()
    assert position["mark_id"] == a.json()["mark_id"] and position["revision"] == 2
    book = await post(change(action="bookmark", **index))
    assert book.status_code == 200
    original = change(action="highlight", start=0, end=3, note="initial", **index)
    mark = (await post(original)).json()["mark_id"]
    edits = [
        change(action="edit", expected=1, mark_id=mark, note=n)
        for n in ["mine", "other"]
    ]
    pair = await asyncio.gather(*(post(d) for d in edits))
    assert sorted(r.status_code for r in pair) == [200, 409]
    current = (await c.get(path + "/marks")).json()
    assert len(current) == 3
    assert next(m["note"] for m in current if m["mark_id"] == mark) == next(
        d["note"] for d, r in zip(edits, pair, strict=True) if r.status_code == 200
    )
    await place_file(
        db, services.library, "alice", "memo.txt", b"changed", base=(item.id, 1)
    )
    assert (await c.get(base + "2/marks")).json() == []
    assert (
        await post(change(action="remove", expected=2, mark_id=mark))
    ).status_code == 200
    assert (await post(original)).json()["revision"] == 1
    assert len((await c.get(path + "/marks")).json()) == 2
    async with db() as session:
        rows = list(await session.scalars(select(Record).filter_by(mark_id=mark)))
        assert len(rows) == 3 and all(row.anchor is None for row in rows)
