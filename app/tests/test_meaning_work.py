"""A dictionary import is only evidence. Work, grants and decisions are separate."""

import asyncio
from uuid import uuid4

from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_meaning_import import BASE as IMPORTS
from test_meaning_import import confirm, preview, standard

WORK = "/api/admin/v1/user-data/meaning-work"


async def setup_source(editor, db):
    client, actor = editor
    actor.issuer = "https://id.test"
    origin = await standard(client, actor, db)
    selection = dict(
        permission=origin["permission"],
        lines=[
            {"code": "IS.REVENUE"},
            {"code": "IS.BANK_OPERATING_INCOME"},
            {"code": "IS.TOTAL_REVENUE"},
            {"code": "WRONG"},
        ],
    )
    result = await client.post(
        IMPORTS, json=confirm(selection, await preview(client, selection))
    )
    assert result.status_code == 200, result.text
    await sql(
        db,
        """INSERT INTO standard_authority(subject,can_review,can_publish)
        VALUES('judge',true,false),('release',false,true),('both',true,true)""",
    )
    return dict(batch=result.json()["operation"], code="IS.REVENUE")


def paper(name="报告主体", **extra):
    return (
        dict(
            kind="role",
            name=name,
            description="对原版披露结果负责的报告实体",
            applies="以报告的合并范围为准",
            excludes="不能用可比公司的数据",
            positive="同版合并报表主体",
            negative="同行对照主体",
            basis="原表列明的编制单位",
            classification={"revision": 1},
        )
        | extra
    )


def save(source, content=None, base=None):
    return {**source, "action": "save", "base": base, "document": content or paper()}


def decide(receipt, action, reason="已核对来源与边界"):
    return {
        "batch": receipt["batch"],
        "code": receipt["code"],
        "base": receipt["operation"],
        "action": action,
        "reason": reason,
    }


async def inspect(client, request):
    res = await client.post(WORK + "/preview", json=request)
    assert res.status_code == 200, res.text
    return res.json()


async def commit_body(client, request):
    shown = await inspect(client, request)
    return dict(operation=str(uuid4()), change=request, preview=shown["digest"])


async def act(client, request):
    payload = await commit_body(client, request)
    res = await client.post(WORK, json=payload)
    assert res.status_code == 200, res.text
    result = res.json()
    assert result["operation"] == payload["operation"]
    assert result["action"] == request["action"]
    assert result == (await client.get(WORK + "/" + payload["operation"])).json()
    return result


async def test_workspace_requires_an_accepted_line_and_actual_rights(editor, db):
    client, actor = editor
    source = await setup_source(editor, db)
    res = await client.get(WORK)
    assert res.status_code == 200, res.text
    assert not res.json()["records"]
    assert {c["code"] for c in res.json()["sources"]} == {
        "IS.REVENUE",
        "IS.BANK_OPERATING_INCOME",
        "IS.TOTAL_REVENUE",
    }
    wrong = source | dict(code="WRONG")
    assert (await client.post(WORK + "/preview", json=save(wrong))).status_code == 404
    assert (
        await client.post(WORK + "/preview", json=save(source) | {"can_publish": True})
    ).status_code == 422
    assert (
        await client.post(
            WORK + "/preview",
            json=save(
                source, paper(classification={"revision": 1, "industry": "ind_zzzz"})
            ),
        )
    ).status_code == 422
    assert (
        await client.post(
            WORK + "/preview", json=save(source, paper(classification={"revision": 2}))
        )
    ).status_code == 409
    actor.subject = "judge"
    assert (await client.post(WORK + "/preview", json=save(source))).status_code == 403
    actor.subject = "no"
    assert (await client.get(WORK)).status_code == 403
    assert await sql(db, "select count(*) from semantic_action") == 0
    assert await sql(db, "select count(*) from semantic_revision") == 0


