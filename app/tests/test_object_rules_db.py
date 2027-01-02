"""Object rules belong to a governed domain. A staff role alone grants no source."""

import asyncio
from uuid import uuid4

from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_drop_legacy_data_db import refuses_downgrade
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_edition_selection_db import deliver
from test_library_favorites import independent_public_basis
from test_user_resolution_db import world as world

BASE = "/api/admin/v1/user-data/objects"
DOMAIN = "registry"
DESK = f"{BASE}/{DOMAIN}/rules"
RULE = dict(
    since="1990-01-01T00:00:00Z",
    zone="Asia/Shanghai",
    entities=[
        dict(code="issuer", name="发行主体"),
        dict(code="instrument", name="证券"),
    ],
    identifiers=[
        dict(
            namespace="ticker",
            entity="instrument",
            channel="channel",
            kind="periodic",
            field="issuer",
            reliable=True,
        )
    ],
    relations=[
        dict(
            code="issued_by",
            name="由其发行",
            source="instrument",
            target="issuer",
            exclusive=True,
        )
    ],
    attributes=[dict(code="place", name="所在地", source="issuer", value="text")],
)


async def test_objects_begin_with_no_implicit_scope(editor, db):
    c, actor = editor
    first = await c.get(BASE)
    assert first.status_code == 200 and first.json() == []
    assert (await c.get(DESK)).status_code == 403
    actor.roles = ("knowbase.intake",)
    assert (await c.get(BASE)).status_code == 403
    assert await sql(db, "SELECT count(*) FROM graph_rule_event") == 0


async def assign(db, actor, name, *, edit=True, publish=True):
    actor.subject = name
    actor.issuer = "https://login.example"
    return str(
        await sql(
            db,
            """
      INSERT INTO graph_mandate
          (subject,domain,assignment,can_edit,can_review,can_publish)
      VALUES (:actor, :domain, :key, :edit, true, :publish) RETURNING assignment
    """,
            actor=name,
            domain=DOMAIN,
            key=uuid4(),
            edit=edit,
            publish=publish,
        )
    )


async def allow(db, channel="channel", kind="periodic"):
    await sql(
        db,
        "INSERT INTO graph_source(domain,channel,kind) VALUES (:d,:c,:k)",
        d=DOMAIN,
        c=channel,
        k=kind,
    )


def change(assignment, rev=0, action="save", **fields):
    return (
        dict(
            assignment=assignment,
            expected=rev,
            action=action,
            **(dict(rule=RULE) if action == "save" else {}),
        )
        | fields
    )


async def command(client, request):
    reply = await client.post(DESK + "/preview", json=request)
    assert reply.status_code == 200, reply.text
    return dict(
        **request,
        operation=str(uuid4()),
        reason="检查标识来源及适用期间",
        digest=reply.json()["digest"],
    )


async def post(client, request):
    result = await client.post(DESK, json=request)
    assert result.status_code == 200, result.text
    return result.json()


