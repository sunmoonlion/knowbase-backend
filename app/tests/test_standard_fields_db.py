"""Staff can verify a public raw row. A role never grants access to a private table."""

from dataclasses import replace
from uuid import uuid4

import pytest
import test_user_facts_db as facts
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_user_facts_db import world as world

BASE = "/api/admin/v1/user-data/standards"
FIELDS = BASE + "/fields"


def issue(monkeypatch, index=0, **values):
    before = facts.statements

    def changed(*args, **kwargs):
        raw = before(*args, **kwargs)
        raw[index] = replace(raw[index], **values)
        return raw

    monkeypatch.setattr(facts, "statements", changed)


async def test_nothing_until_the_role_and_source_are_available(editor, db, world):
    client, actor = editor
    assert (await client.get(FIELDS)).status_code == 403
    actor.roles = ("knowbase.intake",)
    result = await client.get(FIELDS)
    assert result.status_code == 200, result.text
    assert result.json() == {"rows": [], "more": False}
    assert (await client.get(f"{FIELDS}/{uuid4()}")).status_code == 404
    assert (await client.get(FIELDS, params={"version": 1})).status_code == 422
    for roles in (
        (),
        ("knowbase.supervisor",),
        ("knowbase.intake", "knowbase.standards"),
    ):
        actor.roles = roles
        assert (await client.get(FIELDS)).status_code == 403
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 0


@pytest.mark.parametrize("role", ["knowbase.intake", "knowbase.standards"])
async def test_fields_are_pinned_filterable_and_revocable(
    editor, db, world, monkeypatch, role
):
    client, actor = editor
    actor.roles = (role,)
    issue(monkeypatch, unit="待核", unit_source="missing")
    item, _, table = await world.publish("600519.SH", 1500, 300, 1300)
    query = dict(material=item.id, version=1, scope="consolidated", issue="unit")
    for wrong in (
        dict(version=2),
        dict(scope="parent"),
        dict(issue="source"),
        dict(period="2024-12-31"),
        dict(material=str(uuid4())),
    ):
        result = await client.get(FIELDS, params=query | wrong)
        assert result.status_code == 200, result.text
        assert result.json()["rows"] == []
    result = await client.get(FIELDS, params=query)
    [row] = result.json()["rows"]
    assert row["material"] == item.id and row["version"] == row["edition"] == 1
    assert row["table_digest"] == table.sha256
    assert row["raw"]["label"] == "营业收入" and row["raw"]["value"] == "1500.000000"
    assert row["raw"]["mapping_issue"] == "unit" and row["results"] == []
    detail = f"{FIELDS}/{row['raw']['id']}"
    result = await client.get(detail)
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["field"] == row and body["field"]["raw"]["page"] == 88
    assert body["subject"] == "600519.SH" and body["document"] == "annual_report"
    assert body["other_sources"] == []
    assert body["proposal"]["code"] == "IS.REVENUE"
    result = await client.get(
        FIELDS, params={"status": "mapped", "label": "营业", "limit": 1}
    )
    response = result.json()
    assert len(response["rows"]) == 1 and response["more"]
    [standard] = response["rows"][0]["results"]
    assert standard["unit"] == "元" and standard["rule"].endswith("statements-1")
    read = await sql(db, "SELECT count(*) FROM user_data_read")
    await sql(
        db, "UPDATE user_data_item SET disabled_at=now() WHERE id=:id", id=item.id
    )
    assert (await client.get(detail)).status_code == 404
    assert (await client.get(FIELDS)).json()["rows"] == []
    assert await sql(db, "SELECT count(*) FROM user_data_read") == read


async def test_no_private_rows_by_id_label_or_comparison(
    editor, db, world, monkeypatch
):
    client, actor = editor
    actor.roles = ("knowbase.standards",)
    issue(monkeypatch, label="营业收入待核")
    item, _, _ = await world.publish("600519.SH", 1500, 300, 1300)
    result = await client.get(FIELDS)
    assert result.status_code == 200, result.text
    [row] = result.json()["rows"]
    path = f"{FIELDS}/{row['raw']['id']}"
    detail = (await client.get(path)).json()
    assert detail["proposal"] is None
    await sql(
        db,
        "UPDATE user_data_item SET owner_subject='alice', "
        "content_origin='collected',license='self' WHERE id=:id",
        id=item.id,
    )
    assert (await client.get(path)).status_code == 404
    result = await client.get(FIELDS, params={"label": "待核", "status": "all"})
    assert result.json() == {"rows": [], "more": False}
    assert (await client.get(FIELDS, params={"owner": "alice"})).status_code == 422


async def correct(world, subject="600519.SH"):
    origin = facts.observed_report(subject, 2, facts.date(2026, 3, 29))
    material, version, _ = await world.lib.deliver_public_with_receipt(
        "knowfeed",
        "cninfo",
        f"correction-{subject}",
        f"updated-{subject}.pdf",
        b"%PDF-1.7\nupdated",
        replace(facts.report(subject), disclosed_on=facts.date(2026, 3, 29)),
        origin=origin,
    )
    grant = await world.runs.issue_processing(
        "knowfeed", facts.incoming(material.id, version.version_no, origin, "table")
    )
    await world.runs.write_facts(
        "knowfeed", grant.id, facts.FACTS_VERSION, facts.statements(1600, 300, 1300)
    )


async def test_two_disclosures_compare_matching_period_not_prior_year(
    editor, world, db
):
    client, actor = editor
    actor.roles = ("knowbase.intake",)
    item, _, _ = await world.publish("600519.SH", 1500, 300, 1300)
    await correct(world)
    query = dict(status="mapped", period="2025-12-31", label="营业收入")
    [latest] = (await client.get(FIELDS, params=query)).json()["rows"]
    assert latest["version"] == 2 and latest["raw"]["value"] == "1600.000000"
    detail = (await client.get(FIELDS + "/" + latest["raw"]["id"])).json()
    [old] = detail["other_sources"]
    assert old["version"] == 1 and old["results"][0]["value"] == "15000000.000000"
    [first] = (
        await client.get(
            FIELDS, params=query | dict(material=item.id, version=1, edition=1)
        )
    ).json()["rows"]
    assert old == first
    assert detail["operands"] == [latest["raw"]]
    await sql(
        db,
        """UPDATE approved_reading SET current=false
        WHERE version_id IN (SELECT id FROM user_data_version WHERE version_no=1)""",
    )
    # The original stays traceable. A default comparison cannot silently
    # present an unresolved reading as an independently confirmed disclosure.
    assert (await client.get(FIELDS + "/" + first["raw"]["id"])).json()[
        "field"
    ] == first
    detail = (await client.get(FIELDS + "/" + latest["raw"]["id"])).json()
    assert detail["other_sources"] == []