async def test_review_after_return_keeps_original_and_rechecks_authors(
    editor, db, registry
):
    client, actor = editor
    source = await setup_source(editor, db)
    await sql(
        db,
        "UPDATE standard_authority SET can_review=true,can_publish=true"
        " WHERE subject='editor'",
    )
    draft = await act(client, save(source))
    assert draft["revision"] == 1 and draft["version"] == draft["operation"]
    sent = await act(client, decide(draft, "submit"))
    approve = decide(sent, "approve")
    assert (await client.post(WORK + "/preview", json=approve)).status_code == 403
    actor.subject = "judge"
    registry.available = False
    assert (await client.post(WORK + "/preview", json=approve)).status_code == 503
    registry.available = True
    registry.eligible = False
    assert (await client.post(WORK + "/preview", json=approve)).status_code == 403
    registry.eligible = True
    obsolete = await commit_body(client, approve)
    assert registry.calls[-1].participants == ("editor",)
    assert registry.calls[-1].kind == "meaning"
    registry.eligible = False
    assert (await client.post(WORK, json=obsolete)).status_code == 403
    registry.eligible = True
    correction = await act(client, decide(sent, "return", "需列出适用期"))
    assert (await client.post(WORK, json=obsolete)).status_code == 409
    actor.subject = "editor"
    changed = await act(
        client, save(source, paper(since="2024-01-01"), correction["operation"])
    )
    assert changed["term"] == draft["term"] and changed["revision"] == 2
    submitted = await act(client, decide(changed, "submit"))
    actor.subject = "judge"
    accepted = await act(client, decide(submitted, "approve"))
    assert accepted["version"] == changed["version"]
    assert await sql(db, "SELECT count(*) FROM semantic_publication") == 0
    assert (await client.get(WORK + "/" + correction["operation"])).json() == correction
    current = (await client.get(WORK, params={"operation": draft["operation"]})).json()
    assert current["current"]["operation"] == accepted["operation"]
    assert current["current"]["document"]["since"] == "2024-01-01"
    assert len(current["history"]) == 6
    actor.subject = "editor"
    assert (
        await client.post(WORK + "/preview", json=decide(accepted, "publish"))
    ).status_code == 403
    actor.subject = "release"
    issued = await act(client, decide(accepted, "publish"))
    assert issued["sequence"] == 1
    assert await sql(db, "SELECT count(*) FROM semantic_publication") == 1
    assert await sql(db, "SELECT count(*) FROM user_data_fact") == 0
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 0


async def test_preview_changes_and_concurrent_saves_have_single_effect(editor, db):
    client, actor = editor
    source = await setup_source(editor, db)
    command = await commit_body(client, save(source))

    async def write(payload):
        return await client.post(WORK, json=payload)

    first, second = await asyncio.gather(write(command), write(command))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    changed = command | {"change": save(source, paper("报表范围"))}
    assert (await write(changed)).status_code == 409
    assert (await write(command | dict(operation=str(uuid4())))).status_code == 409
    base = command["operation"]
    a, b = [
        await commit_body(client, save(source, paper(v), base))
        for v in ["报告企业", "报表主体"]
    ]
    attempts = await asyncio.gather(write(a), write(b))
    assert sorted(x.status_code for x in attempts) == [200, 409]
    await sql(db, "DELETE FROM standard_authority WHERE subject='editor'")
    assert (await write(command)).status_code == 403
    assert (await client.get(WORK + "/" + base)).status_code == 403
    assert await sql(db, "select count(*) from semantic_revision") == 2
    assert await sql(db, "select count(*) from semantic_action") == 2
    assert await sql(db, "select count(*) from semantic_publication") == 0


async def publish(editor, source, doc):
    client, actor = editor
    actor.subject = "editor"
    draft = await act(client, save(source, doc))
    submitted = await act(client, decide(draft, "submit"))
    actor.subject = "judge"
    accepted = await act(client, decide(submitted, "approve"))
    actor.subject = "release"
    return await act(client, decide(accepted, "publish"))


