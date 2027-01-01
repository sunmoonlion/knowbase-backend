"""New classifications, reviewed changes and publication receipts across sessions."""

from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql

from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints import user_data_admin_routes
from app.interfaces.errors.exception_handlers import register_exception_handlers

BASE = "/api/admin/v1/user-data/classification"


@pytest.fixture
async def editor(db):
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(user_data_admin_routes.router, prefix="/api")
    identity = SimpleNamespace(subject="editor", roles=("knowbase.knowledge",))

    async def session():
        async with db() as s:
            yield s

    app.dependency_overrides[get_db_session] = session
    app.dependency_overrides[user_data_admin_routes.require_knowbase_admin] = lambda: (
        identity
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://knowbase"
    ) as c:
        yield c, identity


async def grant(db, actor, *, industry="*", edit=True, publish=True):
    async with db() as s, s.begin():
        await s.execute(
            text("""
        INSERT INTO classification_grant(subject,industry,can_edit,can_publish)
        VALUES(:subject,:industry,:edit,:publish)
        """),
            dict(subject=actor, industry=industry, edit=edit, publish=publish),
        )


def add(**fields) -> dict:
    return dict(
        operation=str(uuid4()),
        base=1,
        version=0,
        node=dict(
            kind="industry",
            label="设施运维",
            meaning="提供设施的持续运行和维护服务",
            boundary="不含设备生产",
            **fields,
        ),
    )


async def test_only_publication_changes_the_catalog(editor, db):
    c, user = editor
    new = add()
    assert (await c.post(BASE + "/draft", json=new)).status_code == 403
    await grant(db, user.subject)
    response = await c.post(BASE + "/draft", json=new)
    assert response.status_code == 200, response.text
    draft = response.json()
    assert draft["version"] == 1 and draft["draft"] == new["operation"]
    assert draft["node"]["code"].startswith("ind_")
    assert draft["node"]["mappings"] == []
    assert (await c.get(BASE)).json()["revision"] == 1
    assert (await c.get(BASE + "/receipts/" + new["operation"])).json() == draft
    assert (await c.post(BASE + "/draft", json=new)).json() == draft
    assert (await c.post(BASE + "/draft", json={**new, "base": 2})).status_code == 409
    request = {
        **new,
        "operation": str(uuid4()),
        "draft": draft["draft"],
        "version": 1,
        "node": {**draft["node"], "label": "设施维护"},
    }
    edited = (await c.post(BASE + "/draft", json=request)).json()
    assert edited["node"]["code"] == draft["node"]["code"] and edited["version"] == 2
    assert (
        await c.post(BASE + "/draft", json={**request, "operation": str(uuid4())})
    ).status_code == 409
    assert (await c.get(BASE + "/preview/" + new["operation"])).status_code == 409
    preview = (await c.get(BASE + "/preview/" + request["operation"])).json()
    publish = dict(
        operation=str(uuid4()), change=request["operation"], preview=preview["digest"]
    )
    bad = {**publish, "preview": "0" * 64}
    assert (await c.post(BASE + "/publish", json=bad)).status_code == 409
    published = await c.post(BASE + "/publish", json=publish)
    assert published.status_code == 200, published.text
    assert published.json()["revision"] == 2
    assert (
        await c.get(BASE + "/receipts/" + publish["operation"])
    ).json() == published.json()
    assert (await c.post(BASE + "/publish", json=publish)).json() == published.json()
    assert (
        await c.post(BASE + "/publish", json={**publish, "operation": str(uuid4())})
    ).status_code == 409
    assert await sql(db, "SELECT count(*) FROM classification_release") == 2
    assert (
        await sql(db, "SELECT count(*) FROM classification_notice WHERE revision=2")
        == 4
    )
    current = (await c.get(BASE)).json()
    assert current["definition"]["industries"][-1]["label"] == "设施维护"
    assert (
        len(
            (await c.get(BASE, params=dict(revision=1))).json()["definition"][
                "industries"
            ]
        )
        == 29
    )
    assert (await c.post(BASE + "/draft", json=add())).status_code == 409
    user.subject = "unrelated"
    assert (await c.get(BASE + "/receipts/" + publish["operation"])).status_code == 403


