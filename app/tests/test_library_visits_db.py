"""The hall follows an exact item. A reference is never a read grant."""

from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from test_contributions_db import decision, detail, draft, post
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import api as api
from web_transfer import append_entry, upload_entry

from app.application.dto.visit_snapshot import Visitor
from app.application.errors.exceptions import NotFoundError
from app.infrastructure.repositories import visit_position as pos
from app.infrastructure.repositories.visit_bookmarks import OpenVisit

pytestmark = pytest.mark.asyncio
ALICE = Visitor(uuid4(), "local", "alice")
BOB = Visitor(uuid4(), "local", "bob")


@pytest.fixture
def visit(db, monkeypatch):
    monkeypatch.setattr(
        pos, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )

    async def check(page, selectors, person=ALICE):
        body = OpenVisit(
            locale="zh-CN",
            section="hall",
            page=page,
            selectors=selectors,
            operation_id=uuid4(),
        )
        return await pos.inspect_position(person, body.page, body.selectors)

    return check


async def test_material_preview_is_pinned_to_the_owner_and_edition(api, visit, db):
    client, _, _ = api
    source = await upload_entry(client, "confidential.csv")
    material = source["material"]["material_id"]
    keys = dict(material=material, version_no="1")
    await append_entry(client, material, b"user,number\nsecret,3\n")
    first = await visit("library", keys)
    assert first.item and first.item.kind == "material"
    assert first.item.key == await sql(
        db,
        "select id from user_data_version where item_id=:id and version_no=1",
        id=UUID(material),
    )
    assert "confidential" not in str(first)
    key = first.item.key
    checked = await pos.check_followup(ALICE, "material", key, first.holding_id)
    assert checked.revision == sha256(first.revision.encode()).hexdigest()
    assert (checked.kind, checked.key) == ("material", key)
    for person, holding in [(BOB, first.holding_id), (ALICE, None), (ALICE, uuid4())]:
        with pytest.raises(NotFoundError):
            await pos.check_followup(person, "material", key, holding)
    for kind in ("authorization", "delivery", "contribution"):
        with pytest.raises(NotFoundError):
            await pos.check_followup(ALICE, kind, key, first.holding_id)
    second = await visit("library", dict(keys, version_no="2"))
    assert first.item.key != second.item.key and first.revision != second.revision
    assert second == await visit("library", {"material": material})
    with pytest.raises(NotFoundError):
        await visit("library", keys, BOB)
    for more in (
        dict(version_no="3"),
        dict(version_no="0"),
        dict(holding_id=str(uuid4())),
    ):
        with pytest.raises(NotFoundError):
            await visit("library", keys | more)
    assert not await sql(db, "select count(*) from user_data_read")


async def test_contribution_receipt_returns_to_current_revision_without_copy(
    api, visit, db
):
    client, _, _ = api
    form = draft(await upload_entry(client, "confidential.csv"))
    await post(client, form)
    application = form["application"]
    keys = {"application": application}
    receipt = {"operation": form["operation"]}
    before = await visit("contributions", keys)
    assert before == await visit("contributions", receipt)
    assert before.item and before.item.kind == "contribution"
    assert before.item.key == UUID(application)
    for secret in ("confidential", form["body"], form["evidence"], form["title"]):
        assert secret not in str(before)
    await post(client, decision(await detail(client, application)))
    now = await visit("contributions", receipt)
    assert now.revision != before.revision and now.item.key == before.item.key
    check = await pos.check_followup(ALICE, "contribution", before.item.key, None)
    assert check.revision == sha256(now.revision.encode()).hexdigest()
    assert check.revision != sha256(before.revision.encode()).hexdigest()
    with pytest.raises(NotFoundError):
        await pos.check_followup(BOB, "contribution", before.item.key, None)
    for fields in (receipt, keys):
        with pytest.raises(NotFoundError):
            await visit("contributions", fields, BOB)
    with pytest.raises(NotFoundError):
        await visit("contributions", keys | receipt)
    assert not await sql(db, "select count(*) from contribution_event")
    assert await sql(db, "select count(*) from data_case") == 1
