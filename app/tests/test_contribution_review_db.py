"""Re-check an assigned disclosure, without reading the owner's private assets."""

import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from desk_support import operator
from disposal_support import restrict
from test_access_review_db import ROOT, claim_review, operate
from test_contributions_db import ROOT as MINE
from test_contributions_db import decision, detail, draft, post
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_index_cases_db import browser
from test_library_web_http import WEB
from test_library_web_http import api as api
from test_reading_correction_db import inbox as inbox
from test_standard_publication_db import message, runtime, step
from test_user_data import CSV
from test_user_facts_db import world as world
from web_transfer import append_entry, upload_entry

from app.application.dto.data_desk import Queue
from app.application.errors.exceptions import AppException
from app.domain.security.staff_policy import VERSION
from app.infrastructure.messaging import reading_inbox
from app.infrastructure.repositories import data_desk as desk
from app.infrastructure.repositories.contribution_record import NOTIFY
from app.interfaces.http.internal.owner_amendments import page

pytestmark = pytest.mark.asyncio
DUTY = "knowbase.contribution"
REVIEW = ROOT + "/contributions"


async def proposed(client, db, source, **kw):
    form = draft(source, **kw)
    await post(client, form)
    row = await detail(client, form["application"])
    return form, await submit(client, db, row)


async def submit(client, db, row):
    cmd = decision(row)
    await post(client, cmd)
    return await sql(
        db, "select id from data_case where source_id=:op", op=UUID(cmd["operation"])
    )


async def examiner(db, monkeypatch, name="reviewer"):
    monkeypatch.setattr(
        desk, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )
    return await operator(db, monkeypatch, name, DUTY)


async def inspect(http, case, revision=2):
    res = await http.get(f"{REVIEW}/{case}?revision={revision}")
    assert res.status_code == 200, res.text[:150]
    assert "no-store" in res.headers["cache-control"]
    return res.json()


def review(row, action="approve", **extra):
    return dict(
        operation=str(uuid4()),
        revision=row["revision"],
        submission=row["submission"],
        preview=row["preview"],
        action=action,
        reason="核对公开摘要与许可",
        **extra,
    )


async def resolve(http, case, cmd, status=200):
    res = await http.post(f"{REVIEW}/{case}", json=cmd)
    assert res.status_code == status, res.text[:170]
    return res.json()


async def test_author_may_not_review_and_unassigned_operator_sees_no_copy(
    api, db, monkeypatch
):
    client, _, _ = api
    source = await upload_entry(client, "private-inventory.csv")
    form, case = await proposed(client, db, source)
    other = await examiner(db, monkeypatch)
    actor = await examiner(db, monkeypatch, "alice")
    path = f"{REVIEW}/{case}?revision=1"
    async with browser(db, other) as staff:
        assert (await staff.get(path)).status_code == 404
    with pytest.raises(AppException):
        await claim_review(actor, case)
    await claim_review(other, case)
    async with browser(db, other) as staff:
        row = await inspect(staff, case)
        assert (
            row["disclosure"]
            == (await detail(client, form["application"]))["disclosure"]
        )
        assert "5179" in row["evidence"]
        for private in (
            "alice",
            "personal-secret",
            "private-inventory",
            "object_key",
            "holding_id",
            "download_url",
        ):
            assert private not in str(row)
        assert row["application"] == form["application"] and row["version"] == 1
        assert row["submission"] == 2
        stale = review(row)
        await desk.release_revoked(other, ())
        assert (await staff.get(f"{REVIEW}/{case}?revision=2")).status_code == 404
        await resolve(staff, case, stale, 404)
    assert not await sql(db, "select count(*) from contribution_event")
    assert not await message(db, NOTIFY)


