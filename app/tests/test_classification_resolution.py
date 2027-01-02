"""A published name change leaves confirmed terms pinned. New uses recheck."""

from uuid import uuid4

from test_classification_admin import BASE, add, grant
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_user_resolution_db import ALICE, annual, refused
from test_user_resolution_db import world as world


async def change_bank(editor, db, **updates):
    c, who = editor
    overview = (await c.get(BASE)).json()
    node = next(
        i for i in overview["definition"]["industries"] if i["code"] == "ind_0021"
    )
    req = {
        **add(),
        "base": overview["revision"],
        "node": {**node, "kind": "industry", **updates},
    }
    assert (await c.post(BASE + "/draft", json=req)).status_code == 200
    preview = (await c.get(BASE + "/preview/" + req["operation"])).json()
    result = await c.post(
        BASE + "/publish",
        json=dict(
            operation=str(uuid4()), change=req["operation"], preview=preview["digest"]
        ),
    )
    assert result.status_code == 200


async def test_changed_or_unissued_industry_cannot_create_confirmation(
    world, editor, db
):
    await grant(db, editor[1].subject)
    original = await world.resolve(
        [annual(count=1, industry="ind_0021", classification_revision=1)]
    )
    key = original.items[0].key.as_dict()

    async def confirm(item):
        return await world.resolver.confirm(
            ALICE, "knowbench", "description", [{"key": item}], {}
        )

    await change_bank(editor, db, label="商业银行")
    await refused(confirm(key), 409, "classification_changed")
    await refused(
        confirm({**key, "industry": "ind_9999", "classification_revision": 2}),
        422,
        "classification_invalid",
    )
    assert await sql(db, "select count(*) from user_data_confirmation") == 0


async def test_original_confirmation_survives_rename_but_not_withdrawal(
    world, editor, db
):
    await grant(db, editor[1].subject)
    original = await world.resolve(
        [annual(count=1, industry="ind_0021", classification_revision=1)]
    )
    item = dict(key=original.items[0].key.as_dict(), need_key="annual")
    accepted, _ = await world.resolver.confirm(
        ALICE,
        "knowbench",
        "description",
        [item],
        {},
        resolution_id=original.id,
        revision=original.revision,
        task_ref="pinned",
    )

    async def retrieve():
        return await world.resolver.check_confirmation("knowfeed", accepted.id, ALICE)

    async def refresh():
        return await world.resolver.refresh_mine(ALICE, "knowbench", original.id)

    await change_bank(editor, db, label="商业银行")
    assert (await retrieve()).items[0]["key"] == item["key"]
    assert (await refresh()).revision == original.revision
    await change_bank(editor, db, active=False)
    await refused(retrieve(), 409, "classification_changed")
    await refused(refresh(), 409, "classification_changed")
    original_list = await world.resolver.get_resolution(
        ALICE, "knowbench", original.id, original.revision
    )
    assert original_list.items[0].key.as_dict() == item["key"]
    assert await sql(db, "select count(*) from user_data_confirmation") == 1


async def test_same_need_name_does_not_extend_original_authorization(world):
    bank = annual(count=1, industry="ind_0021", classification_revision=1)
    original = await world.resolve([bank])
    confirm, _ = await world.resolver.confirm(
        ALICE,
        "knowbench",
        "description",
        [{"key": original.items[0].key.as_dict(), "need_key": bank.key}],
        {},
        resolution_id=original.id,
        revision=original.revision,
        task_ref="same-name",
    )
    changed = await world.resolver.revise_needs(
        ALICE, "knowbench", original.id, [annual(count=1)]
    )
    _, eligible = await world.resolver.confirmed_for_run(
        "knowbench", ALICE, confirm.id, "same-name", original.id, changed.revision
    )
    assert bank.key not in {key for key, _ in eligible}
