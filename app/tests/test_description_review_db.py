"""A description edit cannot silently rename a published observation."""

import asyncio
from uuid import uuid4

from description_support import edit_description
from intake_support import place_file
from original_sample import report_origin
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import api as api
from test_user_data import CSV
from web_transfer import WEB
from web_transfer import upload_entry as _upload


async def private_report(api):
    client, _, services = api
    rows = await services.library.deliver_collected(
        "knowfeed",
        "archive",
        "issue",
        "report.csv",
        CSV,
        [
            dict(
                subject="alice",
                item_ref="order-1",
                prefill=dict(
                    subject="600519.SH",
                    doc_type="annual_report",
                    period_start="2025-01-01",
                    period_end="2025-12-31",
                    disclosed_on="2026-03-28",
                ),
            )
        ],
        origin=report_origin(),
    )
    return f"{WEB}/materials/{rows[0]['material_id']}"


async def test_plain_description_change_cannot_replace_a_confirmed_identity(api):
    client, _, _ = api
    path = await private_report(api)
    prior = (await client.get(path + "/history")).json()
    response = await client.put(
        path + "/description",
        json=dict(
            doc_type="annual_report",
            subject="000001.SZ",
            period_start="2025-01-01",
            period_end="2025-12-31",
            confirm=True,
        ),
    )
    assert response.status_code in (404, 405)
    assert (await client.get(path + "/history")).json() == prior
    entry = (await client.get(path)).json()
    assert entry["material"]["description"]["subject"] == "600519.SH"


async def test_research_reports_carry_their_dimensions(api):
    """SDD 0049：研报的几维照 Wind 研报平台；只有研报能带；描述读出带大类。"""
    client, _, _ = api
    material_id = (await _upload(client, "中信-茅台点评.csv"))["material"][
        "material_id"
    ]
    described = await edit_description(
        client,
        f"{WEB}/materials/{material_id}",
        json={
            "subject": "600519.SH",
            "doc_type": "research_company",
            "industry": "ind_0019",
            "classification_revision": 1,
            "topics": ["results"],
            "language": "zh",
            "attributes": {
                "institution": "中信证券",
                "analysts": ["张三"],
                "rating": "买入",
                "forecast": ["rating_change"],
                "depth": "regular",
            },
            "confirm": True,
        },
    )
    assert described.status_code == 200, described.text
    d = described.json()["material"]["description"]
    assert (d["doc_type"], d["doc_class"], d["industry"]) == (
        "research_company",
        "research",
        "ind_0019",
    )
    assert d["attributes"]["institution"] == "中信证券"
    for bad, code in (
        ({"doc_type": "research"}, "doc_type_invalid"),  # 描述只记细类
        (
            {"doc_type": "annual_report", "attributes": {"rating": "买入"}},
            "attributes_invalid",
        ),
        ({"doc_type": "research_company", "industry": "白酒"}, "industry_invalid"),
        ({"doc_type": "research_company", "topics": ["gossip"]}, "topics_invalid"),
    ):
        refused = await edit_description(
            client, f"{WEB}/materials/{material_id}", json=bad
        )
        assert (refused.status_code, refused.json()["code"]) == (422, code), bad


async def plan(client, path, fields):
    entry = (await client.get(path)).json()
    form = dict(
        description=fields,
        revision=entry["description_revision"],
        version=entry["version"]["version_no"],
    )
    checked = await client.post(path + "/description/preview", json=form)
    assert checked.status_code == 200, checked.text
    return checked.json(), dict(
        **form,
        operation=str(uuid4()),
        digest=checked.json()["digest"],
        reason="核对原归属和用途",
    )


async def test_reassigning_a_published_material_cannot_be_approved_by_the_owner(
    api, db
):
    client, _, _ = api
    path = await private_report(api)
    prior = (await client.get(path + "/history")).json()
    fields = dict(
        doc_type="annual_report",
        subject="600519.SH",
        period_start="2025-01-01",
        period_end="2025-12-31",
        disclosed_on="2026-03-28",
        confirm=True,
    )
    snapshot = await sql(db, "select count(*) from reading_attempt")
    for patch in (
        dict(subject="000001.SZ"),
        dict(edition="summary"),
        dict(disclosed_on=None),
    ):
        review, command = await plan(client, path, fields | patch)
        assert review["blocked"] == "origin"
        assert review["differences"][0]["field"] in patch
        denied = await client.post(path + "/description/changes", json=command)
        assert denied.status_code == 409
    assert (await client.get(path + "/history")).json() == prior
    changed = await edit_description(
        client, path, fields | dict(industry="ind_0021", classification_revision=1)
    )
    assert changed.json()["description_revision"] == 1
    assert changed.json()["material"]["description"]["industry"] == "ind_0021"
    assert await sql(db, "select count(*) from reading_attempt") == snapshot
    assert await sql(db, "select count(*) from user_data_version") == 1