async def test_return_reopens_same_application_on_a_new_edition_only(
    api, db, monkeypatch, inbox
):
    client, _, _ = api
    source = await upload_entry(client, "private-inventory.csv")
    form, case = await proposed(client, db, source)
    key = form["application"]
    actor = await examiner(db, monkeypatch)
    await claim_review(actor, case)
    async with browser(db, actor) as staff:
        row = await inspect(staff, case)
        await resolve(staff, case, review(row, "return"), 422)
        cmd = review(
            row, "return", fields=["source", "version"], materials="补原记录和出处"
        )
        reply = await resolve(staff, case, cmd)
        assert reply == await resolve(staff, case, cmd)
        assert (
            await staff.get(REVIEW + "/receipts/" + cmd["operation"])
        ).json() == reply
        await resolve(staff, case, dict(cmd, reason="不同结论"), 409)
        assert (
            await sql(
                db, "SELECT count(*) FROM outbox_message WHERE topic=:t", t=NOTIFY
            )
            == 1
        )
        event = cmd["operation"]
        mid = await message(db, NOTIFY)
        inbox.drop = True
        with pytest.raises(TimeoutError):
            await runtime(db).consume(mid)
        await step(db, NOTIFY)
        assert inbox.calls == [("GET", event), ("POST", event), ("GET", event)]
        assert await sql(db, "SELECT notice FROM contribution_notice") == "received"

        async def pending(owner="alice", start=None):
            async with db() as session:
                return (await page(owner, session, 1, start)).items

        assert not await pending("bob")
        assert not await pending(None)
        [item] = await pending()
        assert item.item_id == UUID(key)
        assert not await pending(start=uuid4())
        assert item.category == "amendment"
        assert set(item.model_dump()) == {
            "category",
            "item_id",
            "revision",
            "created_at",
        }
        amend = await detail(client, key)
        assert (
            amend["state"] == "correction"
            and amend["advice"][0]["fields"] == cmd["fields"]
        )
        await append_entry(client, form["material"], b"x,y\n2,3")
        update = dict(
            form,
            operation=str(uuid4()),
            revision=amend["revision"],
            version=2,
            body="新版只披露合计。",
        )
        await post(client, update)
        await post(client, dict(update, operation=str(uuid4())), 409)
        [saved] = await pending(start=item.item_id)
        assert saved.revision != item.revision
        edited = await detail(client, key)
        assert edited["previous"]["version"] == 1 and edited["version"] == 2
        assert edited["previous"]["sha256"] != edited["sha256"]
        assert edited["previous"]["disclosure"]["body"] == form["body"]
        await post(client, decision(amend), 409)
        new = await submit(client, db, edited)
        assert new != case
        assert not await pending()
        await resolve(staff, case, review(row), 404)
        await claim_review(actor, new)
        second = await inspect(staff, new)
        assert second["version"] == 2 and second["advice"] == amend["advice"]
        rejected = review(second, "reject")
        await resolve(staff, new, rejected)
        inbox.drop = False
        await step(db, NOTIFY)
        assert inbox.calls[-1] == ("POST", rejected["operation"])
        assert not await pending()
        assert not await message(db, NOTIFY)
        final = await detail(client, key)
        assert final["state"] == "rejected" and len(final["advice"]) == 2
        assert final["advice"][0]["reason"] == rejected["reason"]
    assert not await sql(db, "select count(*) from contribution_event")


async def test_withdrawn_amendment_has_no_pending_item_or_late_new_notice(
    api, db, monkeypatch, inbox
):
    client, _, _ = api
    form, case = await proposed(client, db, await upload_entry(client, "draft.csv"))
    actor = await examiner(db, monkeypatch)
    await claim_review(actor, case)
    async with browser(db, actor) as staff:
        cmd = review(
            await inspect(staff, case), "return", fields=["source"], materials="补出处"
        )
        await resolve(staff, case, cmd)
    row = await detail(client, form["application"])
    await post(client, decision(row, "withdraw"))
    await step(db, NOTIFY)
    assert inbox.calls == [("GET", cmd["operation"])]
    assert await sql(db, "SELECT notice FROM contribution_notice") == "outdated"
    async with db() as session:
        assert not (await page("alice", session, 10)).items