async def test_source_and_identity_scope_is_bound_to_the_exact_preview(
    editor, db, world, registry
):
    c, actor = editor
    key = await assign(db, actor, "writer")
    assert (await c.get(DESK)).json()["active"] is None
    assert (await c.post(DESK + "/preview", json=change(key))).status_code == 403
    await allow(db)
    stale = await command(c, change(key))
    assert (
        await c.post(DESK, json={**stale, "assignment": str(uuid4())})
    ).status_code == 409
    await deliver(world, 1)
    assert (await c.post(DESK, json=stale)).status_code == 409
    ready = await command(c, change(key))
    saved = await post(c, ready)
    assert saved["impact"]["versions"] == saved["impact"]["identified"] == 1
    assert await post(c, ready) == saved
    assert (await c.post(DESK, json={**ready, "reason": "不同理由"})).status_code == 409
    assert (await c.get(BASE + "/receipts/" + ready["operation"])).json() == saved
    assert (await c.get(DESK)).json()["active"] is None
    assert (
        await c.post(DESK + "/preview", json=change(key, 1, "publish"))
    ).status_code == 403
    other = await assign(db, actor, "reviewer", edit=False)
    assert (await c.get(BASE + "/receipts/" + ready["operation"])).status_code == 404
    publish = await command(c, change(other, 1, "publish"))
    registry.eligible = False
    assert (await c.post(DESK, json=publish)).status_code == 403
    registry.eligible = True
    result = await post(c, publish)
    assert result["revision"] == 2 and registry.calls[-1].kind == "graph"
    before = len(registry.calls)
    assert await post(c, publish) == result and len(registry.calls) == before
    assert (await c.get(DESK)).json()["active"]["operation"] == publish["operation"]
    await post(c, await command(c, change(other, 2, "retire")))
    view = (await c.get(DESK)).json()
    assert (
        view["active"] is None and view["previous"]["operation"] == publish["operation"]
    )
    assert (await c.get(BASE + "/receipts/" + publish["operation"])).json() == result
    await sql(db, "DELETE FROM graph_mandate WHERE subject='reviewer'")
    assert (await c.get(BASE + "/receipts/" + publish["operation"])).status_code == 404
    assert (await c.post(DESK, json=publish)).status_code == 403
    await refuses_downgrade(db, "0092", "preserve object rules")
    assert await sql(db, "SELECT count(*) FROM graph_rule_event") == 3
    assert await sql(db, "SELECT count(*) FROM user_data_run_grant") == 0


async def test_same_revision_only_accepted_once_and_invalid_definitions_never_stage(
    editor, db
):
    c, actor = editor
    await allow(db)
    key = await assign(db, actor, "writer")
    for bad in (
        dict(entities=RULE["entities"] * 2),
        dict(zone="Not/AZone"),
        dict(until=RULE["since"]),
        dict(relations=[dict(RULE["relations"][0], target="missing")]),
        dict(identifiers=RULE["identifiers"] * 2),
        dict(identifiers=[dict(RULE["identifiers"][0], field="name")]),
        dict(entities=[dict(RULE["entities"][0], owner="private")]),
    ):
        req = change(key, rule={**RULE, **bad})
        assert (await c.post(DESK + "/preview", json=req)).status_code == 422
    req = await command(c, change(key))
    second = {**req, "operation": str(uuid4())}
    results = await asyncio.gather(*(c.post(DESK, json=v) for v in [req, second]))
    assert sorted(r.status_code for r in results) == [200, 409]
    assert await sql(db, "SELECT count(*) FROM graph_rule_event") == 1


async def disclose(world, code, published, *, channel="channel", mark=None):
    from datetime import date

    from original_sample import report_origin
    from test_user_data import CSV

    from app.domain.user_library import Description

    origin = report_origin(issuer=code, handoff=uuid4())
    if mark:
        origin = origin.model_copy(update={"dimensions": mark})
    return await world.lib.deliver_public_with_receipt(
        "knowfeed",
        channel,
        "source:" + code,
        "report.csv",
        CSV + code.encode(),
        Description(
            subject=code,
            doc_type="annual_report",
            period_start=date(2025, 1, 1),
            period_end=date(2025, 12, 31),
            disclosed_on=published,
        ),
        origin=origin,
    )


async def test_lost_assignment_during_review_cannot_publish(
    editor, db, registry, monkeypatch
):
    c, actor = editor
    await allow(db)
    writer = await assign(db, actor, "writer")
    await post(c, await command(c, change(writer)))
    reviewer = await assign(db, actor, "reviewer")
    request = await command(c, change(reviewer, 1, "publish"))
    check = registry.request_json

    async def revoke(*args, **kwargs):
        await sql(db, "DELETE FROM graph_mandate WHERE subject='reviewer'")
        return await check(*args, **kwargs)

    monkeypatch.setattr(registry, "request_json", revoke)
    assert (await c.post(DESK, json=request)).status_code == 403
    assert await sql(db, "SELECT count(*) FROM graph_rule_event") == 1