async def test_exact_roles_and_dimensions_then_stop_transitive_use(
    editor, db, registry
):
    client, actor = editor
    source = await setup_source(editor, db)
    role = await publish(editor, source, paper())
    axis = await publish(
        editor,
        source,
        paper(
            "口径",
            kind="dimension",
            domain="取数范围",
            comparison="exact",
            identity=True,
            values=["group", "parent"],
        ),
    )
    actor.subject = "editor"
    doc = paper(
        "营业收入",
        kind="term",
        roles=[role["version"]],
        dimensions=[dict(version=axis["version"], need="required")],
        aliases=[dict(name="营收", language="zh-CN", context="指定的合并利润表")],
    )
    for attempted in [
        doc | dict(roles=[axis["version"]]),
        doc | dict(roles=[]),
        doc | dict(dimensions=[dict(version=axis["version"], need="conditional")]),
        doc
        | dict(
            dimensions=[
                dict(
                    version=axis["version"],
                    need="irrelevant",
                    when=dict(axis=axis["version"], value="group"),
                )
            ]
        ),
        doc | dict(negative=doc["positive"]),
        doc | dict(since="2021-12-31", until="2021-01-01"),
    ]:
        assert (
            await client.post(WORK + "/preview", json=save(source, attempted))
        ).status_code == 422
    first = await publish(editor, source, doc)
    alt = source | {"code": "IS.BANK_OPERATING_INCOME"}
    other = await publish(editor, alt, doc | dict(description="银行披露的利润表首行"))
    assert first["term"] != other["term"]
    same = (await client.get(WORK, params={"name": "营收", "kind": "term"})).json()
    assert {r["term"] for r in same["records"]} == {first["term"], other["term"]}
    rule = paper(
        "同名不互用",
        kind="mapping",
        start=first["version"],
        target=other["version"],
        relation="blocked",
    )
    blocked = await publish(editor, source, rule)
    assert blocked["sequence"] == 5
    actor.subject = "editor"
    disputed = rule | dict(relation="equivalent", description="待复查的同名解释")
    proposal = await act(client, save(source, disputed))
    assert proposal["impact"]["issues"] == ["conflict"]
    sent = await act(client, decide(proposal, "submit"))
    for query, expected in [
        (dict(uses=first["version"]), {blocked["term"], sent["term"]}),
        (dict(uses=str(uuid4())), set()),
        (dict(dispute="conflict"), {sent["term"]}),
    ]:
        matches = await client.get(WORK, params=query)
        assert matches.status_code == 200, matches.text
        assert {r["term"] for r in matches.json()["records"]} == expected
    actor.subject = "judge"
    approve = await commit_body(client, decide(sent, "approve"))
    assert (await client.post(WORK, json=approve)).status_code == 409
    actor.subject = "editor"
    changed = save(
        source, doc | {"description": "同一项改成净利润"}, first["operation"]
    )
    assert (await client.post(WORK + "/preview", json=changed)).status_code == 422
    await act(client, save(source, paper("新显示名"), role["operation"]))
    actor.subject = "release"
    withdraw = decide(role, "block", "原依据撤回，未发停止")
    impact = await inspect(client, withdraw)
    assert {row["version"] for row in impact["affected"]} == {
        r["version"] for r in (first, other, blocked)
    }
    stopped = await act(client, withdraw)
    assert stopped["sequence"] == 6
    for entry, status in [
        (role, "block"),
        (axis, "available"),
        (first, "dependency"),
        (blocked, "dependency"),
    ]:
        response = (
            await client.get(WORK, params=dict(operation=entry["operation"]))
        ).json()
        assert response["states"][0]["status"] == status
        assert response["states"][0]["version"] == entry["version"]
        assert response["states"][0]["document"] == entry["document"]
        if entry == role:
            assert response["current"]["document"]["name"] == "新显示名"
            assert response["states"][0]["document"]["name"] == "报告主体"
    current = (await client.get(WORK, params=source)).json()
    assert [r["version"] for r in current["options"]] == [axis["version"]]
    assert (await client.get(WORK + "/" + role["operation"])).json() == role
    actor.subject = "editor"
    assert (
        await client.post(WORK + "/preview", json=save(source, doc))
    ).status_code == 409
    assert await sql(db, "select count(*) from semantic_publication") == 6
    assert await sql(db, "select count(*) from user_data_fact") == 0


async def test_no_draft_right_from_import_and_revoke_one_scope(editor, db):
    client, actor = editor
    source = await setup_source(editor, db)
    key = str(uuid4())
    await sql(
        db,
        """INSERT INTO semantic_mandate(
        id,space,title,subject,source,revision,purpose,valid_from,valid_until)
      VALUES(:id,'organization:one','One','editor','knowbase.account','2',
        'fact_standardization',now()-interval '1 hour',now()+interval '1 hour')""",
        id=key,
    )
    options = (await client.get(IMPORTS)).json()["sources"]
    selection = dict(
        permission=next(
            s["permission"] for s in options if s["scope"] == "organization"
        ),
        lines=[dict(code=source["code"])],
    )
    result = await client.post(
        IMPORTS, json=confirm(selection, await preview(client, selection))
    )
    private = source | dict(batch=result.json()["operation"])
    assert (await client.post(WORK + "/preview", json=save(private))).status_code == 404
    await sql(db, "UPDATE semantic_mandate SET responsibilities=ARRAY['draft']")
    assert not any(
        s["scope"] == "organization"
        for s in (await client.get(IMPORTS)).json()["sources"]
    )
    pending = await commit_body(
        client, save(private, paper("另一个角色", description="确认前撤回"))
    )
    draft = await act(client, save(private))
    command = await commit_body(client, decide(draft, "submit"))
    actor.subject = "judge"
    assert (await client.get(WORK + "/" + draft["operation"])).status_code == 404
    assert "One" not in (await client.get(WORK)).text
    actor.subject = "editor"
    await sql(db, "UPDATE semantic_mandate SET withdrawn_at=now()")
    assert (await client.post(WORK, json=pending)).status_code == 403
    assert (await client.post(WORK, json=command)).status_code == 403
    assert (await client.get(WORK, params=private)).status_code == 403
    assert (await client.get(WORK + "/" + draft["operation"])).status_code == 404
    assert (
        await client.get(WORK, params={"operation": draft["operation"]})
    ).status_code == 403
    assert await sql(db, "select count(*) from semantic_action") == 1
    assert await sql(db, "select count(*) from semantic_publication") == 0