async def test_first_service_visit_is_checked_by_original_number_only(
    api, db, monkeypatch, inbox
):
    client, _, _ = api
    form, case = await proposed(client, db, await upload_entry(client, "later.csv"))
    actor = await examiner(db, monkeypatch)
    await claim_review(actor, case)
    async with browser(db, actor) as staff:
        cmd = review(await inspect(staff, case))
        await resolve(staff, case, cmd)
    event = cmd["operation"]
    request = inbox.request_json

    async def waiting(method, path, *, operation_id, json_body=None):
        if json_body is not None:
            assert json_body["subject"] == form["application"]
            assert json_body["source"] == "contribution" and json_body["version"] == 3
            assert set(json_body) == {
                "event",
                "source",
                "version",
                "subject",
                "issuer",
                "owner",
                "organization",
                "contract",
            }
        ack = await request(
            method, path, operation_id=operation_id, json_body=json_body
        )
        return ack | {"state": "waiting"} if method == "POST" else ack

    monkeypatch.setattr(inbox, "request_json", waiting)
    await step(db, NOTIFY)
    assert await sql(db, "SELECT notice FROM contribution_notice") == "waiting"
    await sql(db, "UPDATE contribution_notice SET check_after=now()")
    async with db() as session:
        assert await reading_inbox.check_waiting(session) == 1
    assert await sql(db, "SELECT notice FROM contribution_notice") == "received"
    assert await sql(db, "SELECT count(*) FROM contribution_event") == 1
    assert inbox.calls == [("GET", event), ("POST", event), ("GET", event)]


async def test_only_one_decision_wins_and_a_withdrawal_never_publishes(
    api, db, monkeypatch
):
    client, _, _ = api
    source = await upload_entry(client, "private.csv")
    form, case = await proposed(client, db, source)
    actor = await examiner(db, monkeypatch)
    await claim_review(actor, case)
    key = form["application"]
    cancel = decision(await detail(client, key), "withdraw")
    async with browser(db, actor) as staff:
        view = await inspect(staff, case)
        command = review(view)
        left, right = await asyncio.gather(
            client.post(MINE, json=cancel), staff.post(f"{REVIEW}/{case}", json=command)
        )
        assert (left.status_code, right.status_code) in ((200, 404), (409, 200))
        approved = right.status_code == 200
        assert (await detail(client, key))["state"] == (
            "approved" if approved else "withdrawn"
        )
        assert await sql(db, "select count(*) from contribution_event") == int(approved)
        assert not await sql(
            db, "select count(*) from data_case where closed_at is null"
        )
        assert (await staff.get(f"{REVIEW}/{case}?revision=2")).status_code == 404
        await resolve(staff, case, review(view), 404)
        assert (
            await staff.get(REVIEW + "/receipts/" + command["operation"])
        ).status_code == right.status_code


async def test_same_edition_revoked_basis_cannot_contribute_name_or_attachment(
    api, db, monkeypatch
):
    client, _, _ = api
    source = await upload_entry(client, "private.csv")
    first, one = await proposed(client, db, source, signature="林舟", attachment=True)
    second, two = await proposed(client, db, source)
    key = first["application"]
    actor = await examiner(db, monkeypatch)
    await claim_review(actor, one)
    await claim_review(actor, two)
    async with browser(db, actor) as staff:
        view = await inspect(staff, one)
        await resolve(staff, one, dict(review(view), operation=first["operation"]), 409)
        assert not await sql(db, "select count(*) from contribution_event")
        assert not await sql(
            db, "select count(*) from contribution_step where feedback is not null"
        )
        other = await inspect(staff, two)
        cmd = review(view)
        a, b = await asyncio.gather(resolve(staff, one, cmd), resolve(staff, one, cmd))
        assert a == b and a["digest"] == view["digest"]
        assert await sql(db, "select count(*) from contribution_event") == 1
        approved = await detail(client, key)
        assert (
            approved["remaining"]["sources"] == 0
            and approved["event"] == cmd["operation"]
        )
        assert approved["disclosure"]["attachment"]["sha256"] == approved["sha256"]
        await post(client, decision(approved, "withdraw"), 409)
        await resolve(staff, two, review(other), 409)
        other = await inspect(staff, two)
        assert other["duplicates"] == 1
        await resolve(staff, two, review(other))
        await post(client, decision(approved, "cancel"), 409)
        before = await detail(client, key)
        assert before["remaining"] == dict(
            sources=1, body=True, attachment=False, signature=False
        )
        stop = decision(before, "cancel")
        receipt = await post(client, stop)
        assert receipt == await post(client, stop)
        assert (await detail(client, key))["event"] == stop["operation"]
        assert receipt["state"] == "withdrawn"
        assert await resolve(staff, one, cmd) == a
        assert await sql(db, "select count(*) from contribution_event") == 3
        assert (
            await sql(
                db, "select count(*) from current_contribution where action='approve'"
            )
            == 1
        )
        body = await detail(client, second["application"])
        assert body["state"] == "approved" and body["remaining"]["sources"] == 0
        assert (
            not body["disclosure"]["attachment"] and not body["disclosure"]["signature"]
        )
        await post(client, decision(body, "cancel"))
        assert not await sql(
            db, "select count(*) from current_contribution where action='approve'"
        )
        assert await sql(db, "select count(*) from contribution_event") == 4
        assert (
            await client.get(f"{WEB}/materials/{first['material']}?version_no=1")
        ).status_code == 200