async def test_scoped_suggestion_is_not_public_edit_authority(editor, db):
    c, user = editor
    await grant(db, user.subject, industry="ind_0021")
    proposal = add()
    draft = (await c.post(BASE + "/draft", json=proposal)).json()
    assert draft["suggestion"] is True
    preview = (await c.get(BASE + "/preview/" + proposal["operation"])).json()
    payload = dict(
        operation=str(uuid4()), change=proposal["operation"], preview=preview["digest"]
    )
    assert (await c.post(BASE + "/publish", json=payload)).status_code == 403
    node = dict(
        kind="specialty",
        label="授信评估",
        meaning="信用分析",
        boundary="企业",
        industry="ind_0022",
    )
    assert (
        await c.post(BASE + "/draft", json={**add(), "node": node})
    ).status_code == 403
    scoped = {**add(), "node": {**node, "industry": "ind_0021"}}
    response = await c.post(BASE + "/draft", json=scoped)
    assert response.status_code == 200 and not response.json()["suggestion"]
    async with db() as s, s.begin():
        await s.execute(text("DELETE FROM classification_grant"))
    assert (await c.get(BASE + "/receipts/" + scoped["operation"])).status_code == 403
    assert (await c.post(BASE + "/draft", json=scoped)).status_code == 403
    user.subject = "supervisor"
    await grant(db, "supervisor", edit=False)
    assert (await c.post(BASE + "/draft", json=add())).status_code == 403
    assert (await c.post(BASE + "/publish", json=payload)).status_code == 409
    payload["preview"] = (
        await c.get(BASE + "/preview/" + proposal["operation"])
    ).json()["digest"]
    assert (await c.post(BASE + "/publish", json=payload)).status_code == 200


