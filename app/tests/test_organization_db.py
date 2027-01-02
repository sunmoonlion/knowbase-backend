"""Personal organization is an independent, explicit release of a reading."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from disposal_support import remove_from_web
from intake_support import place_file
from sqlalchemy.exc import IntegrityError
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_index_reader_db import deliver_text, text_source
from test_library_web_http import WEB
from test_library_web_http import api as api

from app.domain.organization_delivery import Offer
from app.infrastructure.external import organization_turn
from app.infrastructure.models.auth import AuthUser

ORGANIZATION = WEB + "/organization"


async def test_processing_does_not_opt_in_or_retroactively_organize(api):
    client, _, _ = api
    await text_source(api)
    response = await client.get(ORGANIZATION)
    assert response.status_code == 200
    state = response.json()
    assert state["automatic"] is None
    assert state["orders"] == []


async def test_preview_rejects_inverted_excerpt_before_requesting_a_quote(api):
    client, _, _ = api
    path, original = await text_source(api)
    invalid = dict(
        material=path.split("/materials/")[1].split("/")[0],
        version=1,
        original=original["sha256"],
        first=2,
        last=1,
    )
    response = await client.post(ORGANIZATION + "/preview", json=invalid)
    assert response.status_code == 422


async def personal(db, api, monkeypatch):
    async with db() as s, s.begin():
        s.add(
            AuthUser(
                subject="alice",
                issuer="https://identity.test",
                surface="web",
                organization="test",
                active=True,
            )
        )
    calls = []

    async def quote(request):
        calls.append(request)
        return Offer(
            basis="1" * 64,
            role="executor",
            version="1",
            connection="local",
            provider="trial",
            model="local",
            destination="https://model.test/v1/responses",
            maximum="1.000000",
            estimate="0.500000",
            price_as_of="2026-12-01",
            currency="CNY",
            payer="personal_external",
        )

    monkeypatch.setattr(organization_turn, "quote", quote)
    return calls


async def selected(api):
    path, original = await text_source(api)
    return dict(
        material=path.split("/materials/")[1].split("/")[0],
        version=1,
        original=original["sha256"],
        first=1,
        last=1,
    )


async def approved(client, terms, *, cap="1", revision=0):
    response = await client.post(ORGANIZATION + "/preview", json=terms)
    assert response.status_code == 200, response.text
    auto = "source" in terms
    choice = (
        dict(action="enable", scope=terms, revision=revision)
        if auto
        else dict(action="manual", selection=terms)
    )
    return dict(
        **choice, basis=response.json()["basis"], ceiling=cap, operation=str(uuid4())
    )


async def act(client, body, expect=200):
    result = await client.post(ORGANIZATION + "/actions", json=body)
    assert result.status_code == expect, result.text
    return result.json()


async def test_manual_quote_does_not_release_text_and_approval_recovers_once(
    db, api, monkeypatch
):
    client, who, _ = api
    calls = await personal(db, api, monkeypatch)
    selection = await selected(api)
    who["user"] = "other"
    assert (
        await client.post(ORGANIZATION + "/preview", json=selection)
    ).status_code == 404
    who["user"] = "alice"
    decision = await approved(client, selection)
    assert (
        len(calls) == 1
        and calls[0].characters == 7
        and "price" not in calls[0].model_dump_json()
    )
    await act(client, {**decision, "ceiling": "0.9"}, 409)
    await act(client, {**decision, "selection": {**selection, "last": 2}}, 409)
    assert await sql(db, "SELECT count(*) FROM organization_work") == 0
    first, second = await asyncio.gather(*(act(client, decision) for _ in range(2)))
    assert first == second and first["work"] == decision["operation"]
    await act(client, {**decision, "ceiling": "2"}, 409)
    await act(client, {**decision, "operation": str(uuid4())}, 409)
    path = ORGANIZATION + "/receipts/" + first["operation"]
    assert (await client.get(path)).json() == first
    assert (
        await sql(db, "SELECT count(*) FROM organization_work WHERE state='queued'")
        == 1
    )
    assert (
        await sql(db, "SELECT count(*) FROM user_data_read WHERE app='knowbench'") == 0
    )
    who["user"] = "other"
    assert (await client.get(path)).status_code == 404
    assert (await client.get(ORGANIZATION)).json()["orders"] == []


async def test_new_acquisitions_only_and_disable_stops_unissued_work(
    db, api, monkeypatch
):
    client, _, services = api
    await personal(db, api, monkeypatch)
    item, _ = await place_file(
        db, services.library, "alice", "prior.txt", b"prior", process=True
    )
    setting = await approved(client, dict(source="upload", first=1, last=2))
    enabled = await act(client, setting)
    assert enabled["revision"] == 1
    await deliver_text(services, b"prior")
    assert await sql(db, "SELECT count(*) FROM organization_work") == 0
    services.clock.now = datetime.now(UTC)
    await place_file(
        db,
        services.library,
        "alice",
        "prior.txt",
        b"later",
        base=(item.id, 1),
        process=True,
    )
    await deliver_text(services, b"later")
    services.clock.now = datetime.now(UTC)
    await place_file(db, services.library, "alice", "another.txt", b"not ready")
    overview = (await client.get(ORGANIZATION)).json()
    assert len(overview["orders"]) == 2
    assert {r["version"] for r in overview["orders"]} == {1, 2}
    assert not any(
        r["version"] == 1 and r["material"] == item.id for r in overview["orders"]
    )
    disable = dict(action="disable", operation=str(uuid4()), revision=1)
    await act(client, {**disable, "revision": 0}, 409)
    assert (await act(client, disable))["revision"] == 2
    assert await act(client, setting) == enabled
    services.clock.now = datetime.now(UTC)
    await place_file(db, services.library, "alice", "stopped.txt", b"stopped")
    overview = (await client.get(ORGANIZATION)).json()
    assert overview["automatic"] is None and overview["revision"] == 2
    assert [r["state"] for r in overview["orders"]] == ["stopped", "stopped"]


async def pump(db):
    from app.infrastructure.repositories.organization_delivery import pump

    return await pump(db, limit=4)


async def latest(client, work):
    res = await client.get(ORGANIZATION, params={"work": str(work)})
    assert res.status_code == 200, res.text
    return res.json()["orders"][0]


def report(order, task, *, state="queued", items=None):
    from app.domain.organization_delivery import Result

    measured = state == "ready"
    return Result.model_validate(
        dict(
            state=state,
            revision=order.revision,
            approval=order.approval,
            task_id=task,
            operation_id=order.operation_id,
            request_time=datetime(2027, 1, 1, tzinfo=UTC),
            attempt_id=uuid4() if measured else None,
            provider="trial",
            model="local",
            currency="CNY",
            maximum="1.000000",
            meter="measured" if measured else "not_called",
            tokens={
                "input": 3,
                "cached_input": 0,
                "cache_write": 0,
                "output": 1,
                "total": 4,
            }
            if measured
            else None,
            estimated="0.220000" if measured else None,
            candidates=dict(items=items, missing=["dates"]) if measured else None,
        )
    )


async def due(db, work=None):
    await sql(
        db,
        "UPDATE organization_work SET next_check=clock_timestamp() "
        "WHERE next_check IS NOT NULL AND (CAST(:work AS uuid) IS NULL OR id=:work)",
        work=work,
    )


async def test_concurrent_cap_uncertain_delivery_and_original_receipt_only(
    db, api, monkeypatch
):
    from app.application.errors.exceptions import GatewayTimeoutError

    client, _, services = api
    await personal(db, api, monkeypatch)
    await act(client, await approved(client, dict(source="upload", first=1, last=7)))
    for n in range(2):
        body = f"data {n}".encode()
        services.clock.now = datetime.now(UTC)
        await place_file(db, services.library, "alice", "note.txt", body, process=True)
        await deliver_text(services, body)
    sent, looked = [], []
    task = uuid4()

    async def uncertain(order):
        sent.append(order)
        assert order.pin.first == order.pin.last == 1
        assert (
            await sql(
                db, "SELECT sum(held) FROM organization_work WHERE sent_at IS NOT NULL"
            )
            == 1
        )
        raise GatewayTimeoutError()

    async def lookup(operation):
        looked.append(operation)
        return report(sent[0], task, state="failed")

    monkeypatch.setattr(organization_turn, "send", uncertain)
    monkeypatch.setattr(organization_turn, "lookup", lookup)
    await asyncio.gather(pump(db), pump(db))
    overview = (await client.get(ORGANIZATION)).json()
    assert len(sent) == 1 and looked == []
    assert sorted((r["state"], r["reason"]) for r in overview["orders"]) == [
        ("paused", "limit_reached"),
        ("unconfirmed", "check_original"),
    ]
    assert overview["automatic"]["held"] == "1.000000"
    # This paused version can still run if the first reservation is released.
    paused = next(r for r in overview["orders"] if r["state"] == "paused")
    original = await sql(
        db,
        "SELECT sha256 FROM user_data_version WHERE item_id=:material AND version_no=1",
        material=paused["material"],
    )
    selection = dict(
        material=paused["material"], version=1, original=original, first=1, last=1
    )
    await act(client, await approved(client, selection), 409)
    assert await sql(db, "SELECT count(*) FROM organization_work") == 2
    assert await sql(db, "SELECT count(*) FROM organization_action") == 1
    assert len(sent) == 1 and not looked
    await act(client, dict(action="disable", operation=str(uuid4()), revision=1))
    await due(db)
    await pump(db)
    assert len(sent) == 1 and looked == [sent[0].operation_id]
    work = await latest(client, sent[0].operation_id)
    assert work["task"] == str(task) and work["state"] == "failed"
    assert work["result"]["meter"] == "not_called"
    assert await sql(db, "SELECT sum(held) FROM organization_work") == 0
    # An explicit stop cancels the automatic match. A new choice is now possible.
    await act(client, await approved(client, selection))
    assert await sql(db, "SELECT count(*) FROM organization_work") == 3


async def test_no_release_after_withdrawal_before_dispatch_or_after_source_loss(
    db, api, monkeypatch
):
    client, _, services = api
    await personal(db, api, monkeypatch)
    selection = await selected(api)
    sent = []

    async def send(order):
        sent.append(order)
        return report(order, uuid4())

    monkeypatch.setattr(organization_turn, "send", send)
    first = await act(client, await approved(client, selection))
    await act(
        client, dict(action="withdraw", work=first["work"], operation=str(uuid4()))
    )
    second = await act(client, await approved(client, selection))
    await remove_from_web(client, selection["material"])
    await pump(db)
    assert not sent
    assert (await latest(client, first["work"]))["withdrawn"]
    stopped = await latest(client, second["work"])
    assert stopped["state"] == "stopped" and stopped["withdrawn"]
    assert await sql(db, "SELECT sum(held) FROM organization_work") == 0


async def start_manual(db, api, monkeypatch, *, selection=None):
    from types import SimpleNamespace

    from app.interfaces.endpoints import organization

    client, who, _ = api
    if selection is None:
        await personal(db, api, monkeypatch)
        selection = await selected(api)
        api[2].api.include_router(organization.internal, prefix="/api")
    choice = await approved(client, selection)
    receipt = await act(client, choice)
    task = uuid4()
    posted = []

    async def send(order):
        posted.append(order)
        return report(order, task)

    monkeypatch.setattr(organization_turn, "send", send)
    await asyncio.gather(pump(db), pump(db))
    assert len(posted) == 1
    assert (await latest(client, receipt["work"]))["state"] == "pending"
    api[2].api.dependency_overrides[organization.require_organization_service] = (
        lambda: SimpleNamespace(caller=who["service"])
    )
    who["service"] = "knowbench"
    order = posted[0]
    request = dict(
        purpose="library-organize",
        order=order.model_dump(mode="json"),
        task_id=str(task),
    )
    return order, task, request


async def read(client, request, expect=200):
    result = await client.post(
        "/api/internal/v1/library-organization/excerpt", json=request
    )
    assert result.status_code == expect, result.text
    return result.json()


def organization_answer(monkeypatch, order, task):
    async def final(operation):
        assert operation == order.operation_id
        return report(
            order,
            task,
            state="ready",
            items=[
                dict(kind="summary", value="Price", line=1),
                dict(kind="entity", value="A", line=1),
                dict(kind="topic", value="Markets", line=1),
                dict(kind="relation", left="A", value="has", right="price", line=1),
            ],
        )

    monkeypatch.setattr(organization_turn, "lookup", final)


async def test_agent_cannot_expand_read_or_reread_after_revocation(
    db, api, monkeypatch
):
    client, who, _ = api
    order, task, request = await start_manual(db, api, monkeypatch)
    who["service"] = "knowfeed"
    await read(client, request, 403)
    who["service"] = "knowbench"
    await read(client, {**request, "task_id": str(uuid4())}, 403)
    await read(client, {**request, "purpose": "training"}, 422)
    pin = order.pin.model_dump(mode="json")
    altered = {**order.model_dump(mode="json"), "pin": {**pin, "last": 2}}
    await read(client, {**request, "order": altered}, 403)
    assert (
        await sql(db, "SELECT count(*) FROM user_data_read WHERE app='knowbench'") == 0
    )
    a, b = await asyncio.gather(read(client, request), read(client, request))
    assert a == b and a["text"] == "price A"
    assert (
        await sql(db, "SELECT count(*) FROM user_data_read WHERE app='knowbench'") == 1
    )
    assert "price A" not in str(
        await sql(db, "SELECT reading FROM user_data_read WHERE app='knowbench'")
    )
    withdraw = dict(
        action="withdraw", operation=str(uuid4()), work=str(order.operation_id)
    )
    who["user"] = "another"
    await act(client, withdraw, 404)
    who["user"] = "alice"
    await act(client, withdraw)
    await read(client, request, 403)
    organization_answer(monkeypatch, order, task)
    await due(db)
    await pump(db)
    result = await latest(client, order.operation_id)
    assert (
        result["withdrawn"] and result["state"] == "ready" and not result["candidates"]
    )
    assert await sql(db, "SELECT candidates IS NULL FROM organization_work")
    assert result["result"]["estimated"] == "0.220000"
    assert (
        await sql(db, "SELECT count(*) FROM user_data_read WHERE app='knowbench'") == 1
    )


async def test_choose_individual_evidence_against_current_revision_and_version(
    db, api, monkeypatch
):
    client, _, services = api
    order, task, request = await start_manual(db, api, monkeypatch)
    await read(client, request)
    organization_answer(monkeypatch, order, task)
    await due(db)
    await pump(db)
    work = str(order.operation_id)
    result = await latest(client, work)
    assert result["current"] and result["evidence"] == {"1": "price A"}
    assert result["candidates"]["missing"] == ["dates"]
    await read(client, request, 403)

    def change(action, n, revision, **terms):
        return dict(
            action=action,
            operation=str(uuid4()),
            work=work,
            position=n,
            revision=revision,
            **terms,
        )

    adopt = change("adopt", 0, 0)
    saved = await act(client, adopt)
    await act(client, change("discard", 1, 0), 409)
    await act(client, change("discard", 0, 1), 409)
    edited = dict(kind="entity", value="Issuer A", line=1)
    await act(client, change("edit", 1, 1, replacement={**edited, "line": 2}), 409)
    await act(client, change("edit", 1, 1, replacement=edited))
    await act(client, change("discard", 2, 2))
    assert await act(client, adopt) == saved
    same = await latest(client, work)
    assert same["revision"] == 3 and same["candidates"] == result["candidates"]
    assert [r["adopted"] and r["adopted"]["value"] for r in same["decisions"]] == [
        "Price",
        "Issuer A",
        None,
    ]
    await place_file(
        db,
        services.library,
        "alice",
        "document.txt",
        b"other",
        base=(str(order.pin.material), 1),
    )
    stale = await latest(client, work)
    assert not stale["current"] and stale["decisions"] == same["decisions"]
    await act(client, change("adopt", 3, 3), 409)
    assert (
        await sql(
            db, "SELECT count(*) FROM organization_action WHERE position IS NOT NULL"
        )
        == 3
    )


async def test_preview_shows_only_permitted_lines_and_scoped_future_versions(
    db, api, monkeypatch
):
    client, who, services = api
    await personal(db, api, monkeypatch)
    selection = await selected(api)
    data = await client.post(ORGANIZATION + "/preview", json=selection)
    assert data.status_code == 200 and data.json()["excerpt"] == "price A"
    assert "price B" not in data.text
    scope = dict(source="upload", material=selection["material"], first=1, last=4)
    who["user"] = "other"
    assert (await client.post(ORGANIZATION + "/preview", json=scope)).status_code == 404
    who["user"] = "alice"
    await act(client, await approved(client, scope))
    services.clock.now = datetime.now(UTC)
    material = selection["material"]
    assert isinstance(material, str)
    await place_file(db, services.library, "alice", "unrelated.txt", b"unrelated")
    assert not (await client.get(ORGANIZATION)).json()["orders"]
    await place_file(
        db,
        services.library,
        "alice",
        "document.txt",
        b"next",
        base=(material, 1),
        process=True,
    )
    await deliver_text(services, b"next")
    history = (await client.get(ORGANIZATION)).json()
    [queued] = history["orders"]
    assert queued["name"] == "document.txt" and queued["version"] == 2
    assert history["automatic"]["scope"] == scope
    assert (
        await client.post(ORGANIZATION + "/preview", json={**scope, "source": "output"})
    ).status_code == 422


async def test_receipt_waits_for_bill_without_losing_results_or_sending_again(
    db, api, monkeypatch
):
    client, who, _ = api
    order, task, request = await start_manual(db, api, monkeypatch)
    excerpt = await read(client, request)
    checked = []
    measured = report(
        order, task, state="ready", items=[dict(kind="summary", value="Price", line=1)]
    )

    async def lookup(operation):
        assert operation == order.operation_id
        checked.append(operation)
        if len(checked) == 1:
            return measured
        if len(checked) == 2:
            raise ValueError("unexpected calculation error")
        if len(checked) == 3:
            # A malformed downstream acknowledgement is a contract error.
            return type(measured).model_validate(
                {**measured.model_dump(), "billing_reference": uuid4()}
            )
        return measured.model_copy(update={"billing_reference": measured.attempt_id})

    async def forbid(*_):
        raise AssertionError("Already sent")

    monkeypatch.setattr(organization_turn, "lookup", lookup)
    monkeypatch.setattr(organization_turn, "send", forbid)
    material = str(order.pin.material)
    mine = f"{WEB}/my-reads?material_id={material}&version_no={order.pin.version}"
    owner = f"{WEB}/materials/{material}/reads?version_no={order.pin.version}"

    async def bill(path):
        page = await client.get(path)
        assert page.status_code == 200
        [row] = page.json()["items"]
        assert row["receipt_id"] == excerpt["receipt"] and row["mine"]
        assert row["reading"]["task"] == str(task)
        return row["reading"]["bill"]

    for step in range(4):
        await due(db)
        if step == 1:
            with pytest.raises(ValueError, match="unexpected calculation error"):
                await pump(db)
        else:
            await pump(db)
        job = await latest(client, order.operation_id)
        assert job["state"] == "ready" and job["evidence"] == {"1": "price A"}
        assert job["result"]["estimated"] == "0.220000"
        if step < 3:
            assert await bill(mine) is None
    assert len(checked) == 4
    assert job["result"]["billing_reference"] == str(measured.attempt_id)
    confirmed = dict(currency="CNY", billing_reference=str(measured.attempt_id))
    assert await bill(mine) == await bill(owner) == confirmed
    who["user"] = "another"
    assert (await client.get(mine)).json()["items"] == []
    assert (await client.get(owner)).status_code == 404
    who["user"] = "alice"
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 1
    await due(db)
    assert await pump(db) == 0
    assert await latest(client, order.operation_id) == job
    # Evidence with a mismatched task, reference or edition is never a bill.
    with pytest.raises(IntegrityError, match="organization_bill_attempt"):
        await sql(
            db,
            "UPDATE organization_work SET result=result || "
            "jsonb_build_object('billing_reference', CAST(:wrong AS text))",
            wrong=str(uuid4()),
        )
    assert await bill(mine) == confirmed
    for field in ("task_id", "operation_id"):
        for value in (str(uuid4()), job["result"][field]):
            await sql(
                db,
                "UPDATE organization_work SET result=result || jsonb_build_object("
                "CAST(:field AS text),CAST(:value AS text))",
                field=field,
                value=value,
            )
            expected = confirmed if value == job["result"][field] else None
            assert await bill(mine) == expected
    await sql(db, "UPDATE user_data_read SET sha256=repeat('b',64)")
    assert await bill(mine) is None


async def test_cleared_turn_retains_receipts_without_candidates_or_personal_edits(
    api, db, monkeypatch
):
    from app.infrastructure.repositories.clearance_steps import advance

    client, _, services = api
    order, task, request = await start_manual(db, api, monkeypatch)
    excerpt = await read(client, request)
    work = str(order.operation_id)
    measured = report(
        order, task, state="ready", items=[dict(kind="summary", value="Price", line=1)]
    )
    checks = []

    async def lookup(operation):
        assert operation == order.operation_id
        checks.append(operation)
        if len(checks) == 1:
            return measured
        return measured.model_copy(update={"billing_reference": measured.attempt_id})

    monkeypatch.setattr(organization_turn, "lookup", lookup)
    await due(db)
    await pump(db)
    saved = await act(
        client,
        dict(
            action="edit",
            operation=str(uuid4()),
            work=work,
            position=0,
            revision=0,
            replacement=dict(kind="summary", value="Private correction", line=1),
        ),
    )
    removed = await remove_from_web(client, order.pin.material)
    route = f"{WEB}/recycle/{removed['record']}"
    info = (await client.get(route)).json()
    decision = await client.post(
        route,
        json=dict(
            operation=str(uuid4()),
            action="clear",
            revision=1,
            preview=info["clearance"]["preview"],
        ),
    )
    assert decision.status_code == 200, decision.text
    await advance(db, services.library.objects, services.library.now())
    assert (
        await sql(db, "SELECT state FROM disposal_step WHERE part='cache'") == "cleared"
    )
    assert await sql(db, "SELECT candidates IS NULL FROM organization_work")
    archived = await latest(client, work)
    assert archived["result"]["attempt_id"] == str(measured.attempt_id)
    assert (
        not archived["candidates"]
        and not archived["decisions"]
        and not archived["evidence"]
    )
    assert await sql(
        db,
        """SELECT a.adopted IS NULL AND s.part='derivatives' AND s.state='cleared'
             AND s.edition=w.version_id FROM organization_action a
           JOIN organization_work w ON w.id=a.work
           JOIN disposal_step s ON s.operation=a.cleared_by WHERE a.action='edit'""",
    )
    receipt = await client.get(ORGANIZATION + "/receipts/" + saved["operation"])
    assert receipt.status_code == 200 and receipt.json() == saved
    await due(db)
    await pump(db)
    assert len(checks) == 2
    assert (await latest(client, work))["result"]["billing_reference"] == str(
        measured.attempt_id
    )
    history = await client.get(WEB + "/my-reads")
    [event] = history.json()["items"]
    assert event["receipt_id"] == excerpt["receipt"]
    assert event["reading"]["bill"]["billing_reference"] == str(measured.attempt_id)
    await read(client, request, 403)
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 1