async def test_approval_rechecks_current_holding_even_with_correct_revision(
    api, db, monkeypatch
):
    client, _, _ = api
    form, case = await proposed(client, db, await upload_entry(client, "private.csv"))
    actor = await examiner(db, monkeypatch)
    await claim_review(actor, case)
    async with browser(db, actor) as staff:
        row = await inspect(staff, case)
        await sql(
            db,
            "update user_data_holding set ended_at=now() where item_id=:item",
            item=UUID(form["material"]),
        )
        await resolve(staff, case, review(row), 409)
        stale = await inspect(staff, case)
        assert "unavailable" in stale["missing"]
        await resolve(staff, case, review(stale), 409)
        await resolve(staff, case, review(stale, "reject"))
        assert not await sql(db, "select count(*) from contribution_event")


async def test_recycle_and_contribution_have_separate_confirmations(
    api, db, monkeypatch
):
    client, _, _ = api
    source = await upload_entry(client, "private.csv")
    material = source["material"]["material_id"]
    removal = f"{WEB}/materials/{material}/removal"
    initial = (await client.get(removal)).json()
    form, case = await proposed(client, db, source, attachment=True)

    async def recycle(preview):
        return await client.post(
            removal, json=dict(operation=operation, preview=preview["preview"])
        )

    operation = str(uuid4())
    assert (await recycle(initial)).status_code == 409
    pending = (await client.get(removal)).json()
    assert "contribution_review" in pending["versions"][0]["effects"]
    actor = await examiner(db, monkeypatch)
    await claim_review(actor, case)
    async with browser(db, actor) as staff:
        await resolve(staff, case, review(await inspect(staff, case)))
    assert (await recycle(pending)).status_code == 409
    current = (await client.get(removal)).json()
    assert "contribution" in current["versions"][0]["effects"]
    assert (await recycle(current)).status_code == 200
    route = f"{WEB}/recycle/{operation}"
    plan = (await client.get(route)).json()["clearance"]
    assert plan["versions"] == [
        dict(version=1, effect="release", reasons=["contribution"])
    ]
    approved = await detail(client, form["application"])
    assert approved["state"] == "approved"
    await post(client, decision(approved, "cancel"))
    assert (
        await client.post(
            route,
            json=dict(
                operation=str(uuid4()),
                action="clear",
                revision=1,
                preview=plan["preview"],
            ),
        )
    ).status_code == 409
    assert (await client.get(route)).json()["clearance"]["versions"][0][
        "effect"
    ] == "erase"
    assert not await sql(db, "select count(*) from disposal_step")