async def test_approval_keeps_history_and_does_not_make_a_content_version(api):
    client, state, _ = api
    entry = await _upload(client, "table.csv")
    path = WEB + "/materials/" + entry["material"]["material_id"]
    fields = dict(subject="000001.SZ", doc_type="statistical_data", confirm=True)
    review, command = await plan(client, path, fields)
    assert not review["blocked"] and len(review["differences"]) >= 1
    url = path + "/description/changes"
    assert (await client.post(url, json=command | dict(reason=None))).status_code == 422
    assert (
        await client.post(url, json=command | dict(digest="0" * 64))
    ).status_code == 409
    first, replay = await asyncio.gather(
        *(client.post(url, json=command) for _ in range(2))
    )
    assert first.status_code == replay.status_code == 200, first.text
    assert first.json() == replay.json()
    assert (
        await client.post(url, json=command | dict(reason="另一笔"))
    ).status_code == 409
    details = (await client.get(path)).json()
    description = details["material"]["description"]
    assert (
        description["subject"] == "000001.SZ" and description["status"] == "confirmed"
    )
    assert (
        details["material"]["current_version"] == details["description_revision"] == 1
    )
    history = (await client.get(path + "/history")).json()
    assert [h["what"] for h in history] == ["recognized", "description"]
    assert history[1]["after"]["subject"] == "000001.SZ"
    assert [row["operation"] for row in history] == [None, command["operation"]]
    assert all("signature" not in row for row in history)
    updated = await edit_description(client, path, fields | dict(confirm=False))
    assert updated.json()["material"]["description"]["status"] == "unconfirmed"
    lookup = url + "/" + command["operation"]
    assert (await client.get(lookup)).json() == first.json()
    state["user"] = "bob"
    assert (await client.get(lookup)).status_code == 404
    assert (await client.post(url, json=command)).status_code == 404


async def test_concurrent_edit_and_new_version_invalidate_previous_review(api):
    client, _, services = api
    material = (await _upload(client))["material"]["material_id"]
    path = WEB + "/materials/" + material
    _, first = await plan(client, path, dict(subject="600519.SH"))
    _, second = await plan(client, path, dict(subject="000001.SZ"))
    url = path + "/description/changes"
    results = await asyncio.gather(
        *(client.post(url, json=body) for body in [first, second])
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    _, new = await plan(client, path, dict(language="zh"))
    await place_file(
        services.db, services.library, "alice", None, CSV + b"new", base=(material, 1)
    )
    assert (await client.post(url, json=new)).status_code == 409
    assert (await client.get(path)).json()["description_revision"] == 1


async def test_same_size_replacement_and_lost_authority_are_rechecked(api, db):
    from display_support import set_display
    from test_library_web_http import ADMIN

    client, _, services = api
    material = (await _upload(client))["material"]["material_id"]
    path = WEB + "/materials/" + material
    fields = dict(subject="600519.SH")
    await set_display(services.library, "alice", material, "knowbench")
    first, stale = await plan(client, path, fields)
    await set_display(services.library, "alice", material, "knowbench", False)
    await set_display(services.library, "alice", material, "knowlab")
    newer, valid = await plan(client, path, fields)
    assert first["uses"] == newer["uses"] == 1
    assert first["digest"] != newer["digest"]
    route = path + "/description/changes"
    assert (await client.post(route, json=stale)).status_code == 409
    assert (await client.post(route, json=valid)).status_code == 200
    _, withdrawn = await plan(client, path, dict(subject="000001.SZ"))
    response = await client.post(
        f"{ADMIN}/materials/{material}/disable", json={"reason": "核验出处"}
    )
    assert response.status_code == 204
    assert (await client.post(route, json=withdrawn)).status_code == 404
    assert (await client.get(route + "/" + valid["operation"])).status_code == 404
    assert (
        await sql(
            db, "select count(*) from user_data_material_log where review is not null"
        )
        == 1
    )


async def test_new_standard_values_prevent_owner_relabeling(api, db):
    from reading_support import choose, claim
    from test_user_facts_db import statements

    from app.domain.processing_order import FACTS_VERSION

    client, _, services = api
    library = services.library
    item, _ = await place_file(db, library, "alice", "report.pdf", b"%PDF-1.7\nprivate")
    path = WEB + "/materials/" + item.id
    fields = dict(subject="600519.SH")
    prior, stale = await plan(client, path, fields)
    assert prior["facts"] == 0 and not prior["blocked"]
    choice = await choose(library, "alice", item.id, 1, "table")
    await library.consent_processing("alice", item.id, 1, choice)
    grant = await claim(services.runs, item.id, "table")
    await services.runs.write_facts(
        "knowfeed", grant.id, FACTS_VERSION, statements(1500, 300, 1300)
    )
    view, invalid = await plan(client, path, fields)
    assert view["blocked"] == "facts" and view["facts"] > 0
    for request in (stale, invalid):
        assert (
            await client.post(path + "/description/changes", json=request)
        ).status_code == 409
    assert await sql(db, "select count(*) from user_data_fact") == view["facts"]
    assert (
        await sql(
            db, "select count(*) from user_data_material_log where review is not null"
        )
        == 0
    )
    assert await sql(db, "select count(*) from reading_attempt") == 1
