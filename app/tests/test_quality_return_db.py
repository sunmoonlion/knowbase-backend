"""A return locates the exact source. It authorizes neither work nor access."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from original_sample import report_origin
from reading_support import choose
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import INTERNAL
from test_library_web_http import api as api
from test_quality_acceptance_db import ROOT, records, reviewer
from test_reading_retry_db import failed
from test_user_facts_db import world as world
from web_transfer import save, stage

from app.application.dto.data_desk import Context, Inspect
from app.application.errors.exceptions import ServiceUnavailableError
from app.domain.personal_table import TableWindow
from app.domain.processing_order import HandoffItem
from app.domain.security import Principal
from app.domain.user_data import UserDataError
from app.infrastructure.external import supply_desk


async def uploaded(api):
    client, _, service = api
    item = await stage(client, b"%PDF-1.7\nsource", path="original.pdf")
    saved = await save(client, item)
    key = saved["material_id"]
    choice = await choose(service.library, "alice", key, 1, "table")
    await service.library.consent_processing("alice", key, 1, choice)
    [order] = await service.runs.pending_processing("knowfeed")
    grant = await service.runs.issue_processing("knowfeed", order)
    await service.runs.write_rendition(
        "knowfeed", grant.id, order.kind, order.rule, None, {"reason": "unreadable"}
    )
    return item, saved, order


async def decision(client, url):
    response = await client.get(url, params={"revision": 2})
    assert response.status_code == 200, response.text
    item = response.json()
    return dict(
        operation=str(uuid4()),
        revision=2,
        source=item["operation"],
        field="table",
        snapshot=item["snapshot"],
        problem="format",
        location="读法失败回执",
        reason="请核实原表数据格式",
    )


async def test_return_only_this_upload_to_its_original_batch(
    api, editor, db, monkeypatch
):
    item, saved, order = await uploaded(api)
    admin, url = await reviewer(editor, db, monkeypatch)
    cmd = await decision(admin, url)
    before = await records(db)
    result = await admin.post(url + "/return", json=cmd)
    assert result.status_code == 200, result.text
    assert result.json()["target"] == "upload"
    client, who, _ = api
    batch = item.rsplit("/", 1)[0]
    row = (await client.get(batch)).json()[0]
    assert row["receipt"] == saved
    [request] = row["returns"]
    assert request["pending"]
    [recent] = (await client.get(batch.rsplit("/", 1)[0])).json()
    assert recent == {"batch": batch.split("/")[-1], "pending": 1}
    assert (
        request["operation"] == cmd["operation"] and request["reason"] == cmd["reason"]
    )
    assert request["source"] == str(order.operation) and str(
        cmd["location"]
    ) not in str(row)
    who["user"] = "bob"
    assert (await client.get(batch)).status_code == 404
    before[0] += 1
    assert await records(db) == before


@pytest.mark.parametrize("origin", ["disclosure", "collected"])
async def test_return_channel_problem_to_its_handoff(
    editor, db, world, monkeypatch, origin, api
):
    order = await failed(world, origin)
    admin, url = await reviewer(editor, db, monkeypatch)
    cmd = await decision(admin, url)
    before = await records(db)
    result = await admin.post(url + "/return", json=cmd)
    assert result.status_code == 200, result.text
    assert result.json()["target"] == "knowfeed"
    assert result.json()["handoff"] == str(order.handoff)
    client, caller, _ = api
    path = f"{INTERNAL}/processing/returns"
    caller["service"] = "knowbench"
    assert (await client.get(path, params={"after": 0})).status_code == 403
    caller["service"] = "knowfeed"
    assert (await client.get(path, params={"after": -1})).status_code == 422
    response = await client.get(path, params={"after": 0})
    assert response.status_code == 200, response.text
    assert response.headers.get("cache-control") == "no-store"
    [notice] = response.json()
    with monkeypatch.context() as patch:
        await check_source_detail(
            patch, Principal.model_validate(editor[1], from_attributes=True), notice
        )
    assert notice["source"] == cmd["source"] and notice["operation"] == cmd["operation"]
    assert notice["handoff"] == str(order.handoff)
    assert "owner" not in notice and "subject" not in notice and "actor" not in notice
    assert (await client.get(path, params={"after": notice["sequence"]})).json() == []
    before[0] += 1
    assert await records(db) == before


async def test_single_return_then_owner_supplements_only_the_affected_row(
    api, editor, db, monkeypatch
):
    item, saved, order = await uploaded(api)
    client, who, service = api
    before_choice = await choose(
        service.library, "alice", order.material_id, 1, "table"
    )
    admin, url = await reviewer(editor, db, monkeypatch)
    cmd = await decision(admin, url)
    before = await records(db)
    a, b = await asyncio.gather(
        *(admin.post(url + "/return", json=cmd) for _ in range(2))
    )
    assert a.status_code == b.status_code == 200 and a.json() == b.json()
    decision_url = ROOT + "/decisions/" + str(cmd["operation"])
    assert (await admin.get(decision_url)).json() == a.json()
    assert (
        await admin.post(url + "/return", json={**cmd, "reason": "不同请求"})
    ).status_code == 409
    assert (
        await admin.post(url + "/return", json={**cmd, "operation": str(uuid4())})
    ).status_code == 409
    current = (await admin.get(url, params={"revision": 3})).json()
    assert not current["return_to"] and not current["retryable"]
    assert (
        current["upload_item"] == item.split("/")[-1]
        and current["batch"] == item.split("/")[-2]
    )
    assert not await service.runs.source_returns("knowfeed", 0, 25)
    with pytest.raises(UserDataError):
        await service.library.consent_processing(
            "alice", order.material_id, 1, before_choice
        )
    path = item + "/returns/" + str(cmd["operation"])
    body = {"operation": str(uuid4()), "answer": "请按附表第 3 页原单位核对。"}
    wrong = path.replace(current["batch"], str(uuid4()))
    assert (await client.post(wrong, json=body)).status_code == 404
    who["user"] = "bob"
    assert (await client.post(path, json=body)).status_code == 404
    who["user"] = "alice"
    other = {**body, "operation": str(uuid4())}
    responses = await asyncio.gather(
        client.post(path, json=body), client.post(path, json=other)
    )
    assert sorted(r.status_code for r in responses) == [200, 409]
    answer = next(r.json() for r in responses if r.status_code == 200)
    batch = item.rsplit("/", 1)[0]
    row = (await client.get(batch)).json()[0]
    assert row["receipt"] == saved and row["returns"][0]["reply"] == answer
    assert not row["returns"][0]["pending"]
    assert (await client.post(path, json=answer)).json() == answer
    assert (
        await client.post(path, json={**answer, "answer": "其他"})
    ).status_code == 409
    now = (await admin.get(url, params={"revision": 4})).json()
    assert now["retryable"] and now["return_to"] is None
    assert now["returned"]["reply"] == answer["operation"]
    assert now["returned"]["answer"] == answer["answer"]
    assert (await admin.get(decision_url)).json() == a.json()
    assert not await service.runs.pending_processing("knowfeed")
    before[0] += 2
    assert await records(db) == before


@pytest.mark.parametrize(
    "denied",
    [
        "other",
        "stale",
        "operation",
        "withdrawn",
        "unknown",
        "disputed",
        "field",
        "handoff",
    ],
)
async def test_wrong_or_unconfirmed_source_cannot_leave_the_desk(
    api, editor, db, monkeypatch, denied
):
    _, _, order = await uploaded(api)
    admin, url = await reviewer(editor, db, monkeypatch)
    cmd = await decision(admin, url)
    if denied == "withdrawn":
        await sql(db, "UPDATE user_data_use SET withdrawn_at=clock_timestamp()")
    elif denied == "unknown":
        await sql(
            db,
            "UPDATE library_upload SET manifest=manifest||"
            "jsonb_build_object('sha256', repeat('0',64))",
        )
    elif denied == "other":
        await sql(db, "UPDATE data_case SET assignee=NULL,assigned_epoch=NULL")
    elif denied == "handoff":
        cmd["handoff"] = str(uuid4())
    else:
        cmd.update(
            {
                "stale": {"snapshot": "0" * 64},
                "operation": {"source": str(uuid4())},
                "disputed": {"problem": "license"},
                "field": {"field": "pages"},
            }[denied]
        )
    before = await records(db)
    response = await admin.post(url + "/return", json=cmd)
    assert response.status_code == {"other": 404, "disputed": 422, "handoff": 422}.get(
        denied, 409
    )
    assert not await sql(db, "SELECT count(*) FROM reading_return")
    assert await records(db) == before


async def test_return_invalidates_this_table_and_notifies_only_its_reader(
    editor, db, world, monkeypatch
):
    material, version, _ = await world.publish("600519.SH", 1500, 300, 1300, ok=False)
    alice, _ = await world.lib.add_public_references(
        "knowfeed", material.id, 1, [("alice", "line:1"), ("bob", "line:2")]
    )
    window = TableWindow.model_validate(
        dict(
            sha256=version.sha256,
            rendition_no=1,
            descending=False,
            limit=20,
            cursor=None,
            table_sha256=await sql(db, "SELECT sha256 FROM user_data_rendition"),
        )
    )
    await world.lib.personal_table("alice", material.id, 1, window, alice.id)
    admin, url = await reviewer(editor, db, monkeypatch)
    view = (await admin.get(url, params={"revision": 2})).json()
    cmd = await decision(admin, url)
    cmd["field"] = view["fields"][0]
    result = await admin.post(url + "/return", json=cmd)
    assert result.status_code == 200, result.text
    [entry] = await world.runs.source_returns("knowfeed", 0, 1)
    assert (
        str(entry.operation) == cmd["operation"]
        and entry.handoff == report_origin().handoff
    )
    assert not await world.runs.source_returns("knowfeed", entry.sequence, 1)
    request = HandoffItem(
        handoff=entry.handoff,
        subject="alice",
        item_ref="line:1",
        material_id=material.id,
        version_no=1,
        sha256=version.sha256,
        kinds=("table", "pages"),
    )
    check = await world.runs.handoff_readings("knowfeed", request)
    assert (
        check.readings["table"].reason == "source"
        and check.readings["table"].state == "review"
    )
    assert check.readings["table"].rendition_no == 1
    assert check.readings["pages"].state == "missing"
    assert await sql(db, "SELECT current FROM approved_reading") is False
    assert await sql(db, "SELECT owner_subject FROM reading_correction") == "alice"
    assert (
        await sql(
            db,
            "SELECT count(*) FROM outbox_message WHERE topic='reading.correction.v1'",
        )
        == 1
    )
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 1
    assert await sql(db, "SELECT count(*) FROM user_data_rendition") == 1


async def test_revoke_while_waiting_preserves_the_receipts_without_accepting_a_note(
    api, editor, db, monkeypatch
):
    item, saved, _ = await uploaded(api)
    admin, url = await reviewer(editor, db, monkeypatch)
    cmd = await decision(admin, url)
    assert (await admin.post(url + "/return", json=cmd)).status_code == 200
    await sql(db, "UPDATE user_data_use SET withdrawn_at=clock_timestamp()")
    before = await records(db)
    client, _, _ = api
    batch = item.rsplit("/", 1)[0]
    [row] = (await client.get(batch)).json()
    assert row["receipt"] == saved and not row["returns"][0]["pending"]
    path = item + "/returns/" + str(cmd["operation"])
    response = await client.post(path, json=dict(operation=str(uuid4()), answer="说明"))
    assert response.status_code == 409
    assert not await sql(db, "SELECT reply FROM reading_return")
    assert await records(db) == before


async def check_source_detail(monkeypatch, login: Principal, notice: dict):
    case = uuid4()
    command = Inspect(
        action="detail", case_id=case, revision=2, policy="a" * 64, nonce="b" * 32
    )
    role = "knowfeed.collect_ops"
    at = "2026-12-31T06:00:00Z"
    item = dict(
        id=str(case),
        duty=role,
        kind="return",
        label="原件质检退回",
        assigned=True,
        action="detail",
        revision=2,
        received_at=at,
        due_at=None,
        rank=1,
    )
    body = dict(
        app="knowfeed",
        policy=command.policy,
        nonce=command.nonce,
        at=at,
        operator=str(uuid4()),
        assigned=[role],
        current=role,
        source_id=str(uuid4()),
        items=[item],
        source_review=dict(
            request=notice,
            job=str(uuid4()),
            attempt=str(uuid4()),
            delivery=str(uuid4()),
            channel="public",
            document="notice",
            started=at,
            finished=at,
        ),
    )

    async def answer(*args, **kwargs):
        return httpx.Response(200, json=body)

    monkeypatch.setattr(
        supply_desk,
        "get_settings",
        lambda: SimpleNamespace(supply_desk_url="https://feed.invalid"),
    )
    monkeypatch.setattr(httpx.AsyncClient, "request", answer)

    async def read(query):
        return await supply_desk.supply_request(query, login, "session", "staff-token")

    proof = await read(command)
    assert (
        proof
        and proof.source_review
        and str(proof.source_review.request.operation) == notice["operation"]
    )
    for invalid in (
        command.model_copy(update={"case_id": uuid4()}),
        command.model_copy(update={"revision": 3}),
        Context(action="context"),
    ):
        with pytest.raises(ServiceUnavailableError):
            await read(invalid)
    item["assigned"] = False
    with pytest.raises(ServiceUnavailableError):
        await read(command)
    body.pop("source_review")
    item.update(assigned=True, kind="members")
    with pytest.raises(ServiceUnavailableError):
        await read(command)
