"""Check intake authority, receipts and duplicate handling."""

import asyncio
from uuid import uuid4

from test_classification_admin import editor as editor
from test_classification_admin import grant
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_semantic_admin import install

BASE = "/api/admin/v1/user-data/meaning-imports"


async def fetch(client):
    response = await client.get(BASE)
    assert response.status_code == 200, response.text
    return response.json()


async def account(client):
    sources = (await fetch(client))["sources"]
    assert {s["source"] for s in sources} == {"knowbase.account"}
    return next(
        s
        for s in sources
        if s["purpose"] == "fact_standardization" and s["scope"] == "public"
    )


async def standard(client, actor, db):
    await install(db)
    actor.roles = ("knowbase.standards",)
    await sql(
        db, "INSERT INTO standard_authority(subject,can_draft) VALUES('editor',true)"
    )
    return await account(client)


async def preview(client, selection):
    reply = await client.post(BASE + "/preview", json=selection)
    assert reply.status_code == 200, reply.text
    return reply.json()


def confirm(selection, preview):
    return dict(selection=selection, preview=preview["digest"], operation=str(uuid4()))


async def test_mixed_intake_resume_conflict_only_and_keep_both_receipts(editor, db):
    client, actor = editor
    source = await standard(client, actor, db)
    full = {"permission": source["permission"]}
    expected = await preview(client, full)
    assert len(expected["rows"]) == 104
    assert await sql(db, "SELECT count(*) FROM semantic_import") == 0
    revenue = next(row for row in expected["rows"] if row["code"] == "IS.REVENUE")
    assert "IS.BANK_OPERATING_INCOME" in revenue["similar"]
    selection = full | {
        "lines": [
            {"code": "IS.REVENUE", "digest": revenue["digest"]},
            {"code": "IS.BANK_OPERATING_INCOME", "digest": revenue["digest"]},
            {"code": "BS.TOTAL_ASSETS"},
            {"code": "BS.TOTAL_ASSETS"},
            {"code": "ABSENT"},
        ]
    }
    batch = await preview(client, selection)
    assert [r["status"] for r in batch["rows"]] == [
        "eligible",
        "conflict",
        "eligible",
        "duplicate",
        "missing",
    ]
    submit = confirm(selection, batch)
    done = await client.post(BASE, json=submit)
    assert done.status_code == 200, done.text
    op = submit["operation"]
    receipt = done.json()
    assert receipt["operation"] == op and receipt["preview"] == batch
    assert receipt == (await client.get(f"{BASE}/{op}")).json()
    assert (await fetch(client))["recent"][0]["operation"] == op
    assert await sql(db, "SELECT count(*) FROM semantic_intake") == 2
    follow = full | {"previous": op}
    repair = await preview(client, follow)
    assert [(r["code"], r["status"]) for r in repair["rows"]] == [
        ("IS.BANK_OPERATING_INCOME", "eligible"),
        ("ABSENT", "missing"),
    ]
    second = confirm(follow, repair)
    assert (await client.post(BASE, json=second)).status_code == 200
    nested = full | {"previous": second["operation"]}
    assert (await client.post(BASE + "/preview", json=nested)).status_code == 409
    progress = (await client.get(BASE, params=dict(operation=op))).json()
    assert progress["resolved"] == {"IS.BANK_OPERATING_INCOME": second["operation"]}
    assert [r["code"] for r in (await preview(client, follow))["rows"]] == ["ABSENT"]
    assert await sql(db, "select count(*) from semantic_intake") == 3
    assert receipt == (await client.get(f"{BASE}/{op}")).json()
    repeated = await preview(client, full | {"lines": [{"code": "IS.REVENUE"}]})
    assert repeated["rows"][0]["status"] == "duplicate"
    assert repeated["rows"][0]["original"] == op
    assert await sql(db, "select count(*) from semantic_release") == 1
    assert await sql(db, "select count(*) from outbox_message") == 0