async def test_queue_reports_only_submitted_fields_and_history_stays_on_last_submission(
    api, db, monkeypatch
):
    client, _, _ = api
    source = await upload_entry(client, "private.csv")
    form, case = await proposed(client, db, source, signature="文刊", attachment=True)
    actor = await examiner(db, monkeypatch)
    mine = await examiner(db, monkeypatch, "alice")
    outsider = await examiner(db, monkeypatch, "backup")
    query = Queue(
        action="queue", view="available", policy=VERSION, nonce="q" * 32, term="五月"
    )
    assert not (await operate(mine, query)).count
    result = await operate(actor, query)
    assert result.count == 1
    card = result.items[0]
    assert (
        card.kind == "contribution"
        and card.id == case
        and card.filing.signature == "文刊"
    )
    assert (
        card.filing.title == form["title"]
        and card.filing.media
        and str(card.filing.application) == form["application"]
    )
    assert all(
        v not in str(card) for v in ("private.csv", "5179", form["body"], "alice")
    )
    assert not (
        await operate(actor, query.model_copy(update=dict(term="private")))
    ).count
    assert (
        await operate(actor, query.model_copy(update=dict(term=form["application"])))
    ).count == 1
    await claim_review(actor, case)
    route = REVIEW + "?state=correction"
    async with browser(db, actor) as staff:
        row = await inspect(staff, case)
        cmd = review(row, "return", fields=["title"], materials="补题名")
        await resolve(staff, case, cmd)
        assert not (await operate(actor, query)).count
        await post(
            client,
            dict(form, operation=str(uuid4()), revision=3, title="未提交的新标题"),
        )
        seen = await staff.get(route)
        assert seen.status_code == 200, seen.text[:170]
        (item,) = seen.json()["items"]
        assert item["operation"] == cmd["operation"] and item["title"] == form["title"]
        assert "未提交" not in str(item) and "5179" not in str(item)
        assert (await staff.get(REVIEW + "?state=approved")).json()["items"] == []
    async with browser(db, outsider) as other:
        assert not (await other.get(route)).json()["items"]
        assert (
            await other.get(REVIEW + "/receipts/" + cmd["operation"])
        ).status_code == 404


async def test_attachment_rechecks_after_storage_and_logs_only_delivery(
    api, db, monkeypatch
):
    client, _, services = api
    source = await upload_entry(client, "personal-secret.csv")
    form, case = await proposed(client, db, source, attachment=True)
    _, plain = await proposed(client, db, source)
    actor = await examiner(db, monkeypatch)
    await claim_review(actor, case)
    await claim_review(actor, plain)
    lib = services.library
    count = "select count(*) from user_data_read where reading->>'kind'='contribution'"
    async with browser(db, actor, library=lib) as staff:

        async def open_copy(number):
            row = await inspect(staff, number)
            url = f"{REVIEW}/{number}/attachment?revision=2&preview={row['preview']}"
            return url, await staff.get(url)

        _, denied = await open_copy(plain)
        assert denied.status_code == 404
        url, ok = await open_copy(case)
        assert ok.status_code == 200 and ok.content == CSV
        assert "personal" not in str(ok.headers)
        assert (
            ok.headers["x-content-type-options"] == "nosniff"
            and ok.headers["cache-control"] == "no-store"
        )
        assert await sql(db, count) == 1
        assert (await staff.get(url[:-64] + "0" * 64)).status_code == 409
        current = await detail(client, form["application"])
        read = lib.verified_blob

        async def interrupted(v):
            data = await read(v)
            await post(client, decision(current, "withdraw"))
            return data

        monkeypatch.setattr(lib, "verified_blob", interrupted)
        late = await staff.get(url)
        assert late.status_code == 404 and CSV not in late.content
        assert await sql(db, count) == 1


async def test_version_disabled_mid_review_blocks_attachment_and_approval(
    api, db, monkeypatch
):
    client, _, services = api
    form, case = await proposed(
        client, db, await upload_entry(client, "private.csv"), attachment=True
    )
    actor = await examiner(db, monkeypatch)
    await claim_review(actor, case)
    async with browser(db, actor, library=services.library) as staff:
        old = await inspect(staff, case)
        await restrict(db, services.library, form["material"])
        await resolve(staff, case, review(old), 409)
        current = await inspect(staff, case)
        assert "unavailable" in current["missing"]
        await resolve(staff, case, review(current), 409)
        url = f"{REVIEW}/{case}/attachment?revision=2&preview={current['preview']}"
        assert (await staff.get(url)).status_code == 404
        assert not await sql(db, "select count(*) from contribution_event")