async def test_parallel_draft_updates_and_concurrent_publication(editor, db):
    import asyncio

    c, user = editor
    await grant(db, user.subject)
    first = (await c.post(BASE + "/draft", json=add())).json()
    edits = [
        dict(
            operation=str(uuid4()),
            draft=first["draft"],
            version=1,
            base=1,
            node={**first["node"], "label": title},
        )
        for title in ("新名称一", "新名称二")
    ]
    changes = await asyncio.gather(
        *(c.post(BASE + "/draft", json=edit) for edit in edits)
    )
    assert sorted(r.status_code for r in changes) == [200, 409]
    chosen = next(r.json() for r in changes if r.status_code == 200)
    preview = (await c.get(BASE + "/preview/" + chosen["operation"])).json()
    actions = [
        dict(
            operation=str(uuid4()),
            change=chosen["operation"],
            preview=preview["digest"],
        )
        for _ in range(2)
    ]
    results = await asyncio.gather(
        *(c.post(BASE + "/publish", json=p) for p in actions)
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    assert await sql(db, "SELECT count(*) FROM classification_change") == 2
    assert (
        await sql(db, "SELECT count(*) FROM classification_notice WHERE revision=2")
        == 4
    )


async def test_rejected_rename_cannot_change_meaning_or_reuse_another_code(editor, db):
    c, user = editor
    await grant(db, user.subject)
    data = (await c.get(BASE)).json()["definition"]
    bank = {**data["industries"][20], "kind": "industry"}
    for invalid in (
        dict(meaning="这是其他行业"),
        dict(boundary="改变边界"),
        dict(code="ind_9999"),
        dict(label=data["industries"][0]["label"]),
        dict(parent=bank["code"]),
    ):
        response = await c.post(
            BASE + "/draft", json={**add(), "node": {**bank, **invalid}}
        )
        assert response.status_code == 422, response.text
    assert await sql(db, "SELECT count(*) FROM classification_change") == 0
    renamed = (
        await c.post(
            BASE + "/draft", json={**add(), "node": {**bank, "label": "商业银行"}}
        )
    ).json()
    preview = (await c.get(BASE + "/preview/" + renamed["operation"])).json()
    assert preview["previous"]["label"] == "银行"
    request = dict(
        operation=str(uuid4()), change=renamed["operation"], preview=preview["digest"]
    )
    assert (await c.post(BASE + "/publish", json=request)).status_code == 200
    saved = (await c.get(BASE)).json()["definition"]["industries"][20]
    assert saved["code"] == bank["code"] and saved["label"] == "商业银行"
    assert saved["mappings"] == bank["mappings"]


async def test_only_import_can_establish_original_evidence(editor, db):
    c, user = editor
    await grant(db, user.subject)
    data = (await c.get(BASE)).json()["definition"]
    bank = {**data["industries"][20], "kind": "industry"}
    entry = bank["mappings"][0]
    for node in (
        {**bank, "mappings": []},
        {**bank, "mappings": [{**entry, "basis": "伪造的原始依据"}]},
        {**add()["node"], "mappings": [entry]},
    ):
        assert (
            await c.post(BASE + "/draft", json={**add(), "node": node})
        ).status_code == 422
    assert await sql(db, "SELECT count(*) FROM classification_change") == 0


async def test_removed_scope_does_not_confer_edit_rights(editor, db):
    c, user = editor
    await grant(db, user.subject, industry="ind_9999")
    assert (await c.post(BASE + "/draft", json=add())).status_code == 403
    assert (await c.get(BASE)).status_code == 403


async def test_dimension_rules_use_same_draft_rights_snapshot_and_receipt(editor, db):
    c, user = editor
    await grant(db, user.subject)
    state = (await c.get(BASE)).json()
    assert "dimensions" in state
    rules = {r["code"]: r for r in state["dimensions"]}
    assert len(rules) == 7
    node = dict(
        kind="dimension",
        code="market",
        required=True,
        active=True,
        choices=[
            *rules["market"]["choices"],
            {"code": "new_local", "label": "本地测试"},
        ],
    )
    body = {**add(), "node": node}
    user.subject = "specialist"
    await grant(db, user.subject, industry="ind_0021")
    assert (await c.post(BASE + "/draft", json=body)).status_code == 403
    user.subject = "editor"
    for invalid in (
        {"when": {"field": "market", "value": "cn"}},
        {"disabled": ["unknown"]},
        {"choices": []},
        {"active": False},
    ):
        r = await c.post(BASE + "/draft", json={**add(), "node": {**node, **invalid}})
        assert r.status_code == 422, r.text
    changed = await c.post(BASE + "/draft", json=body)
    assert changed.status_code == 200, changed.text
    preview = (await c.get(BASE + "/preview/" + body["operation"])).json()
    assert preview["previous"]["required"] is False
    assert preview["impact"] == {"assigned": 0}
    release = dict(
        operation=str(uuid4()), change=body["operation"], preview=preview["digest"]
    )
    posted = await c.post(BASE + "/publish", json=release)
    assert posted.status_code == 200, posted.text
    assert (
        await c.get(BASE + "/receipts/" + release["operation"])
    ).json() == posted.json()
    now = (await c.get(BASE)).json()
    assert now["revision"] == 2 and now["definition"]["program"] == 2
    market = next(r for r in now["dimensions"] if r["code"] == "market")
    assert market["required"] and market["choices"][-1]["code"] == "new_local"
    assert (await c.get(BASE, params={"revision": 1})).json()["dimensions"] == state[
        "dimensions"
    ]


async def test_preview_exercises_the_same_groups_before_and_after_release(editor, db):
    c, user = editor
    await grant(db, user.subject)
    assert (await c.get(BASE)).json()["example"] is None
    for rev, industry in enumerate(("ind_0021", "ind_0022"), start=1):
        req = {
            **add(),
            "base": rev,
            "node": dict(
                kind="specialty",
                industry=industry,
                label="业务复核",
                meaning="核对本行业业务",
                boundary="只查所选范围",
            ),
        }
        draft = (await c.post(BASE + "/draft", json=req)).json()
        preview = (await c.get(BASE + "/preview/" + draft["operation"])).json()
        example = preview["example"]
        assert example["groups"][0]["specialty"] == draft["node"]["code"]
        assert example["groups"][0]["industry"] == industry
        assert example["results"] == [True, True, False]
        release = dict(
            change=draft["operation"], preview=preview["digest"], operation=str(uuid4())
        )
        assert (await c.post(BASE + "/publish", json=release)).status_code == 200
        path = BASE + "/nodes/" + draft["node"]["code"]
        assert (await c.get(path, params={"revision": rev})).status_code == 404
        saved = (await c.get(path, params={"revision": rev + 1})).json()
        assert saved["history"] == [rev + 1] and saved["impact"] == {
            "assigned": 0,
            "methods": 0,
        }
        published = (await c.get(BASE)).json()["example"]
        assert published["results"] == example["results"]
    assert {x["industry"] for x in published["groups"]} == {"ind_0021", "ind_0022"}
    assert len({x["specialty"] for x in published["groups"]}) == 2


async def test_node_references_and_published_history_respect_scope_and_revision(
    editor, db
):
    c, actor = editor
    endpoint = BASE + "/nodes/"
    bank = endpoint + "ind_0021?revision=1"
    assert (await c.get(bank)).status_code == 403
    await grant(db, actor.subject)
    start = await c.get(bank)
    assert start.status_code == 200, start.text
    assert start.json() == {
        "revision": 1,
        "code": "ind_0021",
        "history": [1],
        "impact": {"assigned": 0, "research": 0, "requests": 0, "methods": 0},
    }
    node = (await c.get(BASE)).json()["definition"]["industries"][0]
    url = endpoint + node["code"]
    for base in (1, 2):
        change = {
            **add(),
            "base": base,
            "node": {**node, "kind": "industry", "label": f"更名{base}"},
        }
        saved = await c.post(BASE + "/draft", json=change)
        assert saved.status_code == 200, saved.text
        preview = (await c.get(BASE + "/preview/" + change["operation"])).json()
        detail = (await c.get(url, params={"revision": base})).json()
        assert detail["impact"] == preview["impact"]
        assert detail["history"] == list(range(base, 0, -1))
        published = await c.post(
            BASE + "/publish",
            json={
                "operation": str(uuid4()),
                "change": change["operation"],
                "preview": preview["digest"],
            },
        )
        assert published.status_code == 200, published.text
    assert (await c.get(url + "?revision=2")).json()["history"] == [2, 1]
    assert (await c.get(url + "?revision=3")).json()["history"] == [3, 2, 1]
    assert (await c.get(endpoint + "ind_0000?revision=1")).status_code == 404
    actor.subject = "limited"
    await grant(db, actor.subject, industry="ind_0021")
    assert (await c.get(bank)).json()["impact"] == {}
    assert await sql(db, "SELECT count(*) FROM classification_release") == 3


async def test_branch_counts_distinct_items_and_rechecks_changed_impact(editor, db):
    c, actor = editor
    await grant(db, actor.subject)
    proposal = add(parent="ind_0021")
    draft = (await c.post(BASE + "/draft", json=proposal)).json()
    child = draft["node"]["code"]

    async def preview(operation):
        return (await c.get(BASE + "/preview/" + operation)).json()

    async def publish(view):
        return await c.post(
            BASE + "/publish",
            json=dict(
                operation=str(uuid4()), change=view["change"], preview=view["digest"]
            ),
        )

    assert (await publish(await preview(draft["operation"]))).status_code == 200
    nodes = (await c.get(BASE)).json()["definition"]["industries"]
    bank = next(n for n in nodes if n["code"] == "ind_0021")
    update = {
        **add(),
        "base": 2,
        "node": {**bank, "kind": "industry", "label": "银行服务"},
    }
    assert (await c.post(BASE + "/draft", json=update)).status_code == 200
    stale = await preview(update["operation"])
    async with db() as session, session.begin():
        await session.execute(
            text("""
            INSERT INTO user_data_item
            (id, owner_subject, name, object_key, media_type, size_bytes, sha256,
             content_origin, license, description_status, current_version, industry,
             affiliations, classification_revision)
            SELECT uuid_generate_v4(),'alice',name,name,'text/plain',1,repeat('a',64),
                'upload','self','confirmed',1,:code,groups,2
            FROM (VALUES ('child',jsonb_build_object(CAST(:code AS text),'[]'::jsonb)),
            ('both',jsonb_build_object(CAST(:code AS text),'[]'::jsonb,
                'ind_0021','[]'::jsonb))
            ) AS facts(name,groups)
        """),
            dict(code=child),
        )
    from test_personal_methods import notice

    from app.domain.method_classification import AuthorEdit
    from app.domain.personal_methods import HoldingNotice
    from app.infrastructure.repositories.personal_methods import (
        author_classification,
        receive,
    )

    async with db() as session:
        note = HoldingNotice.model_validate(notice())
        held = await receive(session, "author", note)
        for index, keys in enumerate(([child], ["ind_0021", child])):
            await author_classification(
                session,
                note.operation,
                edit=AuthorEdit(
                    operation=uuid4(),
                    expected_revision=index,
                    classification_revision=2,
                    payload_sha256=held.payload_sha256,
                    service_industries=tuple(keys),
                    specialties=(),
                ),
            )
    fresh = await preview(update["operation"])
    detail = (await c.get(BASE + "/nodes/ind_0021?revision=2")).json()
    assert (
        detail["impact"]
        == fresh["impact"]
        == {"research": 2, "assigned": 2, "requests": 0, "methods": 1}
    )
    assert (await publish(stale)).status_code == 409
    assert (
        await sql(db, "SELECT count(*) FROM classification_notice WHERE revision=3")
        == 0
    )
    assert (await publish(fresh)).status_code == 200