async def test_import_serializes_overlapping_preview_and_rechecks_rights(editor, db):
    client, actor = editor
    source = await standard(client, actor, db)
    choice = {"permission": source["permission"], "lines": [{"code": "IS.REVENUE"}]}
    shown = await preview(client, choice)
    req = confirm(choice, shown)
    other = confirm(choice, shown)

    async def send(data):
        return await client.post(BASE, json=data)

    left, right = await asyncio.gather(send(req), send(req))
    assert left.status_code == right.status_code == 200 and left.json() == right.json()
    assert (await send(other)).status_code == 409
    assert (
        await send(req | {"selection": {"permission": source["permission"]}})
    ).status_code == 409
    overlap = choice | {"lines": [{"code": "IS.TOTAL_REVENUE"}]}
    preview2 = await preview(client, overlap)
    a, b = await asyncio.gather(*(send(confirm(overlap, preview2)) for _ in range(2)))
    assert sorted([a.status_code, b.status_code]) == [200, 409]
    revoked = confirm(
        {"permission": source["permission"]},
        await preview(client, {"permission": source["permission"]}),
    )
    await sql(db, "DELETE FROM standard_authority")
    assert (await send(revoked)).status_code == 403
    assert (await send(req)).status_code == 403
    assert (await client.get(BASE + "/" + req["operation"])).status_code == 403
    assert await sql(db, "select count(*) from semantic_import") == 2
    assert await sql(db, "select count(*) from semantic_intake") == 2
    assert await sql(db, "select count(*) from reading_attempt") == 0
    assert await sql(db, "select count(*) from user_data_fact") == 0


async def test_no_authority_from_role_or_from_public_index(editor, db):
    client, actor = editor
    await install(db)
    assert (await client.get(BASE)).status_code == 403
    await grant(db, "editor")
    desk = await fetch(client)
    assert {s["source"] for s in desk["sources"]} == {
        "knowbase.document",
        "knowlab.slot",
    }
    assert all(s["scope"] == "public" for s in desk["sources"])
    selection = {"permission": desk["sources"][0]["permission"]}
    check = await preview(client, selection)
    assert (
        await client.post(BASE + "/preview", json=selection | {"scope": "personal"})
    ).status_code == 422
    actor.subject = "second"
    await grant(db, "second")
    assert (await client.post(BASE, json=confirm(selection, check))).status_code in (
        403,
        409,
    )
    actor.roles = ("knowbase.intake",)
    assert (await client.get(BASE)).status_code == 403
    assert (await client.post(BASE, json=confirm(selection, check))).status_code == 403
    assert await sql(db, "SELECT count(*) FROM semantic_import") == 0


async def test_explicit_delegation_scopes_original_receipt_and_grant_ends(editor, db):
    client, actor = editor
    source = await standard(client, actor, db)
    space = "organization:" + str(uuid4())
    issue = str(uuid4())
    await sql(
        db,
        """INSERT INTO semantic_mandate(id,space,title,subject,
              source,revision,purpose,valid_from,valid_until)
         VALUES(:id,:space,'Approved group','editor','knowbase.account',
             '2','fact_standardization',
             now()-interval '1 day',now()+interval '1 day')""",
        id=issue,
        space=space,
    )
    assigned = [
        s for s in (await fetch(client))["sources"] if s["scope"] == "organization"
    ]
    assert assigned[0]["context"] != source["context"]
    assert len(assigned) == 1 and assigned[0]["permission"] != source["permission"]
    choice = {
        "permission": assigned[0]["permission"],
        "lines": [{"code": "IS.REVENUE"}],
    }
    request = confirm(choice, await preview(client, choice))
    receipt = await client.post(BASE, json=request)
    assert receipt.status_code == 200, receipt.text
    assert (await preview(client, choice | {"permission": source["permission"]}))[
        "rows"
    ][0]["status"] == "eligible"
    await sql(
        db,
        """insert into semantic_mandate
        select gen_random_uuid(),space,title,subject,source,revision,purpose,
        valid_from,valid_until,null from semantic_mandate""",
    )
    assert not (await fetch(client))["recent"]
    await sql(db, "UPDATE semantic_mandate SET withdrawn_at=now()")
    desk = await fetch(client)
    assert not desk["recent"] and "Approved group" not in str(desk)
    assert (await client.get(BASE + "/" + request["operation"])).status_code in (
        403,
        404,
    )
    assert (await client.post(BASE, json=request)).status_code == 403
    assert await sql(db, "select count(*) from semantic_import") == 1


async def test_conflicting_duplicates_are_quarantined_as_a_set(editor, db):
    client, actor = editor
    source = await standard(client, actor, db)
    lines = [{"code": "IS.REVENUE"}, {"code": "IS.REVENUE", "digest": "d" * 64}]
    choice = {"permission": source["permission"], "lines": lines}
    shown = await preview(client, choice)
    assert [c["status"] for c in shown["rows"]] == ["conflict", "conflict"]
    req = confirm(choice, shown)
    done = await client.post(BASE, json=req)
    assert done.status_code == 200, done.text
    assert (await client.get(BASE + "/" + req["operation"])).json() == done.json()
    assert await sql(db, "SELECT count(*) FROM semantic_intake") == 0
    changed = choice | {"lines": [], "previous": req["operation"]}
    restore = await preview(client, changed)
    assert [(c["code"], c["status"]) for c in restore["rows"]] == [
        ("IS.REVENUE", "eligible")
    ]
    declined = await client.post(
        BASE + "/preview", json=changed | {"lines": [{"code": "BS.TOTAL_ASSETS"}]}
    )
    assert declined.status_code in (409, 422)


