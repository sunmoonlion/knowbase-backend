"""资料库接口 `user-data/v2`（SDD 0043 块 1a）：走一遍 HTTP，库是真的。"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import httpx
import pytest
from display_support import choose_display, set_display
from disposal_support import remove_from_web
from fastapi import FastAPI
from intake_support import place_file
from original_sample import header, report_origin
from reading_support import choose, incoming
from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_drop_legacy_data_db import refuses_downgrade
from test_durable_delivery_db import db as db
from test_public_originals_db import market_rule as market_rule
from test_public_originals_db import observed_report
from test_user_data import CSV, Clock, MemoryObjects
from web_transfer import append_entry, create_file, upload_entry

from app.application.services.call_rate import RateLimiter
from app.application.services.user_library_service import UserLibraryService
from app.application.services.user_resolution_service import UserResolutionService
from app.application.services.user_run_service import UserRunService
from app.domain import chart_of_accounts
from app.domain.processing_order import FACTS_VERSION
from app.domain.recognition import RULES_VERSION
from app.domain.user_data import Owner
from app.infrastructure.repositories.user_library import SqlUserLibraryRepository
from app.infrastructure.repositories.user_resolution import (
    SqlUserResolutionRepository,
)
from app.infrastructure.repositories.user_runs import SqlUserRunRepository
from app.interfaces.endpoints import (
    library_web_routes,
    user_fact_routes,
    user_library_routes,
    user_resolution_routes,
    user_run_routes,
)
from app.interfaces.errors.exception_handlers import register_exception_handlers

BASE = "/api/internal/v2/user-data"


async def test_format_requires_display_holding_and_exact_version_and_logs(api):
    client, state = api
    state["owner"] = Owner("alice", "knowlab")
    source = b"metric,2024\nrevenue,999\n"
    mid = (await upload_entry(client, "metrics.csv", data=source))["material"][
        "material_id"
    ]
    path = f"{BASE}/materials/{mid}/versions/1/format"
    assert (await client.get(path)).status_code == 404  # 本人也要展示给代办应用
    await set_display(state["library"], "alice", mid, "knowlab")
    got = await client.get(path)
    assert got.status_code == 200, got.text
    assert got.headers["cache-control"] == "no-store"
    assert got.json()["tables"] == [
        {"name": "", "columns": ["metric", "2024"], "rows": ["revenue"]}
    ]
    # 资料号和摘要也可能包含 999，逐项核准其余格式字段。
    metadata = got.json()
    metadata.pop("tables")
    assert metadata == dict(
        material_id=mid,
        version_no=1,
        sha256=hashlib.sha256(source).hexdigest(),
        media_type="text/csv; charset=utf-8",
    )
    await append_entry(client, mid, b"different,2025\nprofit,333\n")
    assert (await client.get(path)).json() == got.json()  # 不静默改读最新版本
    assert (await client.get(path.replace("/1/", "/9/"))).status_code == 404
    state["owner"] = Owner("bob", "knowlab")
    assert (await client.get(path)).status_code == 404
    state["owner"] = Owner("alice", "knowbench")
    assert (await client.get(path)).status_code == 404
    state["owner"] = Owner("alice", "knowlab")
    assert (await client.get(f"{BASE}/materials/{mid}/reads")).status_code == 404
    await set_display(state["library"], "alice", mid, "knowlab", visible=False)
    assert (await client.get(path)).status_code == 404


async def test_column_probe_pins_the_version_and_rechecks_sharing(api):
    client, state = api
    state["owner"] = Owner("alice", "knowlab")
    content = b"metric,reference\nprivate,123\n"
    mid = (await upload_entry(client, "metrics.csv", data=content))["material"][
        "material_id"
    ]
    path = f"{BASE}/materials/{mid}/versions/1/column-check"
    body = {"sheet": "", "column": "reference"}
    assert (await client.post(path, json=body)).status_code == 404
    await set_display(state["library"], "alice", mid, "knowlab")
    await append_entry(client, mid, b"other\nlater")
    found = await client.post(path, json=body)
    assert found.headers["cache-control"] == "no-store"
    assert found.json() == {
        **body,
        "material_id": mid,
        "version_no": 1,
        "sha256": hashlib.sha256(content).hexdigest(),
        "status": "present",
    }
    assert (await client.post(path.replace("/1/", "/2/"), json=body)).status_code == 404
    await set_display(state["library"], "alice", mid, "knowlab", version_no=2)
    assert (await client.post(path.replace("/1/", "/2/"), json=body)).json()[
        "status"
    ] == "missing"
    state["owner"] = Owner("bob", "knowlab")
    assert (await client.post(path, json=body)).status_code == 404
    state["owner"] = Owner("alice", "knowlab")
    await set_display(state["library"], "alice", mid, "knowlab", visible=False)
    assert (await client.post(path, json=body)).status_code == 404


@pytest.fixture
def api(db):
    objects, clock = MemoryObjects(), Clock()
    service = UserLibraryService(
        SqlUserLibraryRepository(lambda: db), objects, prefix="p", clock=clock
    )
    runs = UserRunService(
        SqlUserLibraryRepository(lambda: db),
        SqlUserRunRepository(lambda: db),
        objects,
        prefix="p",
        clock=clock,
    )
    resolver = UserResolutionService(
        SqlUserResolutionRepository(lambda: db),
        SqlUserLibraryRepository(lambda: db),
        SqlUserRunRepository(lambda: db),
        clock=clock,
        limiter=RateLimiter(1000),
    )
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(library_web_routes.router, prefix="/api")
    app.include_router(user_library_routes.router, prefix="/api")
    app.include_router(user_run_routes.router, prefix="/api")
    app.include_router(user_resolution_routes.router, prefix="/api")
    app.include_router(user_fact_routes.router, prefix="/api")
    state = {
        "owner": Owner("alice", "knowbench"),
        "app": app,
        "library": service,
        "runs": runs,
    }

    async def session():
        async with db() as connection:
            yield connection

    overrides = app.dependency_overrides
    overrides[library_web_routes.get_db_session] = session
    overrides[library_web_routes.get_web_current_user] = lambda: state["owner"]
    overrides[user_library_routes.internal_host_only] = lambda: None
    overrides[user_library_routes.require_user_owner] = lambda: state["owner"]
    overrides[user_library_routes.require_subscribing_owner] = lambda: state["owner"]
    overrides[user_library_routes.get_user_library_service] = lambda: service
    overrides[user_run_routes.get_user_run_service] = lambda: runs
    overrides[user_resolution_routes.get_user_resolution_service] = lambda: resolver
    state["service"] = "knowlab"
    caller = lambda: SimpleNamespace(caller=state["service"])  # noqa: E731
    overrides[user_library_routes.require_directory_service] = caller
    overrides[user_library_routes.require_purchase_service] = caller
    for need in (
        user_run_routes.require_grant_test_service,
        user_run_routes.require_output_service,
        user_run_routes.require_supply_service,
        user_run_routes.require_read_service,
    ):
        overrides[need] = lambda: SimpleNamespace(
            caller=state["service"], principal=SimpleNamespace(subject="svc-1")
        )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://knowbase"
    )
    return client, state


async def test_upload_describe_version_download_and_remove(api):
    client, state = api
    entry = await upload_entry(
        client, subject="600519.SH", doc_type="statistical_data", confirm=True
    )
    mid = entry["material"]["material_id"]
    response = await client.get(f"{BASE}/materials/{mid}")
    assert response.status_code == 200
    body = response.json()
    material_id = body["material"]["material_id"]
    assert body["category"] == "uploaded" and body["material"]["mine"] is True
    assert body["material"]["description"]["resolvable"] is True
    assert body["material"]["description"]["data_format"] == "csv"
    assert body["version"]["sha256"] == hashlib.sha256(CSV).hexdigest()

    listed = await client.get(f"{BASE}/preparation/materials")
    assert [e["material_id"] for e in listed.json()] == [material_id]

    described = await client.put(
        f"{BASE}/materials/{material_id}/description",
        json={"subject": "000001.SZ", "confirm": False},
    )
    assert described.status_code in (404, 405)

    added = await append_entry(client, material_id, CSV + b"5,6\n")
    assert added["version_no"] == 2
    first = await client.get(f"{BASE}/materials/{material_id}/versions/1/content")
    assert first.content == CSV
    assert first.headers["X-Content-SHA256"] == hashlib.sha256(CSV).hexdigest()

    raised = await client.put(
        f"{BASE}/materials/{material_id}/license", json={"license": "sale"}
    )
    assert raised.json()["code"] == "attest_required"
    raised = await client.put(
        f"{BASE}/materials/{material_id}/license",
        json={"license": "sale", "attest": True},
    )
    assert raised.json()["material"]["license"] == "sale"
    history = await client.get(f"{BASE}/materials/{material_id}/history")
    # 上传时的识别也留痕：记规则版本（0049 第六节）
    assert [h["what"] for h in history.json()] == [
        "recognized",
        "license",
    ]
    assert history.json()[0]["after"]["rules_version"] == RULES_VERSION
    assert all("operation" not in row for row in history.json())

    state["owner"] = Owner("bob", "knowbench")
    hidden = await client.get(f"{BASE}/materials/{material_id}")
    assert (hidden.status_code, hidden.json()["code"]) == (404, "item_not_found")
    state["owner"] = Owner("alice", "knowlab")  # 同一个人换个应用代办：资料不分区
    assert (await client.get(f"{BASE}/materials/{material_id}")).status_code == 200

    assert (await client.delete(f"{BASE}/materials/{material_id}")).status_code == 405
    await remove_from_web(client, material_id)
    state["owner"] = Owner("alice", "knowbench")
    assert (await client.get(f"{BASE}/preparation/materials")).json() == []


async def test_vocabulary(api):
    client, _ = api
    vocab = (await client.get(f"{BASE}/vocabulary")).json()
    assert vocab["version"] == 2
    assert vocab["doc_types"]["annual_report"] == {
        "name": "年报",
        "class": "disclosure",
    }
    assert vocab["doc_classes"]["disclosure"]["publisher"] == "上市公司及信披义务人"
    assert vocab["topics"]["dividend"] == "分红"
    assert len(vocab["industries"]) == 29
    assert "cn_security" in vocab["subject_kinds"]
    assert "collectable" not in vocab


async def test_bad_descriptions_are_named(api):
    client, _ = api
    refused = await create_file(client, "a.csv", subject="茅台")
    assert (refused.status_code, refused.json()["code"]) == (422, "subject_invalid")


async def _upload(client, name="营收.csv") -> str:
    return (await upload_entry(client, name))["material"]["material_id"]


async def test_only_current_callers_can_list_materials(api):
    client, state = api
    mid = await _upload(client, "private.csv")
    for acting in ("knowbench", "knowlab", "knowmart"):
        state["owner"] = Owner("alice", acting)
        assert (await client.get(f"{BASE}/materials")).status_code == 404
        for old in ("knowbench", "knowlab"):
            assert (await client.get(f"{BASE}/columns/{old}")).status_code == 404
        response = await client.get(f"{BASE}/preparation/materials")
        if acting == "knowbench":
            assert response.json() == [
                dict(
                    material_id=mid,
                    name="private.csv",
                    version_no=1,
                    sha256=hashlib.sha256(CSV).hexdigest(),
                )
            ]
        else:
            assert response.status_code == 403
        market = await client.get(f"{BASE}/columns/knowmart")
        if acting == "knowmart":
            assert market.json() == []
        else:
            assert market.status_code == 403
    state["owner"] = Owner("bob", "knowbench")
    assert (await client.get(f"{BASE}/preparation/materials")).json() == []


async def test_show_hide_columns_and_account(api):
    """块 1b：按版本展示；默认展示要本人看过开关；应用只看自己那一栏。"""
    client, state = api
    assert (await client.get(f"{BASE}/account")).status_code == 404
    assert (
        await client.put(f"{BASE}/account", json={"default_display": True})
    ).status_code == 404
    assert (await client.put(f"{BASE}/display-preference", json={})).status_code == 404
    quiet = await _upload(client, "没看过开关.csv")
    assert (await client.get(f"{BASE}/materials/{quiet}/uses")).json() == []

    await choose_display(state["library"], "alice")
    shown = await _upload(client, "看过以后.csv")
    uses = (await client.get(f"{BASE}/materials/{shown}/uses")).json()
    assert sorted(u["use"] for u in uses) == ["app:knowbench", "app:knowlab"]

    async def displayed():
        return sorted(
            e.material.id for e in await state["library"].column("alice", "knowbench")
        )

    assert await displayed() == [shown]

    made = await client.post(
        f"{BASE}/materials/{quiet}/uses", json={"use": "app:knowbench"}
    )
    assert made.status_code == 405
    await set_display(state["library"], "alice", quiet, "knowbench")
    assert await displayed() == sorted([quiet, shown])
    bad = await client.post(f"{BASE}/materials/{quiet}/uses", json={"use": "app:x"})
    assert bad.status_code == 405

    gone = await client.delete(
        f"{BASE}/materials/{shown}/uses", params={"use": "app:knowbench"}
    )
    assert gone.status_code == 405
    await set_display(state["library"], "alice", shown, "knowbench", visible=False)
    assert await displayed() == [quiet]

    bulk = await client.post(
        f"{BASE}/uses/bulk",
        json={"material_ids": [quiet, shown, "nope"], "use": "market", "on": True},
    )
    assert bulk.status_code == 404
    for mid in [quiet, shown]:
        await state["library"].show("alice", mid, "market")
    denied = await client.get(f"{BASE}/columns/knowmart")
    assert (denied.status_code, denied.json()["code"]) == (403, "column_denied")
    state["owner"] = Owner("alice", "knowmart")
    assert len((await client.get(f"{BASE}/columns/knowmart")).json()) == 2

    state["owner"] = Owner("bob", "knowbench")  # 别人的资料点不了
    other = await client.post(
        f"{BASE}/materials/{quiet}/uses", json={"use": "app:knowbench"}
    )
    assert other.status_code == 405


async def test_purchase_and_expert_directory(api):
    """服务接口：knowmart 记成交（不复制、只到成交那一版），knowlab 推名录。"""
    client, state = api
    material_id = await _upload(client)
    await client.put(
        f"{BASE}/materials/{material_id}/license",
        json={"license": "sale", "attest": True},
    )
    deal = {
        "seller": "alice",
        "material_id": material_id,
        "buyer": "bob",
        "transaction_ref": "T-1",
    }
    state["service"] = "knowlab"
    wrong = await client.post(f"{BASE}/purchases", json=deal)
    assert (wrong.status_code, wrong.json()["code"]) == (403, "service_scope_denied")
    state["service"] = "knowmart"
    bought = await client.post(f"{BASE}/purchases", json=deal)
    assert bought.status_code == 201, bought.text
    assert bought.json() == {
        "sha256": hashlib.sha256(CSV).hexdigest(),
        "material_id": material_id,
        "buyer": "bob",
        "version_no": 1,
        "license": "self",
    }
    again = await client.post(f"{BASE}/purchases", json=deal)
    assert again.status_code == 201
    state["owner"] = Owner("bob", "knowbench")
    shelf = (await client.get(f"{BASE}/preparation/materials")).json()
    assert [(e["material_id"], e["version_no"]) for e in shelf] == [(material_id, 1)]
    assert (await state["library"].repo.shelf("bob"))[0].category == "purchased"

    # 买家的格式权限也只能到成交那一版；卖家后来上传不能扩权。
    await set_display(
        state["library"], state["owner"].subject, material_id, "knowbench"
    )
    first_format = f"{BASE}/materials/{material_id}/versions/1/format"
    assert (await client.get(first_format)).status_code == 200
    state["owner"] = Owner("alice", "knowbench")
    await append_entry(client, material_id, CSV + b"2024,20\n")
    state["owner"] = Owner("bob", "knowbench")
    assert (await client.get(f"{BASE}/preparation/materials")).json() == shelf
    assert (await client.get(first_format)).status_code == 200
    assert (await client.get(first_format.replace("/1/", "/2/"))).status_code == 404

    state["service"] = "knowmart"
    replay = await client.post(f"{BASE}/purchases", json=deal)
    assert replay.json() == bought.json()
    fresh = await client.post(
        f"{BASE}/purchases", json={**deal, "transaction_ref": "T-2"}
    )
    assert (fresh.json()["version_no"], fresh.json()["sha256"]) == (
        2,
        hashlib.sha256(CSV + b"2024,20\n").hexdigest(),
    )
    for _ in range(2):
        denied = await client.post(
            f"{BASE}/purchases/revoke", json={**deal, "transaction_ref": "T-2"}
        )
        assert denied.json() == {"transaction_ref": "T-2", "revoked": True}
    assert (
        await client.post(f"{BASE}/purchases", json={**deal, "transaction_ref": "T-2"})
    ).json()["code"] == "purchase_revoked"
    assert (await client.get(first_format)).status_code == 200
    assert (await client.get(first_format.replace("/1/", "/2/"))).status_code == 404
    pending = {**deal, "transaction_ref": "delivery-in-flight"}
    assert (
        await client.post(f"{BASE}/purchases/revoke", json=pending)
    ).status_code == 200
    assert (await client.post(f"{BASE}/purchases", json=pending)).json()[
        "code"
    ] == "purchase_revoked"
    state["owner"] = Owner("alice", "knowbench")
    lowered = await client.put(
        f"{BASE}/materials/{material_id}/license",
        json={"license": "self", "attest": False},
    )
    assert lowered.status_code == 200
    assert (await client.post(f"{BASE}/purchases", json=deal)).json() == bought.json()
    blocked = await client.post(
        f"{BASE}/purchases", json={**deal, "transaction_ref": "T-3"}
    )
    assert blocked.json()["code"] == "not_for_sale"
    state["owner"] = Owner("bob", "knowbench")
    wrong = await client.put(
        f"{BASE}/experts/e1", json={"owner": "bob", "name": "茅台分析"}
    )
    assert wrong.status_code == 403
    state["service"] = "knowlab"
    pushed = await client.put(
        f"{BASE}/experts/e1",
        json={"owner": "bob", "name": "茅台分析", "latest_version": "1.0"},
    )
    assert pushed.json() == {
        "expert_id": "e1",
        "name": "茅台分析",
        "latest_version": "1.0",
    }
    moved = await client.put(f"{BASE}/experts/e1", json={"owner": "carol", "name": "x"})
    assert (moved.status_code, moved.json()["code"]) == (409, "expert_owner_changed")
    assert [e["expert_id"] for e in (await client.get(f"{BASE}/experts")).json()] == [
        "e1"
    ]
    # 交付时冻结：作者绑给 e1 的每份钉在当时那一版
    bound = await _upload(client, "绑定.csv")
    await state["library"].show("bob", bound, "expert:e1")
    frozen = await client.post(
        f"{BASE}/experts/e1/versions/1.0/freeze", json={"author": "bob"}
    )
    assert frozen.status_code == 201, frozen.text
    assert [
        (u["basis_ref"], u["material_id"], u["version_no"], u["license"])
        for u in frozen.json()
    ] == [("expert:e1@1.0", bound, 1, "self")]
    assert len(frozen.json()[0]["sha256"]) == 64
    state["owner"] = Owner("alice", "knowbench")
    assert (await client.get(f"{BASE}/experts")).json() == []


async def test_platform_subscription_and_processing(api):
    """块 1b 余下：平台过程按次、订阅只经 knowfeed、上传时采用加工。"""
    client, state = api
    state["owner"] = Owner("alice", "knowlab")
    material_id = await _upload(client)
    made = await client.post(
        f"{BASE}/platform-consents",
        json={
            "kind": "incubate",
            "ref": "i-1",
            "items": [{"material_id": material_id}],
        },
    )
    assert made.status_code == 201, made.text
    assert made.json()[0]["use"] == "platform:knowlab:incubate:i-1"
    assert made.json()[0]["material_id"] == material_id
    listed = await client.get(f"{BASE}/platform-consents/incubate/i-1")
    assert len(listed.json()) == 1
    gone = await client.delete(f"{BASE}/platform-consents/incubate/i-1")
    assert gone.status_code == 405
    assert (
        await client.get(f"{BASE}/platform-consents/incubate/i-1")
    ).json() == listed.json()
    state["owner"] = Owner("alice", "knowbench")
    wrong = await client.post(
        f"{BASE}/platform-consents",
        json={"kind": "test", "ref": "t-1", "items": [{"material_id": material_id}]},
    )
    assert (wrong.status_code, wrong.json()["code"]) == (422, "platform_app_invalid")

    scope = {
        "by": "url",
        "starts_on": "2026-10-27",
        "ends_on": "2027-04-27",
        "purpose": "看央行公告",
        "urls": ["https://www.pbc.gov.cn/rss"],
    }
    denied = await client.put(f"{BASE}/subscriptions/s-1/revisions/1", json=scope)
    assert (denied.status_code, denied.json()["code"]) == (
        403,
        "subscription_app_denied",
    )
    state["owner"] = Owner("alice", "knowfeed")
    made = await client.put(f"{BASE}/subscriptions/s-1/revisions/1", json=scope)
    assert made.status_code == 200, made.text
    assert made.json()["urls"] == scope["urls"] and made.json()["revision"] == 1
    clash = await client.put(
        f"{BASE}/subscriptions/s-1/revisions/1", json={**scope, "purpose": "别的"}
    )
    assert (clash.status_code, clash.json()["code"]) == (
        409,
        "subscription_revision_exists",
    )
    listed = (await client.get(f"{BASE}/subscriptions")).json()
    assert [(s["subscription_id"], s["revision"]) for s in listed] == [("s-1", 1)]
    gone = await client.delete(f"{BASE}/subscriptions/s-1/revisions/1")
    assert gone.status_code == 204
    assert (await client.get(f"{BASE}/subscriptions")).json() == []

    processed = (await upload_entry(client, "扫描.csv", process=True))["material"][
        "material_id"
    ]
    uses = (await client.get(f"{BASE}/materials/{processed}/uses")).json()
    assert [u["use"].split(":")[0] for u in uses] == ["processing"]
    later = await client.post(f"{BASE}/materials/{material_id}/versions/1/processing")
    assert later.status_code == 404


async def test_run_grants_reads_outputs_and_processing(api):
    """块 1c：本人签委托、执行方凭授权读与交还；产出区写入与转为数据；加工写回读法。"""
    client, state = api
    body = await upload_entry(client, "in.pdf", data=b"%PDF-1.7\nexample", process=True)
    material_id, sha = body["material"]["material_id"], body["version"]["sha256"]
    await set_display(
        state["library"], state["owner"].subject, material_id, "knowbench"
    )
    ask = {
        "material_id": material_id,
        "version_no": 1,
        "sha256": sha,
        "basis": "display",
        "basis_ref": "app:knowbench",
    }
    grant = await client.post(
        f"{BASE}/run-grants",
        json={"process": "delegation", "ref": "task-1", "items": [ask]},
    )
    assert grant.status_code == 201, grant.text
    grant_id = grant.json()["grant_id"]
    assert grant.json()["items"][0]["content_owner"] == "alice"

    state["service"] = "knowbench"
    view = await client.get(f"{BASE}/run-grants/{grant_id}")
    assert view.json()["pins"][0]["sha256"] == sha
    content = await client.get(
        f"{BASE}/run-grants/{grant_id}/materials/{material_id}/content"
    )
    assert (
        content.content == b"%PDF-1.7\nexample"
        and content.headers["X-Content-SHA256"] == sha
    )
    state["service"] = "knowmart"
    denied = await client.get(f"{BASE}/run-grants/{grant_id}")
    assert (denied.status_code, denied.json()["code"]) == (403, "service_scope_denied")
    state["service"] = "knowbench"
    assert (await client.post(f"{BASE}/runs/task-1/release")).status_code == 204
    gone = await client.get(
        f"{BASE}/run-grants/{grant_id}/materials/{material_id}/content"
    )
    assert (gone.status_code, gone.json()["code"]) == (403, "grant_inactive")
    written = await client.post(
        f"{BASE}/outputs",
        params={
            "beneficiary": "alice",
            "task_ref": "task-1",
            "run_ref": "run-1",
            "name": "report.md",
            "input_set_id": grant.json()["input_set_id"],
        },
        content=b"# done\n",
    )
    assert written.status_code == 403, written.text
    assert written.json()["code"] == "service_scope_denied"
    state["service"] = "knowlab"
    evidence = await client.post(
        f"{BASE}/outputs",
        params={
            "beneficiary": "alice",
            "task_ref": "lab-t1",
            "run_ref": "lab-r1",
            "name": "proof.md",
            "evidence": True,
        },
        content=b"# evidence",
    )
    assert evidence.status_code == 201, evidence.text
    state["service"] = "knowbench"
    from workspace_history import historical_output

    previous, _ = await historical_output(
        state["runs"],
        "alice",
        "task-1",
        "run-1",
        "report.md",
        b"# done\n",
        provenance={"input_set_id": grant.json()["input_set_id"]},
    )
    output_id = previous.id
    converted = await client.post(
        f"{BASE}/materials/{output_id}/convert",
        json={
            "operation": "d4683a6b-f673-4fd3-a4c1-852e7684019b",
        },
    )
    assert converted.status_code == 404
    assert not await state["runs"].runs.conversions("alice", output_id, 1)

    state["service"] = "knowfeed"
    pending = (await client.get(f"{BASE}/processing/pending")).json()
    assert {o["kind"] for o in pending} == {"text", "pages"}
    old = await client.post(
        f"{BASE}/processing/grants",
        json={"owner": "alice", "material_id": material_id, "version_no": 1},
    )
    assert old.status_code == 422
    lib = state["library"]
    await lib.consent_processing(
        "alice", material_id, 1, await choose(lib, "alice", material_id, 1, "table")
    )

    async def take(kind):
        orders = (await client.get(f"{BASE}/processing/pending")).json()
        order = next(o for o in orders if o["kind"] == kind)
        r = await client.post(f"{BASE}/processing/grants", json=order)
        assert r.status_code == 201, r.text
        return r.json()["grant_id"]

    processing_id = await take("text")
    text = await client.post(
        f"{BASE}/processing/grants/{processing_id}/renditions/text",
        params={
            "processor_version": "pdf-text-1",
            "title": "2025 年年度报告",
            "published_on": "2026-03-28",
        },
        content="正文".encode(),
    )
    assert text.status_code == 201 and text.json()["status"] == "ready"
    processing_id = await take("pages")
    pages = await client.post(
        f"{BASE}/processing/grants/{processing_id}/renditions/pages",
        params={"processor_version": "pages-pdfplumber-1"},
        content=b'[{"page": 2, "text": "b"}, {"page": 1, "text": "a"}]',
    )
    assert pages.status_code == 201 and pages.json()["detail"] == {"pages": 2}
    bad = await client.post(
        f"{BASE}/processing/grants/{processing_id}/renditions/pages",
        params={"processor_version": "pages-pdfplumber-1"},
        content=b'{"page": 1}',
    )
    assert (bad.status_code, bad.json()["code"]) == (422, "pages_invalid")
    processing_id = await take("table")
    failed = await client.post(
        f"{BASE}/processing/grants/{processing_id}/renditions/table",
        params={
            "processor_version": FACTS_VERSION,
            "failed_reason": "no tables",
        },
    )
    assert failed.json()["detail"] == {"reason": "no tables"}
    listed = await client.get(f"{BASE}/materials/{material_id}/versions/1/renditions")
    assert [(r["kind"], r["status"]) for r in listed.json()] == [
        ("pages", "ready"),
        ("table", "failed"),
        ("text", "ready"),
    ]

    # 钉住按页文字读：回的就是写回时那个格式，页按页码排
    state["owner"] = Owner("alice", "knowbench")
    pinned = await client.post(
        f"{BASE}/run-grants",
        json={
            "process": "delegation",
            "ref": "task-p",
            "items": [
                {
                    "material_id": material_id,
                    "version_no": 1,
                    "sha256": sha,
                    "basis": "display",
                    "basis_ref": "app:knowbench",
                    "rendition_kind": "pages",
                    "rendition_no": 1,
                    "rendition_sha256": pages.json()["sha256"],
                }
            ],
        },
    )
    assert pinned.status_code == 201, pinned.text
    state["service"] = "knowbench"
    got = await client.get(
        f"{BASE}/run-grants/{pinned.json()['grant_id']}"
        f"/materials/{material_id}/rendition"
    )
    assert got.status_code == 200, got.text
    assert got.headers["X-Rendition"] == "pages/1"
    assert got.headers["X-Content-SHA256"] == hashlib.sha256(got.content).hexdigest()
    assert got.headers["X-Rendition-SHA256"] == pages.json()["sha256"]
    assert got.json() == [{"page": 1, "text": "a"}, {"page": 2, "text": "b"}]


async def test_knowlab_platform_grants_end_with_the_process(api):
    client, state = api
    state["owner"] = Owner("alice", "knowlab")
    material_id = await _upload(client)
    entry = (await client.get(f"{BASE}/materials/{material_id}")).json()
    await client.post(
        f"{BASE}/platform-consents",
        json={"kind": "test", "ref": "t-9", "items": [{"material_id": material_id}]},
    )
    state["service"] = "knowlab"
    machine = await client.post(
        f"{BASE}/service/run-grants",
        json={
            "process": "platform",
            "beneficiary": "alice",
            "ref": "t-9/machine",
            "reader_role": "machine",
            "items": [
                {
                    "material_id": material_id,
                    "version_no": 1,
                    "sha256": entry["version"]["sha256"],
                    "basis": "platform",
                    "basis_ref": "platform:knowlab:test:t-9",
                }
            ],
        },
    )
    assert machine.status_code == 201, machine.text
    grant_id = machine.json()["grant_id"]
    ended = await client.post(
        f"{BASE}/service/platform-processes/test/t-9/end",
        json={"subject": "alice", "reason": "finished"},
    )
    assert ended.status_code == 204
    state["service"] = "knowbench"  # 机器由运行方 knowbench 读
    read = await client.get(
        f"{BASE}/run-grants/{grant_id}/materials/{material_id}/content"
    )
    assert (read.status_code, read.json()["code"]) == (403, "grant_inactive")
    assert (await client.get(f"{BASE}/platform-consents/test/t-9")).json() == []


async def test_resolve_confirm_and_knowfeed_checks(api, db):
    from test_durable_delivery_db import sql

    """块 2：按描述查、解析、确认、knowfeed 核确认、偏好只读。"""
    client, state = api
    await choose_display(state["library"], "alice")
    material_id = (
        await upload_entry(
            client,
            "maotai-2025.csv",
            subject="600519.SH",
            doc_type="annual_report",
            period_start="2025-01-01",
            period_end="2025-12-31",
            disclosed_on="2026-03-28",
            confirm=True,
        )
    )["material"]["material_id"]
    found = await client.get(
        f"{BASE}/lookup",
        params={
            "subject": "600519.SH",
            "doc_type": "annual_report",
            "period_start": "2025-01-01",
            "period_end": "2025-12-31",
        },
    )
    assert found.json() == {"status": "shown", "zone": "own"}

    need = {
        "key": "annual",
        "name": "年报",
        "subject": "600519.SH",
        "doc_type": "annual_report",
        "period": {"kind": "latest", "count": 2},
        "formats": ["csv", "pdf"],
    }
    resolved = await client.post(
        f"{BASE}/resolutions",
        json={
            "consumer": "expert:fa-1@2",
            "contract_version": "data-request/v1",
            "needs": [need],
            "params": {"task_date": "2026-10-27"},
        },
    )
    assert resolved.status_code == 201, resolved.text
    body = resolved.json()
    assert [(i["key"]["period_end"], i["status"]) for i in body["items"]] == [
        ("2025-12-31", "resolved"),
        ("2024-12-31", "to_confirm"),
    ]
    assert body["items"][0]["chosen"][0]["material_id"] == material_id
    assert body["items"][0]["chosen"][0]["name"] == "maotai-2025.csv"
    assert body["items"][0]["chosen"][0]["size_bytes"] == len(CSV)
    again = await client.get(f"{BASE}/resolutions/{body['resolution_id']}")
    assert again.json()["revision"] == 1

    approval = {
        "kind": "description",
        "resolution_id": body["resolution_id"],
        "items": [{"key": body["items"][1]["key"], "need_key": "annual"}],
        "supply": {"prematch": "ok"},
    }
    for change in ({}, {"revision": True}, {"resolution_id": None, "revision": 1}):
        bad = await client.post(f"{BASE}/confirmations", json={**approval, **change})
        assert bad.status_code == 422
        assert await sql(db, "select count(*) from user_data_confirmation") == 0
    confirmed = await client.post(
        f"{BASE}/confirmations", json={**approval, "revision": body["revision"]}
    )
    assert confirmed.status_code == 201, confirmed.text
    confirmation_id = confirmed.json()["confirmation_id"]
    assert confirmed.json()["branches"] == [{"item_id": "c1", "branch": "supply"}]

    state["service"] = "knowfeed"
    checked = await client.get(
        f"{BASE}/service/confirmations/{confirmation_id}", params={"subject": "alice"}
    )
    assert checked.status_code == 200, checked.text
    assert checked.json()["supply"] == {"prematch": "ok"}
    assert checked.json()["needs"][0]["key"] == "annual"
    prefs = await client.get(
        f"{BASE}/preferences",
        params={"consumer": "expert:fa-1@2"},
    )
    assert prefs.json() == []

    # 等数据的委托：knowbench 以服务身份看清单、重解析、凭确认续签（所有者 10-27 定）
    state["service"] = "knowbench"
    rid = body["resolution_id"]
    seen = await client.get(
        f"{BASE}/service/resolutions/{rid}", params={"subject": "alice"}
    )
    assert seen.json()["revision"] == 1
    refreshed = await client.post(
        f"{BASE}/service/resolutions/{rid}/refresh", params={"subject": "alice"}
    )
    assert refreshed.status_code == 200, refreshed.text
    # 确认是受理与续签的依据，不是「正在取」（b041a2a，11-03）：没拿到的那一项仍待确认
    assert [i["status"] for i in refreshed.json()["items"]] == [
        "resolved",
        "to_confirm",
    ]
    chosen = refreshed.json()["items"][0]["chosen"][0]
    pin = {
        "material_id": chosen["material_id"],
        "version_no": chosen["version_no"],
        "sha256": chosen["sha256"],
        "basis": "display",
        "basis_ref": "app:knowbench",
    }
    grant = await client.post(
        f"{BASE}/service/run-grants/by-confirmation",
        json={
            "subject": "alice",
            "confirmation_id": confirmation_id,
            "resolution_id": rid,
            "revision": refreshed.json()["revision"],
            "ref": "knowbench:k-1",
            "items": [pin],
        },
    )
    # 这张确认没带任务：对不上
    assert grant.json()["code"] == "confirmation_mismatch"
    state["service"] = "knowfeed"
    denied = await client.post(
        f"{BASE}/service/resolutions/{rid}/refresh", params={"subject": "alice"}
    )
    assert denied.json()["code"] == "service_scope_denied"

    # 用户确认前改了清单（换主体）：整份换掉重新解析，出新修订（decisions ⑭）
    revised = await client.put(
        f"{BASE}/resolutions/{rid}/needs",
        json={"needs": [{**need, "subject": "000858.SZ"}]},
    )
    assert revised.status_code == 201, revised.text
    assert revised.json()["revision"] == refreshed.json()["revision"] + 1
    assert {i["key"]["subject"] for i in revised.json()["items"]} == {"000858.SZ"}


async def test_knowfeed_delivers_public_originals_and_references(api):
    """2b：knowfeed 交公开原件（只存一份）、给提了需求的用户记引用。"""
    client, state = api
    params = {
        "channel": "cninfo",
        "channel_doc_id": "1219876543",
        "name": "贵州茅台2025年年度报告.csv",
        "subject": "600519.SH",
        "doc_type": "annual_report",
        "period_start": "2025-01-01",
        "period_end": "2025-12-31",
        "disclosed_on": "2026-03-28",
    }
    state["service"] = "knowbench"
    denied = await client.post(
        f"{BASE}/service/public-originals",
        params=params,
        content=CSV,
        headers=header(report_origin()),
    )
    assert (denied.status_code, denied.json()["code"]) == (403, "service_scope_denied")
    state["service"] = "knowfeed"
    for invalid in ({}, {"X-SunMoon-Origin": "{}"}):
        missing = await client.post(
            f"{BASE}/service/public-originals",
            params=params,
            content=CSV,
            headers=invalid,
        )
        assert missing.status_code == 422
    made = await client.post(
        f"{BASE}/service/public-originals",
        params=params,
        content=CSV,
        headers=header(report_origin()),
    )
    assert made.status_code == 201, made.text
    assert made.json()["created"] is True and made.json()["version_no"] == 1
    again = await client.post(
        f"{BASE}/service/public-originals",
        params=params,
        content=CSV,
        headers=header(report_origin()),
    )
    assert again.json()["created"] is False
    assert again.json()["material_id"] == made.json()["material_id"]
    conflict = await client.post(
        f"{BASE}/service/public-originals",
        params=params,
        content=CSV + b"42,43\n",
        headers=header(report_origin()),
    )
    assert (conflict.status_code, conflict.json()["code"]) == (409, "original_review")
    refs = await client.post(
        f"{BASE}/service/public-originals/{made.json()['material_id']}/references",
        json={"version_no": 1, "references": [{"subject": "alice", "ref": "basis-1"}]},
    )
    assert refs.json() == {"recorded": 1}
    shelf = await state["library"].repo.shelf("alice")
    assert [(e.material.id, e.category, e.material.content_origin) for e in shelf] == [
        (made.json()["material_id"], "collected", "disclosure")
    ]
    listed = (await client.get(f"{BASE}/preparation/materials")).json()
    assert [e["material_id"] for e in listed] == [made.json()["material_id"]]


async def _table_grant(api):
    client, state = api
    params = {
        "channel": "cninfo",
        "channel_doc_id": "ar-600519-2025",
        "name": "maotai-2025.pdf",
        "subject": "600519.SH",
        "doc_type": "annual_report",
        "period_start": "2025-01-01",
        "period_end": "2025-12-31",
    }
    state["service"] = "knowfeed"
    made = (
        await client.post(
            f"{BASE}/service/public-originals",
            params=params,
            content=b"%PDF-1.7\nreport",
            headers=header(observed_report()),
        )
    ).json()
    order = incoming(made["material_id"], 1, report_origin(), "table")
    grant = await client.post(
        f"{BASE}/processing/grants",
        json=order.model_dump(mode="json"),
    )
    assert grant.status_code == 201, grant.text
    return made, order, f"{BASE}/processing/grants/{grant.json()['grant_id']}/facts"


@pytest.mark.parametrize(
    "scenario",
    ["wrong_scale", "similar_label", "unknown_unit", "raw_only", "empty_standard"],
)
async def test_facts_use_authorized_mapping(api, db, scenario):
    from test_durable_delivery_db import sql

    client, _ = api
    _, order, path = await _table_grant(api)
    scope = dict(
        period_end="2025-12-31", duration="year", consolidation="consolidated", page=88
    )
    raw = dict(
        **scope,
        statement_label="合并利润表",
        row_no=3,
        label="营业总收入" if scenario == "similar_label" else "营业收入",
        value="1500",
        unit="待核" if scenario == "unknown_unit" else "万元",
    )
    payload: dict[str, object] = dict(processor_version=order.rule, raw=[raw])
    if scenario in ("wrong_scale", "similar_label"):
        payload["standard"] = [
            dict(
                **scope,
                code="IS.REVENUE",
                rule="not-published",
                derived_from=[0],
                value="150000000000" if scenario == "wrong_scale" else "15000000",
            )
        ]
    elif scenario == "empty_standard":
        payload["standard"] = []
    written = await client.post(path, json=payload)
    counts = [
        await sql(db, "select count(*) from " + table)
        for table in ("user_data_rendition", "user_data_fact_raw", "user_data_fact")
    ]
    if "standard" in payload:
        assert written.status_code == 422 and counts == [0, 0, 0]
        assert await sql(db, "select count(*) from data_case") == 0
    elif scenario == "unknown_unit":
        assert written.status_code == 201 and counts == [1, 1, 0]
        assert await sql(db, "select unit from user_data_fact_raw") == "待核"
    else:
        assert written.status_code == 201 and counts == [1, 1, 1]
        assert await sql(db, "select value from user_data_fact") == 15000000


async def test_facts_written_by_knowfeed_and_queried_by_run_and_market(
    market_rule, api
):
    """KnowFeed 交原文，KnowBase 对照获准规则换算，按运行与市场查。"""
    client, state = api
    made, order, path = await _table_grant(api)
    written = await client.post(
        path,
        json={
            "processor_version": order.rule,
            "raw": [
                {
                    "label": "营业收入",
                    "value": "1500",
                    "unit": "万元",
                    "period_end": "2025-12-31",
                    "duration": "year",
                    "consolidation": "consolidated",
                    "statement_label": "合并利润表",
                    "row_no": 3,
                    "page": 88,
                }
            ],
        },
    )
    assert written.status_code == 201, written.text
    assert written.json()["kind"] == "table"

    market = await client.post(f"{BASE}/market-facts", json={"codes": ["IS.REVENUE"]})
    assert market.status_code == 200, market.text
    assert [(r["subject"], r["page"]) for r in market.json()] == [("600519.SH", 88)]
    chart = (await client.get(f"{BASE}/chart")).json()
    assert chart["version"] == chart_of_accounts.CHART_VERSION and "gross_margin" in {
        m["key"] for m in chart["metrics"]
    }

    # 公开原件不在他的总栏里，经授权或查事实读
    hidden = await client.get(f"{BASE}/materials/{made['material_id']}")
    assert hidden.status_code == 404
    signed = await client.post(
        f"{BASE}/run-grants",
        json={
            "process": "delegation",
            "ref": "task-facts",
            "items": [
                {
                    "material_id": made["material_id"],
                    "version_no": 1,
                    "sha256": made["sha256"],
                    "basis": "public",
                    "basis_ref": "public:disclosure",
                }
            ],
        },
    )
    assert signed.status_code == 201, signed.text
    state["service"] = "knowbench"
    run = await client.post(
        f"{BASE}/run-facts",
        json={"run_ref": "task-facts", "beneficiary": "alice", "codes": ["IS.REVENUE"]},
    )
    assert run.status_code == 200, run.text
    assert [(r["value"], r["rendition_no"]) for r in run.json()] == [
        ("15000000.000000", 1)
    ]


async def test_supplier_query_survives_create_read_and_refresh(api):
    from test_source_query_db import need

    client, _ = api
    created = await client.post(
        f"{BASE}/resolutions",
        json={
            "consumer": "expert:1",
            "contract_version": "data-request/v1",
            "needs": [need().as_dict()],
            "params": {"task_date": "2026-11-27"},
        },
    )
    assert created.status_code == 201, created.text
    data = created.json()
    url = f"{BASE}/resolutions/{data['resolution_id']}"
    for response in (
        created,
        await client.get(url),
        await client.post(url + "/refresh"),
    ):
        assert response.is_success, response.text
        query = response.json()["items"][0]["key"]["source_query"]
        assert query == data["items"][0]["key"]["source_query"]
        assert query["request_id"]
        assert {
            key: value for key, value in query.items() if key != "request_id"
        } == need().as_dict()["source_query"]


async def test_market_rechecks_each_trade_without_regranting(db, api):
    client, state = api
    lib = state["library"]
    material, version = await place_file(
        db, lib, "alice", "transactions.csv", CSV, license_="sale", attest=True
    )
    one, two = [
        await lib.purchase("alice", material.id, "bob", ref) for ref in ("T1", "T2")
    ]
    await place_file(db, lib, "alice", None, CSV + b"2026,8\n", base=(material.id, 1))
    path = BASE + "/service/purchases/check"
    line = dict(
        seller="alice",
        buyer="bob",
        material_id=material.id,
        version_no=1,
        sha256=version.sha256,
    )
    query = {
        "role": "buyer",
        "items": [dict(line, transaction_ref=r) for r in ("T1", "T2")],
    }
    state["service"] = "knowlab"
    assert (await client.post(path, json=query)).status_code == 403
    state["service"] = "knowmart"

    async def read(**change):
        res = await client.post(path, json={**query, **change})
        assert res.status_code == 200, res.text
        return {r["transaction_ref"]: r["holding_id"] for r in res.json()["items"]}

    assert await read() == {"T1": one.id, "T2": two.id}
    owner = await lib.get("alice", material.id)
    assert await read(role="seller") == {"T1": owner.holding.id, "T2": owner.holding.id}
    for change in (
        {"seller": "eve"},
        {"buyer": "eve"},
        {"version_no": 2},
        {"sha256": "e" * 64},
    ):
        assert await read(items=[dict(line, transaction_ref="T1", **change)]) == {
            "T1": None
        }
    await lib.revoke_purchase("alice", material.id, "bob", "T1")
    assert await read() == {"T1": None, "T2": two.id}
    assert len(await lib.repo.holdings_of("bob", material.id)) == 1


async def test_owner_confirmed_filing_matches_origin_not_name(api):
    from uuid import uuid4

    client, state = api
    base = f"{BASE}/personal-filings"
    path = f"{base}/{uuid4()}"
    content = b"price,weight\n15,20\n"
    file = dict(
        beneficiary="alice",
        task=str(uuid4()),
        run=str(uuid4()),
        delivery=str(uuid4()),
        revision=1,
        file=str(uuid4()),
        version=2,
        name="price.csv",
        sha256=hashlib.sha256(content).hexdigest(),
        incomplete=False,
        can_retain=True,
        task_started_at="2026-11-10T12:30:00+08:00",
        task_finished_at="2026-11-10T12:45:00+08:00",
    )
    state["service"] = "knowlab"
    assert (await client.put(path, params=file, content=content)).status_code == 403
    state["service"] = "knowbench"
    denied = await client.post(base + "/check", json={**file, "can_retain": False})
    assert denied.status_code == 403, denied.text
    assert (
        await client.put(path, params={**file, "can_retain": False}, content=content)
    ).status_code == 403
    assert (await client.post(base + "/check", json=file)).json() is None
    bad = await client.put(path, params=file, content=content + b"changed")
    assert bad.status_code == 409, bad.text
    assert (await client.get(path, params={"beneficiary": "alice"})).json() is None
    saved = await client.put(path, params=file, content=content)
    assert saved.status_code == 200, saved.text
    receipt = saved.json()
    assert receipt["sha256"] == file["sha256"]
    assert (await client.get(path, params={"beneficiary": "alice"})).json() == receipt
    assert (await client.get(path, params={"beneficiary": "bob"})).json() is None
    assert (await client.post(base + "/check", json=file)).json() == receipt
    assert (await client.put(path, params=file, content=content)).json() == receipt
    assert (
        await client.put(path, params={**file, "name": "price2.csv"}, content=content)
    ).status_code == 409
    other = {**file, "file": str(uuid4())}
    assert (await client.put(path, params=other, content=content)).status_code == 409
    second = await client.put(f"{base}/{uuid4()}", params=other, content=content)
    assert second.json()["material_id"] != receipt["material_id"]
    entry = await state["library"].get("alice", receipt["material_id"])
    assert entry.material.provenance["workspace"]["version"] == 2
    assert not entry.material.in_output_zone
    assert entry.material.license == "self"
    await remove_from_web(client, receipt["material_id"])
    assert (await client.get(path, params={"beneficiary": "alice"})).json() == receipt
    assert (await client.post(base + "/check", json=file)).json() == receipt


@pytest.mark.parametrize("source", ["upload", "disclosure", "collected"])
async def test_three_fields_cannot_claim_any_origin(api, db, source):
    from original_sample import private_origin
    from test_collection_boundaries_db import beneficiaries
    from test_durable_delivery_db import sql
    from test_public_originals_db import REPORT_2025

    client, state = api
    state["service"] = "knowfeed"
    lib = state["library"]
    owner = "alice"
    if source == "upload":
        item, _ = await place_file(db, lib, owner, "report.csv", CSV, process=True)
        mid = item.id
    elif source == "disclosure":
        owner = "public:disclosure"
        item, _, _ = await lib.deliver_public_with_receipt(
            "knowfeed",
            "cninfo",
            "report-2025",
            "report.csv",
            CSV,
            REPORT_2025,
            origin=report_origin(),
        )
        mid = item.id
    else:
        [receipt] = await lib.deliver_collected(
            "knowfeed",
            "channel",
            "one",
            "report.csv",
            CSV,
            beneficiaries(),
            origin=private_origin(),
        )
        mid = receipt["material_id"]

    async def effects():
        return [
            await sql(db, "SELECT count(*) FROM " + table)
            for table in (
                "user_data_input_set",
                "user_data_run_grant",
                "user_data_run_grant_item",
                "user_data_read",
                "user_data_rendition",
                "reading_attempt",
                "outbox_message",
            )
        ]

    before = await effects()
    pending = (await client.get(f"{BASE}/processing/pending")).json()
    result = await client.post(
        f"{BASE}/processing/grants",
        json={"owner": owner, "material_id": mid, "version_no": 1},
    )
    assert result.status_code == 422
    assert await effects() == before
    assert (await client.get(f"{BASE}/processing/pending")).json() == pending


@pytest.mark.parametrize("source", ["disclosure", "collected"])
async def test_only_one_delivery_claim_and_withdrawal_matches_full_order(
    api, db, source
):
    import asyncio
    from uuid import uuid4

    from original_sample import private_origin
    from test_collection_boundaries_db import beneficiaries
    from test_durable_delivery_db import sql
    from test_public_originals_db import REPORT_2025

    client, state = api
    state["service"] = "knowfeed"
    lib = state["library"]
    if source == "disclosure":
        origin = report_origin()
        item, _, _ = await lib.deliver_public_with_receipt(
            "knowfeed",
            "cninfo",
            "report-2025",
            "report.csv",
            CSV,
            REPORT_2025,
            origin=origin,
        )
        mid, owner = item.id, "public:disclosure"
    else:
        origin = private_origin()
        [receipt] = await lib.deliver_collected(
            "knowfeed",
            "channel",
            "one",
            "report.csv",
            CSV,
            beneficiaries(),
            origin=origin,
        )
        mid, owner = receipt["material_id"], "alice"
    order = incoming(mid, 1, origin, "text", owner=owner, media="text/csv").model_dump(
        mode="json"
    )
    prefix = f"{BASE}/processing"
    take = f"{prefix}/grants"
    for changes in [
        dict(handoff=None),
        dict(handoff=str(uuid4())),
        dict(rule="unknown"),
    ]:
        invalid = await client.post(take, json={**order, **changes})
        assert invalid.status_code in (403, 409)
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 0
    results = await asyncio.gather(*(client.post(take, json=order) for _ in range(2)))
    assert sorted(r.status_code for r in results) == [201, 409]
    [grant] = [r.json()["grant_id"] for r in results if r.status_code == 201]
    assert await sql(db, "SELECT count(*) FROM user_data_input_set") == 1
    assert await sql(db, "SELECT count(*) FROM user_data_run_grant") == 1
    withdraw = f"{prefix}/withdrawals"
    for changes in [
        dict(owner="bob"),
        dict(handoff=str(uuid4())),
        dict(version_no=2),
        dict(rule="other"),
        dict(kind="pages"),
    ]:
        assert (
            await client.post(withdraw, json={**order, **changes})
        ).status_code == 404
    lookup = f"{prefix}/attempts/{order['operation']}"
    assert (await client.get(lookup)).json() == dict(order, status="unconfirmed")
    assert (await client.post(withdraw, json=order)).json() == dict(
        order, status="withdrawn"
    )
    write = await client.post(
        f"{take}/{grant}/renditions/text",
        params={"processor_version": order["rule"]},
        content=b"late",
    )
    assert write.status_code == 403
    assert await sql(db, "SELECT count(*) FROM user_data_rendition") == 0
    assert (await client.get(lookup)).json() == dict(order, status="withdrawn")

    from sqlalchemy.exc import DBAPIError
    from test_drop_legacy_data_db import _run
    from test_durable_delivery_db import ROOT

    target = next((ROOT / "alembic/versions").glob("*_0051_arrival_readings.py"))
    with pytest.raises(DBAPIError, match="cannot drop arrival processing evidence"):
        async with db() as session, session.begin():
            await (await session.connection()).run_sync(_run, [target], "downgrade")
    assert (await client.get(lookup)).json() == dict(order, status="withdrawn")


async def test_unknown_identity_rule_keeps_evidence_without_admitting_the_file(api, db):
    import json

    from test_durable_delivery_db import sql

    client, state = api
    state["service"] = "knowfeed"
    evidence = report_origin().model_dump(mode="json") | {"kind": "pending_record"}
    result = await client.post(
        f"{BASE}/service/public-originals",
        params=dict(
            channel="exchange",
            channel_doc_id="test-01",
            name="sample.csv",
            subject="600519.SH",
            doc_type="other_table",
        ),
        content=CSV,
        headers={"X-SunMoon-Origin": json.dumps(evidence)},
    )
    assert result.status_code == 409, result.text
    assert result.json()["code"] == "original_review"
    assert (
        await sql(db, "select reason from knowledge_arrival where decision='review'")
        == "unknown_rule"
    )
    for table in [
        "user_data_item",
        "user_data_holding",
        "user_data_read",
        "reading_attempt",
        "user_data_run_grant",
    ]:
        assert await sql(db, f"select count(*) from {table}") == 0


async def prepared_edition(api, app="knowbench"):
    client, state = api
    state["owner"] = Owner("alice", app)
    mid = (
        await upload_entry(
            client,
            "scope.csv",
            subject="600519.SH",
            doc_type="statistical_data",
            confirm=True,
        )
    )["material"]["material_id"]
    await set_display(state["library"], "alice", mid, app)
    request = {
        "consumer": "expert:sample@1",
        "contract_version": "data-request/v1",
        "task_ref": "knowbench:task:b707b39a-8781-4503-84fb-5e04163dd226",
        "needs": [
            {
                "key": "source",
                "name": "统计原表",
                "subject": "600519.SH",
                "doc_type": "statistical_data",
                "formats": ["csv"],
                "period": {"kind": "none"},
            }
        ],
        "params": {"task_date": "2026-10-27"},
    }
    posted = await client.post(f"{BASE}/resolutions", json=request)
    assert posted.status_code == 201, posted.text
    created = posted.json()
    assert created["items"][0]["status"] == "resolved", created
    return mid, request, created


async def test_verification_reopens_one_revision_only_for_the_right_person(api):
    client, state = api
    mid, request, created = await prepared_edition(api)
    root = "/api/web/v1/library"
    ref = created["resolution_id"] + ".1.0"
    index = f"{root}/materials/{mid}/versions/1/verifications"
    address = f"{root}/verifications/{ref}"
    response = await client.get(address)
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    data = response.json()
    assert data["reference"] == ref and data["task_ref"] == request["task_ref"]
    assert data["status"] == "resolved" and data["name"] == "统计原表"
    [choice] = data["editions"]
    assert choice["material_id"] == mid and choice["version_no"] == 1
    assert choice["finding"]["reason"] == "display" and choice["prior"] is None
    assert (await client.get(index)).json()["entries"][0]["reference"] == ref
    for path in (address[:-1] + "1", address[:-3] + "2.0", index.replace("/1/", "/2/")):
        assert (await client.get(path)).status_code == 404
    state["owner"] = Owner("bob", "knowbench")
    for path in (address, index):
        assert (await client.get(path)).status_code == 404
    state["owner"] = Owner("alice", "knowbench")
    await set_display(state["library"], "alice", mid, "knowbench", visible=False)
    unavailable = await client.get(address)
    assert unavailable.status_code == 404 and mid not in unavailable.text
    assert (await client.get(index)).json()["entries"] == []
    assert (await client.post(address)).status_code == 405


@pytest.mark.parametrize("app", ["knowbench", "knowlab"])
async def test_assignment_cannot_omit_or_substitute_its_reviewed_edition(
    api, db, app, monkeypatch
):
    import asyncio

    from test_durable_delivery_db import sql

    c, state = api
    mid, request, created = await prepared_edition(api, app)
    candidate = created["items"][0]["chosen"][0]
    service = app == "knowlab"
    endpoint = BASE + ("/service" if service else "") + "/run-grants"
    grant = {
        "process": "test" if service else "delegation",
        "ref": request["task_ref"],
        "items": [
            {
                "material_id": mid,
                "version_no": 1,
                "sha256": candidate["sha256"],
                "basis": "display",
                "basis_ref": f"app:{app}",
            }
        ],
    }
    if service:
        grant["beneficiary"] = "alice"
    omitted = await c.post(endpoint, json=grant)
    assert omitted.status_code == 409, omitted.text
    selection = {"resolution_id": created["resolution_id"], "revision": 1}
    wrong = await c.post(
        endpoint, json={**grant, "ref": "another", "reviewed": selection}
    )
    assert wrong.status_code == 403, wrong.text
    url = f"{BASE}/resolutions/" + selection["resolution_id"] + "/needs"
    # Revise after the caller has read the grant pins and before the repository
    # writes either the input set or the grant. The write must recheck the list.
    grants = state["runs"].runs
    original_add = grants.add_grant
    checked, resume = asyncio.Event(), asyncio.Event()

    async def pause(*args, **kwargs):
        checked.set()
        await resume.wait()
        return await original_add(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(grants, "add_grant", pause)
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            pending = group.create_task(
                c.post(endpoint, json={**grant, "reviewed": selection})
            )
            await checked.wait()
            revised = await c.put(url, json={"needs": request["needs"]})
            resume.set()
    assert revised.status_code == 201 and revised.json()["revision"] == 2, revised.text
    assert pending.result().status_code == 409, pending.result().text
    stale = await c.post(endpoint, json={**grant, "reviewed": selection})
    assert stale.status_code == 409, stale.text
    assert await sql(db, "select count(*) from user_data_run_grant") == 0
    assert await sql(db, "select count(*) from user_data_input_set") == 0
    accepted = {**selection, "revision": 2}
    issued = await c.post(endpoint, json={**grant, "reviewed": accepted})
    assert issued.status_code == 201, issued.text
    assert issued.json()["reviewed"] == accepted
    await refuses_downgrade(db, "0091", "preserve reviewed grants")
    assert await sql(db, "select resolution_revision from user_data_run_grant") == 2
    state["service"] = "knowbench"
    receipt = await c.get(BASE + "/run-grants/" + issued.json()["grant_id"])
    assert receipt.json()["reviewed"] == accepted
