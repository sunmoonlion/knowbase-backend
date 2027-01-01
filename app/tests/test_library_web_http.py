"""knowbase web端自家的资料库接口与管理端（SDD 0044）：走一遍 HTTP，库是真的。

web端凭本人会话、管理端凭管理会话，复用 `user-data/v2` 的同一套服务；另核两条新的
服务接口：knowmart 成批核条目、knowfeed 生成新需求前核订阅范围同意。
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
from description_support import edit_description
from fastapi import FastAPI
from intake_support import place_file
from reading_support import claim as claim_reading
from reading_support import historical_revision
from test_durable_delivery_db import db as db
from test_user_data import CSV, Clock, MemoryObjects
from web_transfer import (
    address,
    append_entry,
    details,
    review,
    stage,
)
from web_transfer import (
    create_file as _create,
)
from web_transfer import (
    upload_entry as _upload,
)

from app.application.services.user_library_service import UserLibraryService
from app.application.services.user_run_service import UserRunService
from app.domain.recognition import RULES_VERSION
from app.infrastructure.external.first_page import read_first_page
from app.infrastructure.repositories.user_library import SqlUserLibraryRepository
from app.infrastructure.repositories.user_runs import SqlUserRunRepository
from app.interfaces.endpoints import (
    library_web_routes,
    reading_marks,
    reading_references,
    user_data_admin_routes,
    user_library_routes,
    user_run_routes,
)
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.main import app as real_app

WEB = "/api/web/v1/library"
ADMIN = "/api/admin/v1/user-data"
INTERNAL = "/api/internal/v2/user-data"


@pytest.fixture
def api(db):
    objects, clock = MemoryObjects(), Clock()
    service = UserLibraryService(
        SqlUserLibraryRepository(lambda: db),
        objects,
        prefix="p",
        clock=clock,
        first_page=read_first_page,
    )
    runs = UserRunService(
        SqlUserLibraryRepository(lambda: db),
        SqlUserRunRepository(lambda: db),
        objects,
        prefix="p",
        clock=clock,
    )
    app = FastAPI()
    register_exception_handlers(app)
    for module in (
        library_web_routes,
        reading_marks,
        reading_references,
        user_data_admin_routes,
        user_library_routes,
        user_run_routes,
    ):
        app.include_router(module.router, prefix="/api")
    state = {"user": "alice", "admin": "ops-1", "service": "knowmart"}
    services = SimpleNamespace(library=service, runs=runs, clock=clock, api=app, db=db)

    async def session():
        async with db() as s:
            yield s

    overrides = app.dependency_overrides
    overrides[reading_marks.get_db_session] = session
    overrides[library_web_routes.get_web_current_user] = lambda: SimpleNamespace(
        subject=state["user"]
    )
    overrides[user_data_admin_routes.require_knowbase_admin] = lambda: SimpleNamespace(
        subject=state["admin"]
    )
    overrides[user_library_routes.internal_host_only] = lambda: None
    overrides[user_library_routes.get_user_library_service] = lambda: service
    overrides[user_run_routes.get_user_run_service] = lambda: runs
    caller = lambda: SimpleNamespace(  # noqa: E731
        caller=state["service"], principal=SimpleNamespace(subject="svc-1")
    )
    overrides[user_library_routes.require_purchase_service] = caller
    overrides[user_library_routes.require_supply_service] = caller
    overrides[user_library_routes.require_directory_service] = caller
    overrides[user_library_routes.require_binding_check_service] = caller
    overrides[user_library_routes.require_subscribing_owner] = lambda: SimpleNamespace(
        subject=state["user"], app="knowfeed"
    )
    overrides[user_run_routes.require_grant_test_service] = caller
    overrides[user_run_routes.require_directory_service] = caller
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://knowbase"
    )
    return client, state, services


async def test_recognize_then_upload_with_the_confirmed_description(api):
    client, _, _ = api
    usage = (await client.get(f"{WEB}/usage")).json()
    assert usage["bytes_used"] == 0 and usage["quota_bytes"] == 1024**3
    assert usage["max_item_bytes"] == 50 * 1024 * 1024
    assert ".pdf" in usage["accepted"] and ".md" in usage["accepted"]
    vocabulary = (await client.get(f"{WEB}/vocabulary")).json()
    fields = {a["code"]: a for a in vocabulary["attributes"]}
    assert (
        vocabulary["doc_types"]["research_company"]["class"]
        == fields["analysts"]["applies_to"]
        == "research"
    )
    assert fields["analysts"]["max_items"] == 20
    assert fields["analysts"]["max_text"] == 100

    page = "证券研究报告\n华泰证券研究所\n分析师：王五\n投资评级：增持\n2026年10月20日"
    url = await stage(client, page.encode(), "宁德时代（300750）公司点评.txt")
    verified = await review(client, url)
    body = verified["recognition"]
    assert body["rules_version"] == RULES_VERSION and body["read_first_page"] is True
    d = body["description"]
    assert (d["subject"], d["doc_type"], d["doc_class"]) == (
        "300750.SZ",
        "research_company",
        "research",
    )
    assert d["attributes"]["institution"] == "华泰证券"
    assert d["attributes"]["rating"] == "增持"
    bad = await client.post(address(), json=details(b"MZ", "x.exe"))
    assert bad.status_code == 422
    created = await client.post(
        url + "/save",
        json={
            "review": verified["review"],
            "action": "new",
            "description": {
                "subject": "300750.SZ",
                "doc_type": "research_company",
                "disclosed_on": "2026-10-20",
                "classification_revision": 1,
                "attributes": {"institution": "华泰证券", "rating": "买入"},
                "confirm": True,
            },
        },
    )
    assert created.status_code == 200, created.text
    entry = (
        await client.get(f"{WEB}/materials/{created.json()['material_id']}")
    ).json()
    assert entry["material"]["description"]["status"] == "confirmed"
    assert entry["material"]["description"]["attributes"]["rating"] == "买入"
    assert entry["shown"] == []
    material_id = entry["material"]["material_id"]
    history = (await client.get(f"{WEB}/materials/{material_id}/history")).json()
    assert history[0]["what"] == "recognized"
    recognized = history[0]["after"]
    assert (
        recognized["rules_version"] == RULES_VERSION and recognized["confirmed"] is True
    )
    assert recognized["values"]["attributes"]["rating"] == "增持"
    assert (await _create(client, "a.csv", attributes="[")).status_code == 422


async def test_raising_the_license_at_upload_needs_and_logs_the_attestation(api):
    client, _, _ = api
    denied = await _create(client, "a.csv", license="sale")
    assert (denied.status_code, denied.json()["code"]) == (422, "attest_required")
    entry = await _upload(client, "a.csv", license="sale", attest=True)
    material_id = entry["material"]["material_id"]
    assert entry["material"]["license"] == "sale"
    history = (await client.get(f"{WEB}/materials/{material_id}/history")).json()
    assert [h["after"] for h in history if h["what"] == "license"] == [
        {"license": "sale", "attested": True, "at": "upload"}
    ]


async def test_upload_navigation_cannot_grant_display(api):
    client, _, _ = api
    origin = {"from": "knowbench", "ref": "t:1"}
    rejected = await client.post(
        f"{WEB}/materials", params={"name": "old.csv", **origin}, content=CSV
    )
    assert rejected.status_code == 405
    assert (await client.post(f"{WEB}/recognitions", content=CSV)).status_code == 404
    assert (await _create(client, "old.csv", description=origin)).status_code == 422
    assert (await client.get(f"{WEB}/materials")).json()["items"] == []
    entry = await _upload(client, "缺的那份.csv")
    path = f"{WEB}/materials/{entry['material']['material_id']}"
    for source in ("knowbench", "knowfeed", "evil"):
        old = await client.post(
            path + "/versions", params={"from": source}, content=CSV
        )
        assert old.status_code == 405
    material = entry["material"]["material_id"]
    added = await append_entry(client, material, CSV + b"2024,11\n")
    assert added["version_no"] == 2
    version = (await client.get(path, params={"version_no": 2})).json()
    assert entry["shown"] == version["shown"] == []
    assert (await client.get(path + "/uses")).json() == []
    # 本人明确设置的展示偏好仍有效，不改为来源应用授予。
    from uuid import uuid4

    assert (
        await client.put(
            f"{WEB}/display-preference",
            json=dict(
                operation_id=str(uuid4()),
                revision=0,
                upload=["knowbench", "knowlab"],
                collected=[],
            ),
        )
    ).status_code == 200
    both = await _upload(client, "d.csv")
    assert sorted(both["shown"]) == ["app:knowbench", "app:knowlab"]
    uses = await client.get(f"{WEB}/materials/{both['material']['material_id']}/uses")
    assert {u["created_via"] for u in uses.json()} == {"default-display"}


async def test_shelf_detail_buttons_impact_and_delete(api):
    client, state, services = api
    entry = await _upload(client)
    material_id = entry["material"]["material_id"]
    shown = await client.post(
        f"{WEB}/materials/{material_id}/uses", json={"use": "market"}
    )
    assert shown.status_code == 201
    listed = (
        await client.get(f"{WEB}/materials", params={"category": "uploaded"})
    ).json()["items"]
    assert [(e["material"]["material_id"], e["shown"]) for e in listed] == [
        (material_id, ["market"])
    ]
    impact = (await client.get(f"{WEB}/materials/{material_id}/impact")).json()
    assert impact == {
        "other_holders": 0,
        "market": True,
        "bound_experts": [],
        "frozen_experts": [],
        "active_grants": 0,
    }
    versions = (await client.get(f"{WEB}/materials/{material_id}/versions")).json()
    assert [v["version_no"] for v in versions] == [1]
    added = await append_entry(client, material_id, CSV + b"2024,11\n")
    assert added["version_no"] == 2
    got = await client.get(f"{WEB}/materials/{material_id}/versions/1/content")
    assert got.content == CSV and got.headers["Content-Disposition"] == "attachment"
    history = (
        await client.get(f"{WEB}/materials/{material_id}/reads?version_no=1")
    ).json()
    assert history["next_before"] is None
    reads = history["items"]
    assert reads[0]["version_no"] == 1 and reads[0]["mine"]
    assert (await client.get(f"{WEB}/my-reads")).json() == history
    assert (await client.get(f"{WEB}/my-reads?version_no=1")).json() == history
    assert (await client.get(f"{WEB}/my-reads?version_no=2")).json()["items"] == []
    assert [(r["operation"], r["app"]) for r in reads] == [
        ("owner-download", "knowbase")
    ]
    renditions = await client.get(
        f"{WEB}/materials/{material_id}/versions/1/renditions"
    )
    assert renditions.json() == []
    later = await client.post(f"{WEB}/materials/{material_id}/versions/2/processing")
    assert later.status_code == 422
    path = f"{WEB}/materials/{material_id}/versions/2/processing"
    [option] = (await client.get(path)).json()
    action = {"kind": "text", "operation": str(uuid.uuid4()), "quote": option["quote"]}
    later = await client.post(path, json=action)
    assert later.status_code == 201 and later.json()["status"] == "queued"
    assert (
        await client.get(path, params={"operation": action["operation"]})
    ).json() == [later.json()]
    assert (await client.delete(path + "/" + action["operation"])).json()[
        "status"
    ] == "withdrawn"

    state["user"] = "bob"  # 别人的看不到、删不了
    assert (await client.get(f"{WEB}/materials/{material_id}")).status_code == 404
    assert (await client.delete(f"{WEB}/materials/{material_id}")).status_code == 404
    state["user"] = "alice"
    assert (await client.delete(f"{WEB}/materials/{material_id}")).status_code == 204
    assert (await client.get(f"{WEB}/materials")).json()["items"] == []


async def test_platform_withdrawals_and_subscription_read_scope(api):
    client, state, services = api
    material_id = (await _upload(client))["material"]["material_id"]
    # knowlab 凭本人令牌留下平台孵化的依据（这里直接走服务）
    await services.library.consent_platform(
        "alice", "knowlab", "incubate", "i-7", [(material_id, None)]
    )
    assert (await client.get(f"{WEB}/platform-consents")).status_code == 404
    index = f"{WEB}/authorizations?kind=platform&state=active"
    listed = (await client.get(index)).json()["items"]
    assert len(listed) == 1
    consent = listed[0]
    assert (consent["app"], consent["purpose"], consent["reference"]) == (
        "knowlab",
        "incubate",
        "i-7",
    )
    assert (consent["material_id"], consent["version_no"]) == (material_id, 1)
    assert consent["operator_reads"] == 0 and consent["expires_at"] is None
    path = f"{WEB}/platform-consents/knowlab/incubate/i-7"
    assert (await client.delete(path)).status_code in (404, 405)
    before = (await client.get(path + "/preview")).json()
    assert (
        before["items"] == [{"material_id": material_id, "version_no": 1}]
        and before["stop"] == []
    )
    action = {
        "operation_id": str(uuid.uuid4()),
        "preview_id": before["preview_id"],
        "revision": before["revision"],
    }
    assert (
        await client.post(
            path + "/withdraw", json={**action, "revision": str(uuid.uuid4())}
        )
    ).status_code == 409
    assert (
        await client.post(path + "/withdraw", json={**action, "override": True})
    ).status_code == 422
    assert (await client.get(index)).json()["items"] == listed
    state["user"] = "bob"
    assert (await client.get(path + "/preview")).status_code == 404
    assert (await client.post(path + "/withdraw", json=action)).status_code == 404
    state["user"] = "alice"
    gone = await client.post(path + "/withdraw", json=action)
    assert gone.status_code == 200 and gone.json()["preview"] == before
    assert (await client.get(index)).json()["items"] == []
    assert (await client.post(path + "/withdraw", json=action)).json() == gone.json()
    assert (
        await client.post(
            path + "/withdraw", json={**action, "operation_id": str(uuid.uuid4())}
        )
    ).status_code == 409
    lookup = f"{WEB}/platform-withdrawals?operation_id=" + action["operation_id"]
    assert (await client.get(lookup)).json() == [gone.json()]
    state["user"] = "bob"
    assert (await client.get(lookup)).status_code == 404
    state["user"] = "alice"

    scope = {
        "by": "url",
        "starts_on": services.clock().date().isoformat(),
        "ends_on": "2027-04-27",
        "purpose": "看央行公告",
        "urls": ["https://www.pbc.gov.cn/rss"],
    }
    made = await client.put(f"{INTERNAL}/subscriptions/s-1/revisions/1", json=scope)
    assert made.status_code == 200, made.text
    assert [
        s["subscription_id"] for s in (await client.get(f"{WEB}/subscriptions")).json()
    ] == ["s-1"]
    state["service"] = "knowfeed"
    check = f"{INTERNAL}/service/subscriptions/s-1/revisions/1"
    live = await client.get(check, params={"subject": "alice"})
    assert live.status_code == 200 and live.json()["purpose"] == "看央行公告"
    # 总览只读。回原订阅由 KnowFeed 凭本人令牌按修订结束对应的依据。
    assert (
        await client.delete(f"{WEB}/subscriptions/s-1/revisions/1")
    ).status_code in (404, 405)
    [row] = (await client.get(f"{WEB}/authorizations?kind=subscription")).json()[
        "items"
    ]
    assert (row["reference"], row["revision"], row["purpose"]) == (
        "s-1",
        1,
        scope["purpose"],
    )
    gone = await client.delete(f"{INTERNAL}/subscriptions/s-1/revisions/1")
    assert gone.status_code == 204
    assert (await client.get(f"{WEB}/subscriptions")).json() == []
    after = await client.get(check, params={"subject": "alice"})
    assert (after.status_code, after.json()["code"]) == (404, "subscription_not_found")
    state["service"] = "knowmart"
    denied = await client.get(check, params={"subject": "alice"})
    assert (denied.status_code, denied.json()["code"]) == (403, "service_scope_denied")


async def test_output_converts_to_data_and_account_settings(api):
    client, state, services = api
    assert (await client.get(f"{WEB}/account")).status_code == 404
    from uuid import uuid4

    url = WEB + "/display-preference"
    off = dict(operation_id=str(uuid4()), revision=0, upload=[], collected=[])
    acked = await client.put(url, json=off)
    assert acked.json()["revision"] == 1 and acked.json()["upload"] == []
    assert (await client.get(url)).json() == acked.json()
    assert (await client.get(f"{WEB}/experts")).json() == []

    from workspace_history import historical_output

    output, _ = await historical_output(
        services.runs, "alice", "task-1", "run-1", "结论.md", "# 结论\n".encode()
    )
    outputs = (
        await client.get(f"{WEB}/materials", params={"category": "output"})
    ).json()["items"]
    assert [e["material"]["material_id"] for e in outputs] == [output.id]
    base = f"{WEB}/materials/{output.id}"
    assert (await client.post(base + "/convert", json={})).status_code == 422
    check = await client.get(base + "/conversion")
    assert check.json() == dict(
        source=output.id, version=1, maximum="self", saved=False, available=[]
    )
    converted = await client.post(
        f"{WEB}/materials/{output.id}/convert",
        json={
            "operation": "d4683a6b-f673-4fd3-a4c1-852e7684019b",
            "name": "结论（数据）.md",
        },
    )
    assert converted.status_code == 201, converted.text
    body = converted.json()
    assert body["category"] == "uploaded"
    assert body["material"]["provenance"]["converted_from"] == output.id
    check = await client.get(
        base + "/conversion",
        params={"operation": "d4683a6b-f673-4fd3-a4c1-852e7684019b"},
    )
    assert check.json()["available"] == [body["material"]["material_id"]]
    assert check.json()["saved"]
    await services.library.remove("alice", body["material"]["material_id"])
    check = await client.get(base + "/conversion")
    assert check.json()["saved"] and check.json()["available"] == []


async def test_market_offer_states_for_knowmart(api):
    client, state, services = api
    on_sale = (await _upload(client, "卖.csv", license="sale", attest=True))[
        "material"
    ]["material_id"]
    lowered = (await _upload(client, "改低.csv", license="sale", attest=True))[
        "material"
    ]["material_id"]
    not_handed = (await _upload(client, "没交.csv", license="sale", attest=True))[
        "material"
    ]["material_id"]
    deleted = (await _upload(client, "删了.csv", license="sale", attest=True))[
        "material"
    ]["material_id"]
    for material_id in (on_sale, lowered, deleted):
        await client.post(f"{WEB}/materials/{material_id}/uses", json={"use": "market"})
    await client.put(f"{WEB}/materials/{lowered}/license", json={"license": "self"})
    await client.delete(f"{WEB}/materials/{deleted}")
    items = [
        {"seller": "alice", "material_id": on_sale},
        {"seller": "alice", "material_id": lowered},
        {"seller": "alice", "material_id": not_handed},
        {"seller": "alice", "material_id": deleted},
        {"seller": "bob", "material_id": on_sale},
        {"seller": "alice", "material_id": "not-a-uuid"},
    ]
    got = await client.post(
        f"{INTERNAL}/service/market-offers/check", json={"items": items}
    )
    assert got.status_code == 200, got.text
    assert [i["state"] for i in got.json()["items"]] == [
        "offered",
        "not_for_sale",
        "gone",
        "gone",
        "gone",
        "gone",
    ]
    assert got.json()["items"][0] == {**items[0], "state": "offered"}
    empty = await client.post(
        f"{INTERNAL}/service/market-offers/check", json={"items": []}
    )
    assert empty.status_code == 422
    state["service"] = "knowlab"
    denied = await client.post(
        f"{INTERNAL}/service/market-offers/check", json={"items": items[:1]}
    )
    assert (denied.status_code, denied.json()["code"]) == (403, "service_scope_denied")


async def test_expert_binding_states_for_knowmart_and_knowlab(api):
    """专家所绑数据的状态与许可（0043 第 4.3 节）：knowmart 硬查、knowlab 预查。"""
    client, state, services = api
    shared = (await _upload(client, "可给别人.csv", license="via_expert", attest=True))[
        "material"
    ]["material_id"]
    own = (await _upload(client, "只许本人.csv"))["material"]["material_id"]
    deleted = (await _upload(client, "删了.csv", license="via_expert", attest=True))[
        "material"
    ]["material_id"]
    await client.delete(f"{WEB}/materials/{deleted}")
    items = [
        {"owner": "alice", "material_id": shared, "version_no": 1},
        {"owner": "alice", "material_id": own, "version_no": 1},
        {"owner": "alice", "material_id": deleted, "version_no": 1},
        {"owner": "alice", "material_id": shared, "version_no": 9},
        {"owner": "bob", "material_id": shared, "version_no": 1},
        {"owner": "alice", "material_id": "not-a-uuid", "version_no": 1},
    ]
    for caller in ("knowmart", "knowlab"):
        state["service"] = caller
        got = await client.post(
            f"{INTERNAL}/service/expert-bindings/check", json={"items": items}
        )
        assert got.status_code == 200, got.text
        assert [
            (i["state"], i["license"], i["shareable"]) for i in got.json()["items"]
        ] == [
            ("live", "via_expert", True),
            ("live", "self", False),
            ("deleted", "via_expert", False),
            ("gone", None, False),
            ("gone", None, False),
            ("gone", None, False),
        ]
    state["service"] = "knowfeed"
    denied = await client.post(
        f"{INTERNAL}/service/expert-bindings/check", json={"items": items[:1]}
    )
    assert (denied.status_code, denied.json()["code"]) == (403, "service_scope_denied")


async def test_admin_usage_vocabulary_and_disabled_materials(api, db):
    from sqlalchemy import text

    client, state, services = api
    material_id = (
        await _upload(
            client,
            industry="ind_0021",
            classification_revision=1,
            service_industries=["ind_0022"],
        )
    )["material"]["material_id"]
    async with db() as s, s.begin():
        await s.execute(
            text("INSERT INTO industry_import VALUES (:id,'银行',2,'ind_0021')"),
            {"id": material_id},
        )
    state["user"] = "bob"
    await _upload(client, "b.csv", confirm=True, doc_type="other_table")
    usage = (await client.get(f"{ADMIN}/usage")).json()
    page = (await client.get(f"{ADMIN}/usage?limit=1&offset=1")).json()
    assert page["users"] == usage["users"][1:]
    assert not (await client.get(f"{ADMIN}/materials?owner=alice&offset=1")).json()
    assert usage["quota_bytes"] == 1024**3
    assert {u["subject"]: u["materials"] for u in usage["users"]} == {
        "alice": 1,
        "bob": 1,
    }
    vocabulary = (await client.get(f"{ADMIN}/vocabulary")).json()
    assert vocabulary["version"] == vocabulary["vocabulary"]["version"] == 2
    policy = vocabulary["publication"]
    assert policy["revision"] == "2" and policy["source"] == "knowbase.publication"
    assert policy["rules"]["publication"]["relations"]
    assert policy["rules"]["observation"]["instants"] == ["observed_at"]
    assert "session" in policy["rules"]["bulletin"]["fields"]
    assert len(policy["digest"]) == 64 and material_id not in str(policy)
    assert {
        (s["status"], s["doc_type"], s["count"]) for s in vocabulary["descriptions"]
    } == {("unconfirmed", None, 1), ("confirmed", "other_table", 1)}

    nothing = await client.get(f"{ADMIN}/materials")
    assert (nothing.status_code, nothing.json()["code"]) == (422, "filter_required")
    found = (await client.get(f"{ADMIN}/materials", params={"owner": "alice"})).json()
    assert [m["material_id"] for m in found] == [material_id]
    disabled = await client.post(
        f"{ADMIN}/materials/{material_id}/disable", json={"reason": "违规内容"}
    )
    assert disabled.status_code == 204
    listed = (
        await client.get(f"{ADMIN}/materials", params={"disabled": "true"})
    ).json()
    assert [m["material_id"] for m in listed] == [material_id]
    assert listed[0]["disabled_at"] is not None
    state["user"] = "alice"  # 禁用了，本人也看不到了
    assert (await client.get(f"{WEB}/materials/{material_id}")).status_code == 404
    purged = await client.post(
        f"{ADMIN}/materials/{material_id}/purge", json={"reason": "依法删除"}
    )
    assert purged.json() == {"purged": True, "result": "purged"}
    async with db() as s:
        snapshot = (
            await s.execute(
                text("""
            SELECT i.industry,i.affiliations,i.classification_revision,m.item_id
            FROM user_data_item i LEFT JOIN industry_import m ON i.id=m.item_id
            WHERE i.id=:id
        """),
                {"id": material_id},
            )
        ).one()
        assert snapshot == (None, {}, None, None)
    events = (await client.get(f"{ADMIN}/materials/{material_id}/deletions")).json()
    assert [(e["action"], e["reason"]) for e in events] == [
        ("disable", "违规内容"),
        ("purge", "依法删除"),
    ]


async def test_the_real_app_guards_web_and_admin_routes():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=real_app), base_url="http://testserver"
    ) as http:
        assert (await http.get(f"{WEB}/materials")).status_code == 401
        assert (await http.get(f"{ADMIN}/usage")).status_code == 401
    paths = {getattr(r, "path", "") for r in real_app.routes}
    assert (
        f"{WEB}/uploads/{{batch}}/{{item}}/review" in paths
        and f"{ADMIN}/materials/{{material_id}}/purge" in paths
    )
    assert f"{INTERNAL}/service/market-offers/check" in paths
    assert f"{INTERNAL}/service/expert-bindings/check" in paths


async def test_knowlab_delivery_calls_as_knowlab_sends_them(api):
    """knowlab 交付那几条调用（请求体照 knowlab `knowbase_delivery.py` 发的）走真规则：
    推名录、预查冻结、冻结、带 basis_ref 核许可、只带冻结绑定的机器重跑授权、撤过程。"""
    client, state, services = api
    mine = (await _upload(client, "绑定.csv", license="via_expert", attest=True))[
        "material"
    ]["material_id"]
    state["service"] = "knowlab"
    pushed = await client.put(
        f"{INTERNAL}/experts/r-1",
        json={"owner": "alice", "name": "财务分析与预测", "latest_version": "1.1"},
    )
    assert pushed.status_code == 200, pushed.text
    bound = await client.post(
        f"{WEB}/materials/{mine}/uses", json={"use": "expert:r-1"}
    )
    assert bound.status_code == 201, bound.text
    preview = await client.post(
        f"{INTERNAL}/experts/r-1/versions/1/freeze",
        json={"author": "alice", "preview": True},
    )
    assert preview.status_code == 201, preview.text
    frozen = await client.post(
        f"{INTERNAL}/experts/r-1/versions/1/freeze", json={"author": "alice"}
    )
    [binding] = frozen.json()
    assert binding == {**preview.json()[0]}
    checked = await client.post(
        f"{INTERNAL}/service/expert-bindings/check",
        json={
            "items": [
                {
                    "owner": "alice",
                    "material_id": mine,
                    "version_no": binding["version_no"],
                    "basis_ref": binding["basis_ref"],
                }
            ]
        },
    )
    assert checked.json()["items"][0]["frozen_license"] == "via_expert"
    assert checked.json()["items"][0]["shareable"] is True
    # 作者交审时留的重跑同意（这一次没有要看的资料，记一条账号级的）
    await services.library.consent_platform("alice", "knowlab", "rerun", "d-1", [])
    grant = await client.post(
        f"{INTERNAL}/service/run-grants",
        json={
            "process": "platform",
            "beneficiary": "alice",
            "ref": "knowlab-test-x:c1",
            "items": [
                {
                    "material_id": mine,
                    "version_no": binding["version_no"],
                    "sha256": binding["sha256"],
                    "basis": "frozen_binding",
                    "basis_ref": binding["basis_ref"],
                }
            ],
            "reader_role": "machine",
            "ttl_seconds": 3600,
            "platform_use": "platform:knowlab:rerun:d-1",
        },
    )
    assert grant.status_code == 201, grant.text
    ended = await client.post(
        f"{INTERNAL}/service/platform-processes/rerun/d-1/end",
        json={"subject": "alice", "reason": "finished"},
    )
    assert ended.status_code == 204, ended.text


async def test_knowlab_reads_whether_the_review_consent_is_still_there(api):
    """作者在 knowbase 总栏撤了审核授权：knowlab 后台查得到（0 份），照作者撤回处理。"""
    client, state, services = api
    mine = (await _upload(client, "审核看的.csv"))["material"]["material_id"]
    await services.library.consent_platform(
        "alice", "knowlab", "review", "d-7", [(mine, None)]
    )
    state["service"] = "knowlab"
    url = f"{INTERNAL}/service/platform-processes/review/d-7"
    got = await client.get(url, params={"subject": "alice"})
    assert got.json() == {"kind": "review", "ref": "d-7", "live": 1}
    path = f"{WEB}/platform-consents/knowlab/review/d-7"
    preview = (await client.get(path + "/preview")).json()
    action = {
        "operation_id": str(uuid.uuid4()),
        "preview_id": preview["preview_id"],
        "revision": preview["revision"],
    }
    withdrawn = await client.post(path + "/withdraw", json=action)
    assert withdrawn.status_code == 200 and not withdrawn.json()["synced_at"]
    pending = f"{WEB}/platform-withdrawals"
    for _ in range(2):
        assert (await client.get(url, params={"subject": "alice"})).json()["live"] == 0
        assert (await client.get(pending)).json() == [withdrawn.json()]
    for _ in range(2):
        ack = await client.post(
            url + "/end", json={"subject": "alice", "reason": "cancelled"}
        )
        assert ack.status_code == 204
    assert (await client.get(pending)).json() == []
    recovered = (
        await client.get(pending, params={"operation_id": action["operation_id"]})
    ).json()[0]
    assert (
        recovered["synced_at"]
        and recovered["effective_at"] == withdrawn.json()["effective_at"]
    )
    assert (await client.post(path + "/withdraw", json=action)).json() == recovered
    state["service"] = "knowmart"
    denied = await client.get(url, params={"subject": "alice"})
    assert denied.status_code == 403


async def test_knowlab_voids_a_freeze_and_raises_a_frozen_license_over_http(api):
    """作废冻结、冻结许可往高改两条服务接口（请求体照 knowlab 发的）。"""
    client, state, services = api
    mine = (await _upload(client, "绑定.csv"))["material"]["material_id"]
    state["service"] = "knowlab"
    await client.put(
        f"{INTERNAL}/experts/r-2",
        json={"owner": "alice", "name": "财务分析与预测", "latest_version": "1.1"},
    )
    await client.post(f"{WEB}/materials/{mine}/uses", json={"use": "expert:r-2"})
    await client.post(
        f"{INTERNAL}/experts/r-2/versions/1/freeze", json={"author": "alice"}
    )
    await client.put(
        f"{WEB}/materials/{mine}/license",
        json={"license": "via_expert", "attest": True},
    )
    raised = await client.post(
        f"{INTERNAL}/experts/r-2/versions/1/frozen/{mine}/license",
        json={"author": "alice", "license": "via_expert", "attest": True},
    )
    assert raised.status_code == 200, raised.text
    assert raised.json()["license"] == "via_expert"
    assert len(raised.json()["sha256"]) == 64  # 钉住那一版的摘要由服务给出
    voided = await client.post(
        f"{INTERNAL}/experts/r-2/versions/1/freeze/void", json={"author": "alice"}
    )
    assert voided.json() == {"withdrawn": 1}


@pytest.mark.parametrize("append", [False, True])
async def test_processing_consent_and_content_roll_back_together(api, append):
    from sqlalchemy import event

    from app.infrastructure.models.user_data import UserDataUse

    client, _, services = api
    base = None
    if append:
        mid = (await _upload(client))["material"]["material_id"]
        base = {"material_id": mid, "version_no": 1}
    path = await stage(client, CSV + b"revision", "data.csv", base=base)
    choice: dict[str, str | bool | int] = dict(
        action="new", review=(await review(client, path))["review"], process=True
    )
    if base:
        choice.update(
            action="append", material_id=base["material_id"], expected_version=1
        )

    async def submit():
        return await client.post(path + "/save", json=choice)

    def fail_once(mapper, connection, target):
        if target.use.startswith("processing:"):
            raise RuntimeError("fixture consent write failed")

    event.listen(UserDataUse, "before_insert", fail_once)
    try:
        with pytest.raises(RuntimeError, match="consent write failed"):
            await submit()
    finally:
        event.remove(UserDataUse, "before_insert", fail_once)
    if base:
        versions = f"{WEB}/materials/{base['material_id']}/versions"
        assert len((await client.get(versions)).json()) == 1
    else:
        assert not await services.library.repo.shelf("alice")
    status = (await client.get(path.rsplit("/", 1)[0])).json()[0]
    assert status["state"] == "ready" and not status["receipt"]
    retried = await submit()
    assert retried.status_code == 200, retried.text
    if base:
        assert len((await client.get(versions)).json()) == 2
    assert len(await services.library.repo.shelf("alice")) == 1


async def test_audit_pages_bind_equal_times_to_item_and_viewer(api, db):
    from datetime import UTC, datetime
    from uuid import UUID

    from app.infrastructure.models.user_data import UserDataRead

    client, state, _ = api
    material = (await _upload(client))["material"]["material_id"]
    at = datetime(2026, 12, 15, 10, tzinfo=UTC)
    async with db() as session, session.begin():
        session.add_all(
            [
                UserDataRead(
                    id=UUID(int=i),
                    at=at,
                    item_id=UUID(material),
                    owner_subject="alice",
                    app="knowbench",
                    version_no=i % 2 + 1,
                    sha256="1" * 64,
                    reader="private-actor",
                    beneficiary="bob" if i % 2 else "carol",
                    operation="content",
                    reader_role="app",
                )
                for i in range(1, 508)
            ]
        )
    url = f"{WEB}/materials/{material}/reads"
    for path in (url, f"{WEB}/my-reads?material_id={material}"):
        sep = "&" if "?" in path else "?"
        for query in (
            "",
            "version_no=0",
            "version_no=1.0",
            "version=2",
            "version_no=1&version_no=all",
            "version_no=2&owner=bob",
        ):
            assert (await client.get(path + sep + query)).status_code == 422
    by_version = await client.get(url, params={"version_no": 1, "limit": 2})
    assert [r["version_no"] for r in by_version.json()["items"]] == [1, 1]
    bad = {"version_no": 2, "before": by_version.json()["next_before"]}
    assert (await client.get(url, params=bad)).status_code == 404
    receipts = []
    params = {"limit": 100, "version_no": "all"}
    while True:
        response = await client.get(url, params=params)
        assert response.status_code == 200, response.text[:120]
        page = response.json()
        assert "private-actor" not in response.text and "bob" not in response.text
        receipts.extend(r["receipt_id"] for r in page["items"])
        if page["next_before"] is None:
            break
        assert page["next_before"] == receipts[-1] and len(receipts) < 508
        params["before"] = page["next_before"]
    assert receipts == [str(UUID(int=i)) for i in range(507, 0, -1)]
    assert (await client.get(f"{WEB}/my-reads")).json()["items"] == []
    state["user"] = "bob"
    assert (await client.get(url, params={"version_no": 1})).status_code == 404
    mine = (
        await client.get(
            f"{WEB}/my-reads", params={"material_id": material, "version_no": 2}
        )
    ).json()
    assert len(mine["items"]) == 40 and all(
        item["mine"] and item["version_no"] == 2 for item in mine["items"]
    )
    assert (
        await client.get(f"{WEB}/my-reads", params={"before": receipts[1]})
    ).status_code == 404


async def test_display_decision_by_version_no_batch_shortcut(api):
    client, state, services = api
    mid = (await _upload(client))["material"]["material_id"]
    await place_file(
        services.db, services.library, "alice", None, CSV + b"1,3", base=(mid, 1)
    )
    web = WEB + "/display"
    targets = [{"material_id": mid, "version_no": n} for n in (1, 2)]
    request = {"app": "knowbench", "targets": targets, "visible": True}
    assert (await client.post(f"{WEB}/uses/bulk", json={})).status_code == 404
    assert (
        await client.post(f"{WEB}/materials/{mid}/uses", json={"use": "app:knowbench"})
    ).status_code == 422
    assert (
        await client.post(web + "/preview", json={**request, "app": "knowmart"})
    ).status_code == 422
    partial = (
        await client.post(
            web + "/preview",
            json={
                **request,
                "targets": targets + [{"material_id": mid, "version_no": 3}],
            },
        )
    ).json()
    assert partial["checks"][2] == {"state": "unavailable", "revision": None}
    assert (
        await client.post(
            web + "/preview",
            json={**request, "targets": [{"material_id": mid, "version_no": 3}]},
        )
    ).status_code == 404
    preview = (await client.post(web + "/preview", json=request)).json()
    assert [c["state"] for c in preview["checks"]] == ["change", "change"]
    assert (await client.get(f"{WEB}/materials/{mid}/uses")).json() == []
    payload = {
        "request": request,
        "operation_id": str(uuid.uuid4()),
        "preview_id": preview["preview_id"],
        "checks": preview["checks"],
    }
    forged = {**payload, "request": {**request, "app": "knowlab"}}
    assert (await client.post(web + "/decisions", json=forged)).status_code == 409
    result = await client.post(web + "/decisions", json=payload)
    assert result.status_code == 200 and result.json()["outcomes"] == [
        "changed",
        "changed",
    ]
    assert (await client.post(web + "/decisions", json=payload)).json() == result.json()
    lookup = web + "/decisions/" + payload["operation_id"]
    assert (await client.get(lookup)).json() == result.json()
    assert sorted(
        e.version.version_no
        for e in await services.library.column("alice", "knowbench")
    ) == [1, 2]
    state["user"] = "bob"
    assert (await client.get(lookup)).status_code == 404
    assert (await client.post(web + "/decisions", json=payload)).status_code == 404


async def test_open_same_material_by_version_checks_holding_without_reading(db, api):
    client, state, services = api
    lib = services.library
    material, _ = await place_file(
        db, lib, "alice", "report.csv", CSV, license_="sale", attest=True
    )
    await lib.purchase("alice", material.id, "bob", "tx-1")
    await place_file(db, lib, "alice", None, CSV + b"2024,11\n", base=(material.id, 1))
    path = f"{WEB}/materials/{material.id}"
    async with client:
        assert (await client.get(path)).json()["version"]["version_no"] == 2
        original = await client.get(path + "?version_no=1")
        assert original.json()["version"]["version_no"] == 1
        assert (await client.get(path + "?version_no=3")).status_code == 404
        for query in ("0", "1&version_no=2", "", "-1", "1.0", "2147483648"):
            assert (await client.get(path + "?version_no=" + query)).status_code == 422
        state["user"] = "bob"
        assert (await client.get(path + "?version_no=1")).status_code == 200
        assert (await client.get(path + "?version_no=2")).status_code == 404
        state["user"] = "other"
        assert (await client.get(path + "?version_no=1")).status_code == 404
        state["user"] = "alice"
        assert (await client.get(path + "/reads?version_no=1")).json()["items"] == []


async def test_trade_link_cannot_borrow_equal_version_from_another_purchase(db, api):
    client, state, services = api
    lib = services.library
    item, _ = await place_file(
        db, lib, "alice", "same.csv", CSV, license_="sale", attest=True
    )
    old = await lib.purchase("alice", item.id, "bob", "tx-a")
    live = await lib.purchase("alice", item.id, "bob", "tx-b")
    path = f"{WEB}/materials/{item.id}?version_no=1&holding_id="
    async with client:
        assert (await client.get(path + old.id)).status_code == 404
        state["user"] = "bob"
        assert (await client.get(path + old.id)).status_code == 200
        await lib.revoke_purchase("alice", item.id, "bob", "tx-a")
        assert (await client.get(path + old.id)).status_code == 404
        assert (await client.get(path + live.id)).status_code == 200
        assert (
            await client.get(path + old.id + "&holding_id=" + live.id)
        ).status_code == 422
        assert (
            await client.get(path.replace("version_no=1&", "") + live.id)
        ).status_code == 422


async def test_buyer_counts_visible_versions_not_holds_or_seller_editions(db, api):
    client, state, services = api
    lib = services.library
    m, _ = await place_file(
        db, lib, "alice", "regions.csv", CSV, license_="sale", attest=True
    )
    path = f"{WEB}/materials/{m.id}"
    await place_file(db, lib, "alice", None, CSV + b"2024,11\n", base=(m.id, 1))
    for tx in ("two-a", "two-b"):
        await lib.purchase("alice", m.id, "bob", tx)
    await place_file(db, lib, "alice", None, CSV + b"2024,12\n", base=(m.id, 2))
    async with client:
        state["user"] = "bob"
        detail = (await client.get(path + "?version_no=2")).json()
        assert detail["material"]["current_version"] == 2
        assert detail["material"]["license"] == detail["holding"]["license"] == "self"
        assert detail["material"]["provenance"] is None
        assert detail["visible_version_count"] == 1
        visible = (await client.get(f"{WEB}/materials")).json()["items"]
        assert visible and all(
            row["material"]["current_version"] == 2
            and row["visible_version_count"] == 1
            and row["material"]["license"] == "self"
            for row in visible
        )
        assert (await client.get(path + "?version_no=3")).status_code == 404
        assert (await client.get(path + "?version_no=1")).status_code == 404
        await lib.purchase("alice", m.id, "bob", "three")
        assert (await client.get(path + "?version_no=2")).json()[
            "visible_version_count"
        ] == 2
        await lib.revoke_purchase("alice", m.id, "bob", "three")
        assert (await client.get(path)).json()["visible_version_count"] == 1
        state["user"] = "alice"
        original = (await client.get(path + "?version_no=1")).json()
        assert original["material"]["current_version"] == 3
        assert original["visible_version_count"] == 3


async def test_web_shelf_pages_distinct_assets_and_invalidates_changed_access(db, api):
    client, state, services = api
    lib = services.library
    url = f"{WEB}/materials"
    for name, claims in [("A_%.csv", ["p1", "p2"]), ("BB.csv", ["p3"])]:
        m, _ = await place_file(
            db, lib, "alice", name, CSV, license_="sale", attest=True
        )
        for claim in claims:
            await lib.purchase("alice", m.id, "bob", claim)
        if len(claims) > 1:
            first_id = m.id
    await place_file(db, lib, "alice", "private.csv", CSV)
    state["user"] = "bob"
    async with client:
        params = {"limit": 1, "order": "name", "category": "purchased"}
        page = (await client.get(url, params=params)).json()
        assert isinstance(page, dict), [r["material"]["name"] for r in page]
        assert page["overall"] == page["total"] == page["basis_counts"]["purchase"] == 2
        assert [r["material"]["name"] for r in page["items"]] == ["A_%.csv"]
        assert page["next_cursor"]
        after = {**params, "cursor": page["next_cursor"]}
        end = (await client.get(url, params=after)).json()
        assert end["next_cursor"] is None
        assert [r["material"]["name"] for r in end["items"]] == ["BB.csv"]
        assert (await client.get(url, params={"q": "_%"})).json()["total"] == 1
        assert (await client.get(url, params={**after, "q": "csv"})).status_code == 409
        state["user"] = "alice"
        assert (await client.get(url, params=after)).status_code == 409
        state["user"] = "bob"
        await lib.revoke_purchase("alice", first_id, "bob", "p1")
        assert (await client.get(url, params=after)).status_code == 409
        assert (await client.get(url)).json()["total"] == 2


async def test_web_shelf_search_beyond_page_and_filter_together(api):
    client, _, _ = api
    url = f"{WEB}/materials"
    async with client:
        await _upload(client, "a.csv")
        await _upload(
            client,
            "z.csv",
            subject="300750.SZ",
            doc_type="annual_report",
            period_start="2024-01-01",
            period_end="2024-12-31",
            disclosed_on="2025-03-10",
        )
        page = (await client.get(url, params={"order": "name", "limit": 1})).json()
        assert isinstance(page, dict), [r["material"]["name"] for r in page]
        assert page["years"] == [2024]
        assert page["items"][0]["material"]["name"] == "a.csv"
        assert page["unconfirmed"] == 2
        assert (await client.get(url, params={"same_name": "z.csv"})).status_code == 422
        filters = {
            "subject": "750.sz",
            "doc_class": "disclosure",
            "doc_type": "annual_report",
            "year": 2024,
            "unconfirmed": True,
            "shown_to": "none",
            "q": "年报",
        }
        found = (await client.get(url, params=filters)).json()
        assert found["total"] == 1
        assert found["items"][0]["material"]["name"] == "z.csv"
        for changed in (
            {"year": 2025},
            {"shown_to": "market"},
        ):
            assert (await client.get(url, params={**filters, **changed})).json()[
                "total"
            ] == 0
        for order in ["period", "disclosed"]:
            result = (await client.get(url, params={"order": order})).json()
            assert result["items"][0]["material"]["name"] == "z.csv"
        for invalid in (
            {"limit": 0},
            {"limit": 51},
            {"category": "mine"},
            {"owner": "bob"},
            {"doc_type": "annual_report", "doc_class": "research"},
            {"doc_class": "disclosure", "analyst": "林冬"},
            {"doc_type": "annual_report", "rating": "保留"},
            {"doc_type": "unknown"},
            {"doc_class": "unknown"},
            {"industry": "unknown"},
        ):
            assert (await client.get(url, params=invalid)).status_code == 422


@pytest.mark.parametrize("preview", [False, True])
async def test_revoke_between_blob_fetch_and_delivery(api, monkeypatch, preview):
    client, _, services = api
    entry = await _upload(client)
    key = entry["material"]["material_id"]
    path = f"{WEB}/materials/{key}/versions/1"
    get = services.library.objects.get

    async def read_then_remove(name):
        blob = await get(name)
        await services.library.remove("alice", key)
        return blob

    monkeypatch.setattr(services.library.objects, "get", read_then_remove)
    res = (
        await client.post(path + "/reader", json={"sha256": entry["version"]["sha256"]})
        if preview
        else await client.get(path + "/content")
    )
    assert res.status_code == 404
    assert b"revenue" not in res.content
    assert (await client.get(f"{WEB}/my-reads")).json()["items"] == []


async def test_read_exact_original_search_and_stable_order(api):
    client, state, _ = api
    entry = await _upload(client)
    base = f"{WEB}/materials/{entry['material']['material_id']}/versions"
    await append_entry(
        client,
        entry["material"]["material_id"],
        CSV + b"2024,2\n2024,\n2020,10\n2000,0\n",
    )
    sha = next(
        v["sha256"] for v in (await client.get(base)).json() if v["version_no"] == 2
    )

    async def read(**opts):
        return await client.post(base + "/2/reader", json={"sha256": sha, **opts})

    res = await read(sort=1, limit=2)
    assert res.status_code == 200
    assert res.headers["cache-control"] == "private, no-store"
    view = res.json()
    assert view["version_no"] == 2 and view["sha256"] == sha
    assert view["columns"] == ["year", "revenue"]
    assert view["total"] == 5 and view["scanned"] == 5
    assert [r["number"] for r in view["rows"]] == [6, 3]
    rest = (await read(sort=1, offset=2)).json()
    assert [r["number"] for r in rest["rows"]] == [2, 5, 4]
    assert rest["rows"][-1]["values"] == ["2024", ""]
    assert [r["number"] for r in (await read(term="2024", field=0)).json()["rows"]] == [
        3,
        4,
    ]
    assert (await read(term="2024", field=1)).json()["total"] == 0
    assert (await read(sort=2)).status_code == 422
    assert (
        await client.post(base + "/1/reader", json={"sha256": sha})
    ).status_code == 409
    v1 = await client.post(
        base + "/1/reader", json={"sha256": entry["version"]["sha256"]}
    )
    assert v1.json()["total"] == 1
    events = (await client.get(f"{WEB}/my-reads?version_no=2")).json()["items"]
    assert len(events) == 4
    assert sorted(e["reading"]["returned"] for e in events) == [
        [],
        [2, 5, 4],
        [3, 4],
        [6, 3],
    ]
    assert all("term" not in e["reading"] for e in events)
    state["user"] = "bob"
    assert (await read(offset=2)).status_code == 404


async def test_reader_rechecks_trade_and_redacts_positions_from_seller(
    db, api, monkeypatch
):
    client, state, services = api
    lib = services.library
    item, ver = await place_file(
        db, lib, "alice", "prices.csv", CSV, license_="sale", attest=True
    )
    old = await lib.purchase("alice", item.id, "bob", "sales-a")
    live = await lib.purchase("alice", item.id, "bob", "sales-b")
    path = f"{WEB}/materials/{item.id}/versions/1"
    state["user"] = "bob"
    get = lib.objects.get

    async def withdrawn(name):
        data = await get(name)
        await lib.revoke_purchase("alice", item.id, "bob", "sales-a")
        return data

    async def view(h):
        return await client.post(
            path + "/reader", params={"holding_id": h.id}, json={"sha256": ver.sha256}
        )

    with monkeypatch.context() as ctx:
        ctx.setattr(lib.objects, "get", withdrawn)
        assert (await view(old)).status_code == 404
    assert (await client.get(path + "/content?holding_id=" + old.id)).status_code == 404
    assert (
        await client.get(
            path + "/content?holding_id=" + old.id + "&holding_id=" + live.id
        )
    ).status_code == 422
    assert (
        await client.get(path + "/renditions?holding_id=" + old.id)
    ).status_code == 404
    assert (
        await client.get(path + "/renditions?holding_id=" + live.id)
    ).status_code == 200
    assert (await view(live)).status_code == 200
    assert (await client.get(f"{WEB}/my-reads")).json()["items"][0]["reading"][
        "returned"
    ] == [2]
    state["user"] = "alice"
    assert (await client.get(f"{WEB}/materials/{item.id}/reads?version_no=1")).json()[
        "items"
    ][0]["reading"] is None


async def test_reader_text_is_inert_and_sheet_values_keep_source_positions(api):
    from test_table_format import workbook

    client, _, services = api

    async def view(name, content, **q):
        item, version = await place_file(
            services.db, services.library, "alice", name, content
        )
        return await client.post(
            f"{WEB}/materials/{item.id}/versions/1/reader",
            json={"sha256": version.sha256, **q},
        )

    text = await view("text.html", b"first\n\n<script>danger()</script>\n")
    assert text.json()["rows"][2:] == [
        {"number": 3, "values": ["<script>danger()</script>"]}
    ]
    sheet = await view("test.xlsx", workbook())
    assert sheet.json()["sheets"] == ["A & B"]
    assert sheet.json()["rows"][0]["values"] == ["收入", "", "987654321"]
    assert sheet.json()["rows"][1]["values"][0] is None
    assert "SECRET" not in sheet.text


async def test_reader_uses_selected_rendition_with_sparse_page_numbers(api, db):
    client, state, services = api
    material, version = await place_file(
        db, services.library, "alice", "notes.pdf", b"%PDF-1.4\n%fixture", process=True
    )
    path = f"{WEB}/materials/{material.id}/versions/1/reader"
    runs = services.runs

    async def write(kind, data):
        proc = await claim_reading(runs, material.id, kind)
        rule = "pdf-text-1" if kind == "text" else "pages-pdfplumber-1"
        item = await runs.write_rendition("knowfeed", proc.id, kind, rule, data)
        return {"kind": kind, "rendition_no": item.rendition_no, "sha256": item.sha256}

    async def read(pin, **options):
        return await client.post(
            path, json={"sha256": version.sha256, "rendition": pin, **options}
        )

    original = await write("text", b"first\n\nfood price")
    other = await historical_revision(db, version, "text", "new contents")
    pages = await write(
        "pages",
        b'[{"page":2,"text":""},{"page":6,"text":"price per box"},'
        b'{"page":8,"text":"price per kg"}]',
    )
    listed = (await client.get(f"{WEB}/materials")).json()["items"]
    assert [e["ready_readings"] for e in listed] == [["text", "pages"]]
    view = await read(original, seek=3, limit=1)
    assert view.status_code == 200
    assert view.json()["rows"] == [{"number": 3, "values": ["food price"]}]
    assert view.json()["rendition"] == original
    assert (await read({**original, "sha256": other.sha256})).status_code == 409
    assert (await read({**pages, "rendition_no": 4})).status_code == 404
    subset = (await read(pages, limit=1, offset=2)).json()
    assert subset["scanned"] == 3 and subset["total"] == 3 and subset["kind"] == "pages"
    assert subset["rows"] == [{"number": 8, "values": ["price per kg"]}]
    assert (await read(pages, sheet=1)).status_code == 422
    events = (await client.get(f"{WEB}/my-reads")).json()["items"]
    visible = [e for e in events if e["operation"] == "rendition"]
    assert len(visible) == 2
    assert {e["reading"]["rendition"]["sha256"] for e in visible} == {
        original["sha256"],
        pages["sha256"],
    }
    await place_file(
        db,
        services.library,
        "alice",
        None,
        b"%PDF-1.4\n%new version",
        base=(material.id, 1),
    )
    current = (await client.get(f"{WEB}/materials")).json()["items"][0]
    assert current["version"]["version_no"] == 2 and current["ready_readings"] == []
    first = await client.get(f"{WEB}/materials/{material.id}?version_no=1")
    assert first.json()["ready_readings"] == ["text", "pages"]
    state["user"] = "bob"
    assert (await read(pages)).status_code == 404


async def test_material_reclassification_keeps_original_on_rejection(api):
    client, _, _ = api
    url = f"{WEB}/materials"
    attrs = {"analysts": ["林冬"], "rating": "稳健"}
    source = {
        "doc_type": "research_company",
        "classification_revision": 1,
        "industry": "ind_0021",
        "attributes": attrs,
    }
    entry = await _create(client, "证据.txt", b"example", **source)
    assert entry.status_code == 200, entry.text
    resource = url + "/" + entry.json()["material_id"]
    previous = (await client.get(resource + "/history")).json()
    for patch in (
        {"doc_type": "annual_report"},
        {"attributes": {"analysts": [str(i) for i in range(21)]}},
    ):
        rejected = await edit_description(
            client, resource, json={**source, **patch, "confirm": True}
        )
        assert rejected.status_code == 422
    assert (await client.get(resource + "/history")).json() == previous
    result = await edit_description(
        client,
        resource,
        json={**source, "doc_type": "annual_report", "attributes": {}, "confirm": True},
    )
    assert result.status_code == 200, result.text
    material = result.json()["material"]
    assert material["description"]["industry"] == "ind_0021"
    assert material["description"]["attributes"] == {}
    assert material["current_version"] == 1
    history = (await client.get(resource + "/history")).json()
    changes = [row for row in history if row["what"] == "description"]
    assert len(changes) == 1 and changes[0]["before"]["attributes"] == attrs


async def test_shelf_cross_year_and_research_sources(api):
    c, state, _ = api
    url = WEB + "/materials"
    async with c:
        await _upload(
            c,
            "报告期.csv",
            doc_type="annual_report",
            period_start="2024-01-01",
            period_end="2024-12-31",
            disclosed_on="2025-03-10",
        )
        await _upload(
            c,
            "研究.csv",
            doc_type="research_company",
            topics=["results"],
            classification_revision=1,
            industry="ind_0021",
            period_start="2024-01-01",
            period_end="2024-12-31",
            disclosed_on="2025-03-10",
            attributes={
                "institution": "乙_所",
                "analysts": ["林冬", "张华"],
                "rating": "谨慎增持",
            },
        )

        async def listing(**params):
            values = {
                k: params.pop(k)
                for k in ("analysts", "institution", "rating")
                if k in params
            }
            if values:
                params["attributes"] = json.dumps(dict(revision=1, values=values))
            result = await c.get(url, params=params)
            assert result.status_code == 200
            return result.json()

        annual = await listing(year=2024)
        assert [e["material"]["name"] for e in annual["items"]] == ["报告期.csv"]
        filters = dict(
            year=2025,
            doc_class="research",
            basis="upload",
            institution="_所",
            topic="results",
            classification=json.dumps(
                {"revision": 1, "choices": [{"industry": "ind_0021"}]}
            ),
            data_format="csv",
            analysts="林冬",
            rating="谨慎增持",
        )
        page = await listing(**filters)
        assert page["years"] == [2025, 2024]
        assert page["basis_counts"]["upload"] == 2
        assert page["total"] == 1
        item = page["items"][0]
        assert item["material"]["name"] == "研究.csv"
        assert uuid.UUID(item["holding_id"])
        for change in [
            dict(basis="convert"),
            dict(topic="ipo"),
            dict(
                classification=json.dumps(
                    {"revision": 1, "choices": [{"industry": "ind_0022"}]}
                )
            ),
            dict(data_format="pdf"),
            dict(analysts="林"),
            dict(institution="%所"),
            dict(rating="增持"),
        ]:
            assert (await listing(**(filters | change)))["total"] == 0
        state["user"] = "bob"
        other = await listing(**filters)
        assert (
            other["total"] == 0
            and not other["years"]
            and not any(other["basis_counts"].values())
        )


async def test_published_codes_reject_unversioned_or_outdated_edits(api):
    client, _, services = api
    url = f"{WEB}/materials"
    objects = services.library.objects.data
    for fields, status in [
        ({"industry": "银行"}, 422),
        ({"industry": "ind_0021"}, 422),
        ({"classification_revision": 1, "industry": "ind_7777"}, 422),
        ({"classification_revision": 1, "specialties": ["spc_0012"]}, 422),
        ({"classification_revision": 5, "industry": "ind_0021"}, 409),
    ]:
        res = await _create(client, "report.txt", b"bad", **fields)
        assert res.status_code == status, res.text
        assert all("/parts/" in k for k in objects)
        assert (await client.get(url)).json()["total"] == 0
    vocabulary = (await client.get(f"{WEB}/vocabulary")).json()
    assert vocabulary["classification_revision"] == 1
    assert vocabulary["industries"][20] == {
        "code": "ind_0021",
        "label": "银行",
        "parent": None,
        "active": True,
    }
    fields = dict(
        industry="ind_0019",
        classification_revision=1,
        service_industries=["ind_0022", "ind_0021"],
    )
    added = await _create(client, "report.txt", b"original", description=fields)
    assert added.status_code == 200, added.text
    resource = f"{url}/{added.json()['material_id']}"
    before = (await client.get(resource)).json()["material"]["description"]
    assert before["industry"] == "ind_0019"
    assert before["classification_revision"] == 1
    assert sorted(before["service_industries"]) == ["ind_0021", "ind_0022"]
    assert before["specialties"] == []
    for extra, status in [
        ({"classification_revision": 2}, 409),
        ({"industry": "银行"}, 422),
        ({"industry": "ind_8888"}, 422),
        ({"specialties": ["spc_0012"]}, 422),
    ]:
        changed = await edit_description(client, resource, json={**fields, **extra})
        assert changed.status_code == status, changed.text
    assert (await client.get(resource)).json()["material"]["description"] == before
    assert [b for k, b in objects.items() if "/parts/" not in k] == [b"original"]


async def test_cross_industry_filters_use_one_assignment_before_pagination(api, db):
    from uuid import uuid4

    from test_classification import BANK, CREDIT, FIN, FOOD, LOAN, STUDY, sample

    from app.domain.semantic_catalog import fingerprint
    from app.infrastructure.models.classification import ClassificationRelease

    async with db() as s, s.begin():
        current = await s.get(ClassificationRelease, 1)
        assert current
        definition = sample().model_dump(mode="json")
        definition["term"] = current.definition["term"]
        s.add(
            ClassificationRelease(
                revision=2,
                operation_id=uuid4(),
                actor="ops",
                definition=definition,
                digest=fingerprint(definition),
            )
        )
    client, state, _ = api
    async with client:
        url = WEB + "/materials"
        await _upload(
            client,
            "a.csv",
            classification_revision=2,
            industry=FOOD,
            service_industries=[BANK, FIN],
            specialties=[CREDIT, STUDY],
        )
        await _upload(
            client,
            "b.csv",
            classification_revision=2,
            industry=BANK,
            service_industries=[BANK],
            specialties=[LOAN],
        )
        await _upload(client, "c.csv", classification_revision=2)

        async def search(*clauses, status=200, revision=2, **paging):
            criteria = json.dumps({"revision": revision, "choices": clauses})
            page = await client.get(
                url, params={"classification": criteria, "limit": 1, **paging}
            )
            assert page.status_code == status, page.text
            return page.json()

        bank = dict(services=[BANK], specialties=[LOAN], descendants=True)
        study = dict(services=[FIN], specialties=[STUDY])
        result = await search(bank, study)
        assert result["total"] == 2
        cursor = result["next_cursor"]
        assert cursor
        page = await search(bank, study, cursor=cursor)
        assert page["next_cursor"] is None
        assert {r["items"][0]["material"]["name"] for r in (page, result)} == {
            "a.csv",
            "b.csv",
        }
        assert (await search(dict(services=[BANK], specialties=[STUDY])))["total"] == 0
        assert (await search(dict(bank, descendants=False)))["total"] == 1
        assert (await search(dict(bank, industry=FOOD)))["total"] == 1
        assert (await search(dict(unclassified=True)))["items"][0]["material"][
            "name"
        ] == "c.csv"
        await search(bank, revision=1, status=409)
        await search(bank, dict(industry="ind_8888"), status=422)
        await search(bank, {}, status=422)
        await search(dict(bank, unclassified=True), status=422)
        await search(dict(bank, unknown=True), status=422)
        state["user"] = "bob"
        assert (await search(bank))["total"] == 0


async def test_assignment_evidence_keeps_unreviewed_materials_out_of_known_totals(
    api, db
):
    from sqlalchemy import select

    from app.infrastructure.models.classification import IndustryImport
    from app.infrastructure.models.user_data import UserDataItem

    client, state, _ = api
    async with client:
        await _upload(client, "unknown.csv")
        await _upload(client, "empty.csv", classification_revision=1)
        old = await _upload(
            client, "legacy.csv", classification_revision=1, industry="ind_0021"
        )
        async with db() as session, session.begin():
            item = await session.scalar(
                select(UserDataItem).where(UserDataItem.name == "legacy.csv")
            )
            assert item
            session.add(
                IndustryImport(
                    item_id=item.id,
                    original_name="银行",
                    vocab_version=2,
                    resolved_code="ind_0021",
                )
            )

        async def result(*choices, **params):
            conditions = json.dumps(dict(revision=1, choices=choices))
            r = await client.get(
                f"{WEB}/materials", params={"classification": conditions, **params}
            )
            assert r.status_code == 200, r.text
            return r.json()

        empty = dict(unclassified=True)
        bank = dict(industry="ind_0021")
        first = await result(empty)
        assert first["total"] == 1
        assert first["classification_pending"] == 2
        assert first["items"][0]["material"]["name"] == "empty.csv"
        either = await result(empty, bank)
        assert (either["total"], either["classification_pending"]) == (2, 1)
        selected = await result(empty, q="legacy")
        assert (selected["total"], selected["classification_pending"]) == (0, 1)
        # A false requirement determines the outcome even if another is unknown.
        wrong = await result(dict(empty, industry="ind_0001"), q="legacy")
        assert (wrong["total"], wrong["classification_pending"]) == (0, 0)
        saved = await edit_description(
            client,
            f"{WEB}/materials/{old['material']['material_id']}",
            json={
                "classification_revision": 1,
                "industry": "ind_0021",
                "confirm": False,
            },
        )
        assert saved.status_code == 200, saved.text
        revised = await result(empty)
        assert (revised["total"], revised["classification_pending"]) == (2, 1)
        unchanged = await result(empty, q="unknown")
        assert (unchanged["total"], unchanged["classification_pending"]) == (0, 1)
        state["user"] = "bob"
        mine = await result(empty)
        assert (mine["total"], mine["classification_pending"]) == (0, 0)


async def test_shelf_filters_closed_and_open_attributes_on_the_same_release(api):
    client, state, _ = api
    async with client:
        url = WEB + "/materials"
        attrs = {
            "forecast": ["initiation", "rating_change"],
            "market": "cn",
            "analysts": ["张华", "林冬"],
            "rating": "增持",
            "institution": "A_%所",
        }
        await _upload(
            client,
            "research.csv",
            doc_type="research_company",
            classification_revision=1,
            attributes=attrs,
        )

        async def select(values, *, cls="research", revision=1, status=200):
            r = await client.get(
                url,
                params={
                    "doc_class": cls,
                    "attributes": json.dumps({"revision": revision, "values": values}),
                },
            )
            assert r.status_code == status, r.text
            if status == 200:
                return r.json()["total"]

        filters = dict(
            forecast="rating_change",
            market="cn",
            analysts="林冬",
            rating="增持",
            institution="_%",
        )
        assert await select(filters) == 1
        for key, value in (
            ("forecast", "estimate_change"),
            ("market", "hk"),
            ("analysts", "林"),
            ("rating", "增"),
            ("institution", "%%"),
        ):
            assert await select({**filters, key: value}) == 0
        await select(filters, cls="disclosure", status=422)
        await select(filters, revision=9, status=409)
        for values in (
            {},
            {"extra": "cn"},
            {"market": "unknown"},
            {"forecast": ["initiation"]},
            {"rating": "   "},
        ):
            await select(values, status=422)
        assert (
            await client.get(url, params={"doc_class": "research", "analyst": "张华"})
        ).status_code == 422
        state["user"] = "bob"
        assert await select(filters) == 0


async def test_release_controls_new_descriptions_and_filters_without_restarting(
    api, db
):
    from uuid import uuid4

    from test_classification_admin import BASE, add, grant

    from app.domain.user_library import Description, DescriptionFilter

    c, state, services = api
    await grant(db, state["admin"])
    services.api.dependency_overrides[user_data_admin_routes.require_knowbase_admin] = (
        lambda: SimpleNamespace(subject=state["admin"], roles=("knowbase.knowledge",))
    )

    async def rule(code, expected=200, **patch):
        catalog = (await c.get(BASE)).json()
        field = next(r for r in catalog["dimensions"] if r["code"] == code)
        node = {
            k: field[k]
            for k in ("code", "active", "required", "when", "disabled", "choices")
        }
        saved = await c.post(
            BASE + "/draft",
            json={
                **add(),
                "base": catalog["revision"],
                "node": {**node, "kind": "dimension", **patch},
            },
        )
        assert saved.status_code == expected, saved.text
        if expected == 200:
            operation = saved.json()["operation"]
            preview = (await c.get(BASE + "/preview/" + operation)).json()
            result = await c.post(
                BASE + "/publish",
                json=dict(
                    change=operation, operation=str(uuid4()), preview=preview["digest"]
                ),
            )
            assert result.status_code == 200, result.text

    async def upload(rev, status=200, **attrs):
        r = await _create(
            c,
            "新增维度.csv",
            doc_type="research_company",
            classification_revision=rev,
            attributes=attrs,
            confirm=True,
        )
        assert r.status_code == status, r.text

    async with c:
        v = (await c.get(f"{WEB}/vocabulary")).json()
        existing = next(f for f in v["attributes"] if f["code"] == "market")
        await rule(
            "market",
            choices=[*existing["choices"], dict(code="local", label="新增市场")],
        )
        await rule("depth", when=dict(field="market", value="local"), required=True)
        await rule("market", expected=422, when=dict(field="depth", value="deep"))
        await rule("market", expected=422, disabled=["local"])
        await upload(1, 409, market="local")
        await upload(3, 422, market="local")
        await upload(3, 422, market="cn", depth="deep")
        await upload(3, market="cn")
        selected = {"market": "local", "depth": "deep"}
        await upload(3, market="local", depth="deep")
        for values, expected in (({"depth": "deep"}, 422), (selected, 200)):
            r = await c.get(
                f"{WEB}/materials",
                params=dict(
                    doc_class="research",
                    attributes=json.dumps(dict(revision=3, values=values)),
                ),
            )
            assert r.status_code == expected, r.text
            if expected == 200:
                assert r.json()["total"] == 1
        current = await services.library.repo.classification()
        q = DescriptionFilter(
            doc_type="research", classification_revision=3, attributes=selected
        )
        assert q.matches(
            Description(doc_type="research_company", attributes=dict(selected)), current
        )
        await rule("depth", required=False, when=None)
        await rule("market", disabled=["local"])
        await upload(5, 422, market="local")
        data = (await c.get(f"{WEB}/vocabulary")).json()
        m = next(f for f in data["attributes"] if f["code"] == "market")
        assert m["choices"] == existing["choices"]


async def test_append_checks_the_version_the_person_reviewed(api):
    client, _, _ = api
    async with client:
        first = await _upload(client)
        url = f"{WEB}/materials/{first['material']['material_id']}/versions"
        key = first["material"]["material_id"]
        source = dict(material_id=key, version_no=1)
        pending = await stage(client, CSV + b"2026,15\n", "revision.csv", base=source)
        prior = await review(client, pending)
        assert [
            (c["material_id"], c["version_no"], c["same_name"], c["append"])
            for c in prior["candidates"]
        ] == [(key, 1, False, True)]
        second = await append_entry(client, key, CSV + b"2025,12\n")
        assert second["version_no"] == 2
        request = dict(action="append", material_id=key, review=prior["review"])
        stale = await client.post(
            pending + "/save", json={**request, "expected_version": 1}
        )
        assert (
            stale.status_code == 409 and stale.json()["code"] == "upload_review_changed"
        )
        assert (await client.post(pending + "/save", json=request)).status_code == 422
        assert len((await client.get(url)).json()) == 2
        batch = pending.rsplit("/", 1)[0]
        [original] = (await client.get(batch)).json()
        assert original["state"] == "ready" and original["base"] == source
        updated = await review(client, pending)
        assert updated["candidates"][0]["version_no"] == 2
        third = await client.post(
            pending + "/save",
            json={**request, "expected_version": 2, "review": updated["review"]},
        )
        assert third.status_code == 200 and third.json()["version_no"] == 3
        assert (await client.get(batch)).json()[0]["receipt"] == third.json()
        assert (await client.get(url + "/1/content")).content == CSV
        assert (await client.get(url + "/3/content")).content == CSV + b"2026,15\n"


async def test_damaged_publication_rules_stop_the_desk_and_delivery(api, db):
    from original_sample import header, report_origin
    from test_durable_delivery_db import sql

    client, state, _ = api
    state["service"] = "knowfeed"
    for table in ("semantic_label", "semantic_concept"):
        await sql(
            db,
            f"""delete from {table} where source='knowbase.publication'
        and revision='2' and code='observation'""",
        )
    listing = await client.get(f"{ADMIN}/vocabulary")
    delivery = await client.post(
        f"{INTERNAL}/service/public-originals",
        params={
            "channel": "reports",
            "channel_doc_id": "receipt-42",
            "name": "file.csv",
            "subject": "600519.SH",
            "doc_type": "annual_report",
            "period_start": "2025-01-01",
            "period_end": "2025-12-31",
            "disclosed_on": "2026-03-28",
        },
        content=CSV,
        headers=header(report_origin()),
    )
    for response in (listing, delivery):
        assert (
            response.status_code == 503
            and response.json()["code"] == "identity_policy_unavailable"
        )
    for table in (
        "user_data_item",
        "knowledge_arrival",
        "reading_attempt",
        "user_data_read",
    ):
        assert await sql(db, f"select count(*) from {table}") == 0