async def test_quarantine_once_and_correct_only_unresolved_codes(editor, db):
    client, actor = editor
    source = await standard(client, actor, db)
    choice = {
        "permission": source["permission"],
        "lines": [{"code": "WRONG"}, {"code": "IS.REVENUE", "digest": "d" * 64}],
    }
    original = await preview(client, choice)
    a = confirm(choice, original)
    assert (await client.post(BASE, json=a)).status_code == 200
    same = choice | {"lines": list(reversed(choice["lines"]))}
    already = await preview(client, same)
    assert already["prior"] == a["operation"]
    assert (await client.post(BASE, json=confirm(same, already))).status_code == 409
    resume = choice | {
        "previous": a["operation"],
        "lines": [{"code": "IS.TOTAL_REVENUE", "replaces": "WRONG"}],
    }
    corrected = await preview(client, resume)
    assert corrected["rows"][0]["replaces"] == "WRONG"
    assert corrected["rows"][0]["status"] == "eligible"
    assert (await client.post(BASE, json=confirm(resume, corrected))).status_code == 200
    assert await sql(db, "select count(*) from semantic_import") == 2
    assert await sql(db, "select count(*) from semantic_intake") == 1
    invalid = [
        resume | {"previous": None},
        resume | {"lines": [{"code": "IS.REVENUE", "replaces": "IS.REVENUE"}]},
        resume | {"lines": [{"code": "IS.REVENUE", "replaces": "ABSENT"}]},
    ]
    for bad in invalid:
        assert (await client.post(BASE + "/preview", json=bad)).status_code == 422
    # A late response cannot change the original or publish anything.
    assert (await client.get(BASE + "/" + a["operation"])).json()["preview"] == original


async def test_import_rechecks_source_scope_content_and_tampered_preview(editor, db):
    client, actor = editor
    source = await standard(client, actor, db)
    choice = {"permission": source["permission"], "lines": [{"code": "IS.REVENUE"}]}
    shown = await preview(client, choice)
    attempt = confirm(choice, shown)
    bad = attempt | {"selection": choice | {"lines": [{"code": "IS.TOTAL_REVENUE"}]}}
    assert (await client.post(BASE, json=bad)).status_code == 409
    await sql(
        db, "UPDATE semantic_concept SET label='unapproved' WHERE code='IS.REVENUE'"
    )
    assert (await client.post(BASE, json=attempt)).status_code == 503
    assert await sql(db, "select count(*) from semantic_import") == 0
    assert await sql(db, "select count(*) from semantic_intake") == 0
    assert await sql(db, "select count(*) from outbox_message") == 0


async def test_confirm_prior_row_in_another_batch_without_importing_twice(editor, db):
    client, actor = editor
    source = await standard(client, actor, db)
    basis = {"permission": source["permission"]}
    original = None
    for first in [
        [{"code": "IS.REVENUE"}],
        [{"code": "IS.REVENUE", "digest": "d" * 64}, {"code": "WRONG"}],
    ]:
        selection = basis | {"lines": first}
        command = confirm(selection, await preview(client, selection))
        response = await client.post(BASE, json=command)
        assert response.status_code == 200
        if len(first) == 1:
            original = response.json()["operation"]
    op = command["operation"]
    repairs = basis | {"previous": op}
    check = repairs | {"lines": [{"code": "IS.REVENUE"}]}
    proposed = await preview(client, check)
    assert original is not None
    assert proposed["prior"] is None and proposed["rows"][0]["status"] == "linked"
    assert proposed["rows"][0]["original"] == original
    posted = confirm(check, proposed)
    assert (await client.post(BASE, json=posted)).status_code == 200
    wrong = await preview(client, repairs)
    assert wrong["rows"][0]["code"] == "WRONG"
    assert (await client.post(BASE, json=confirm(repairs, wrong))).status_code == 409
    change = repairs | {"lines": [{"code": "IS.REVENUE", "replaces": "WRONG"}]}
    proposal = await preview(client, change)
    assert proposal["rows"][0]["original"] == original
    link = confirm(change, proposal)
    assert (await client.post(BASE, json=link)).status_code == 200
    progress = (await client.get(BASE, params={"operation": op})).json()
    assert progress["resolved"] == {
        "IS.REVENUE": posted["operation"],
        "WRONG": link["operation"],
    }
    assert (await client.post(BASE, json=confirm(change, proposal))).status_code == 409
    assert await sql(db, "SELECT count(*) FROM semantic_intake") == 1
    assert await sql(db, "SELECT count(*) FROM semantic_import") == 4
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 0