async def test_replacement_with_same_count_and_private_sources(editor, db, world):
    from datetime import date

    from test_user_resolution_db import ALICE

    c, actor = editor
    await allow(db)
    key = await assign(db, actor, "writer")
    await deliver(world, 1)
    request = change(key)
    stale = await command(c, request)
    await world.report(ALICE, 2025)
    await disclose(world, "600680.SH", date(2026, 3, 8), channel="another")
    assert (await command(c, request))["digest"] == stale["digest"]
    await sql(
        db,
        "UPDATE user_data_item SET disabled_at=now() WHERE subject_code='600519.SH' "
        "AND content_origin='disclosure'",
    )
    await disclose(world, "600329.SH", date(2026, 3, 8))
    latest = (await c.post(DESK + "/preview", json=request)).json()
    assert latest["versions"] == latest["identified"] == 1
    assert latest["digest"] != stale["digest"]
    assert (await c.post(DESK, json=stale)).status_code == 409
    assert await sql(db, "SELECT count(*) FROM graph_rule_event") == 0


async def test_civil_day_is_not_midnight_and_no_guess_across_a_time_change(
    editor, db, world
):
    from datetime import date

    c, actor = editor
    key = await assign(db, actor, "writer")
    await allow(db)
    await disclose(world, "600681.SH", date(2026, 3, 8))
    for at, expected in (("2026-03-09T03:59:59Z", 0), ("2026-03-09T04:00:00Z", 1)):
        rule = dict(RULE, zone="America/New_York", until=at)
        impact = (await c.post(DESK + "/preview", json=change(key, rule=rule))).json()
        assert impact["versions"] == 1 and impact["identified"] == expected
    req = change(key, rule=dict(RULE, since="2026-03-08T00:20:00+08:00"))
    assert (await c.post(DESK + "/preview", json=req)).json()["identified"] == 0


async def test_public_holding_must_still_cover_the_version_in_the_preview(
    editor, db, world
):
    c, actor = editor
    await allow(db)
    key = await assign(db, actor, "writer")
    await deliver(world, 1)
    await deliver(world, 2)
    req = change(key)
    old = await command(c, req)
    assert (await c.post(DESK + "/preview", json=req)).json()["versions"] == 2
    await sql(
        db,
        """UPDATE user_data_holding SET revoked_versions=ARRAY[1]
                     WHERE subject='public:disclosure'""",
    )
    current = (await c.post(DESK + "/preview", json=req)).json()
    assert current["versions"] == current["identified"] == 1
    assert current["digest"] != old["digest"]
    assert (await c.post(DESK, json=old)).status_code == 409
    assert await sql(db, "SELECT count(*) FROM graph_rule_event") == 0


async def test_two_current_public_bases_do_not_inflate_one_source_version(
    editor, db, world
):
    c, actor = editor
    await allow(db)
    key = await assign(db, actor, "writer")
    await deliver(world, 1)
    await independent_public_basis(db)
    req = change(key)
    response = await c.post(DESK + "/preview", json=req)
    assert response.json()["versions"] == 1
    await sql(
        db,
        """UPDATE user_data_holding SET revoked_versions=ARRAY[1]
                     WHERE ref='independent'""",
    )
    assert (await c.post(DESK + "/preview", json=req)).json()["versions"] == 1


async def test_disclosure_allows_only_disable_and_restore_in_the_preview(
    editor, db, world
):
    import pytest
    from disposal_support import restrict
    from test_restrictions_db import release

    from app.application.errors.exceptions import ForbiddenError

    c, actor = editor
    await allow(db)
    req = change(await assign(db, actor, "writer"))
    material, _, _ = await deliver(world, 1)
    await deliver(world, 2)
    stale = await command(c, req)
    with pytest.raises(ForbiddenError):
        await restrict(db, world.lib, material.id, action="purpose", value="processing")
    assert (await c.post(DESK + "/preview", json=req)).json()["digest"] == stale[
        "digest"
    ]
    receipt = await restrict(db, world.lib, material.id)
    assert receipt.versions == [1, 2]
    current = (await c.post(DESK + "/preview", json=req)).json()
    assert current["versions"] == current["identified"] == 0
    assert (await c.post(DESK, json=stale)).status_code == 409
    assert not await sql(db, "SELECT count(*) FROM graph_rule_event")
    await release(db, world.lib, receipt)
    restored = (await c.post(DESK + "/preview", json=req)).json()
    assert restored["versions"] == 2 and restored["digest"] == stale["digest"]
