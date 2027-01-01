"""An exchanged reference never grants a model access to the whole document."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from intake_support import place_file
from sqlalchemy import update
from test_index_reader_db import deliver_text, published
from test_index_reader_db import engine as engine
from test_library_web_http import INTERNAL, WEB
from test_library_web_http import api as api
from test_library_web_http import db as db

from app.application.errors.exceptions import NotFoundError
from app.domain.user_data import Owner
from app.infrastructure.models.reading_reference import ReadingOfferRecord
from app.infrastructure.repositories.reading_references import resolve
from app.infrastructure.security.user_token import require_user_owner

PATH = WEB + "/reading-references"


async def test_references_check_returned_range_and_individual_source(api, db, engine):
    c, state, services = api
    library = services.library
    content = "private\n甲📈乙".encode()
    item, v = await place_file(
        db,
        library,
        "alice",
        "note.txt",
        content,
        process=True,
        license_="sale",
        attest=True,
    )
    await deliver_text(services, content)
    await published(db)
    holding = await library.purchase("alice", item.id, "bob", "first")
    await library.purchase("alice", item.id, "bob", "second")
    state["user"] = "bob"
    read = await c.post(
        f"{WEB}/materials/{item.id}/versions/1/reader",
        params={"holding_id": holding.id},
        json={"sha256": v.sha256, "term": "乙", "search_id": str(uuid4())},
    )
    assert read.status_code == 200
    req = dict(
        read_id=read.json()["read_id"],
        operation=str(uuid4()),
        number=2,
        start=1,
        end=2,
        purpose="work",
    )
    for invalid in [
        dict(number=1),
        dict(note="personal"),
        dict(end=4),
        dict(start=2),
        dict(end=None),
    ]:
        assert (await c.post(PATH, json=req | invalid)).status_code == 422
    state["user"] = "alice"
    assert (await c.post(PATH, json=req)).status_code == 404
    state["user"] = "bob"
    receipt = await c.post(PATH, json=req)
    assert receipt.status_code == 200 and "no-store" in receipt.headers["cache-control"]
    assert (await c.post(PATH, json=req)).json() == receipt.json()
    assert (await c.post(PATH, json=req | {"purpose": "chat"})).status_code == 409
    ref = receipt.json()["reference"]
    url = INTERNAL + "/reading-references/" + ref
    assert (await c.get(url)).status_code == 401
    services.api.dependency_overrides[require_user_owner] = lambda: Owner(
        subject=state["user"], app=state["service"]
    )
    assert (await c.get(url)).status_code == 403
    state["service"] = "knowbench"
    payload = await c.get(url)
    assert payload.status_code == 200 and "no-store" in payload.headers["cache-control"]
    assert payload.json()["reference"] == ref
    state["user"] = "alice"
    assert (await c.get(url)).status_code == 404
    state["user"] = "bob"
    async with db() as s:
        meta = await resolve(s, "bob", UUID(ref))
        assert (meta.number, meta.start, meta.end, meta.purpose) == (2, 1, 2, "work")
        assert not any(
            token in meta.model_dump_json()
            for token in ["private", "甲", "📈", holding.id]
        )
    await library.revoke_purchase("alice", item.id, "bob", "first")
    with pytest.raises(NotFoundError):
        async with db() as s:
            await resolve(s, "bob", UUID(ref))
    lookup = PATH + "/" + str(req["operation"])
    assert (await c.get(lookup)).json() == receipt.json()
    state["user"] = "alice"
    assert (await c.get(lookup)).status_code == 404
    assert (await c.post(lookup + "/withdraw")).status_code == 404


async def test_withdrawal_expiration_and_replay_do_not_reissue(api, db):
    c, _, services = api
    item, v = await place_file(
        db, services.library, "alice", "note.txt", b"first\nsecond"
    )
    read = await c.post(
        f"{WEB}/materials/{item.id}/versions/1/reader", json={"sha256": v.sha256}
    )
    for withdraw in (False, True):
        req = dict(
            read_id=read.json()["read_id"],
            operation=str(uuid4()),
            number=2,
            purpose="chat",
        )
        row = (await c.post(PATH, json=req)).json()
        ref = UUID(row["reference"])
        if withdraw:
            url = PATH + "/" + str(req["operation"]) + "/withdraw"
            done = (await c.post(url)).json()
            assert done["withdrawn_at"] and (await c.post(url)).json() == done
        else:
            async with db() as s:
                await s.execute(
                    update(ReadingOfferRecord)
                    .filter_by(reference=ref)
                    .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
                )
                await s.commit()
        assert (await c.post(PATH, json=req)).json()["reference"] == str(ref)
        with pytest.raises(NotFoundError):
            async with db() as s:
                await resolve(s, "alice", ref)
