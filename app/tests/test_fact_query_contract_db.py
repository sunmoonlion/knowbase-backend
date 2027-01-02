"""Synthetic financial disclosures through KnowBase's ordinary query handlers."""

from decimal import Decimal

from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_edition_selection_db import publish
from test_public_originals_db import market_rule as market_rule
from test_public_originals_db import open_world as open_world
from test_user_data import CSV
from test_user_facts_db import ALICE, Y2025, refused
from test_user_facts_db import db as db
from test_user_facts_db import world as world

from app.domain.user_data import Owner
from app.domain.user_facts import FactQuery
from app.interfaces.endpoints.user_fact_routes import (
    chart,
    market_facts,
    market_metrics,
)
from app.interfaces.schemas.user_facts import FactQueryIn, MetricQueryIn

owner = Owner(ALICE, "knowbench")


async def test_chart_preserves_unmapped_element_reason():
    payload = (await chart(owner)).model_dump()
    item = next(row for row in payload["items"] if row["code"] == "IS.RND")
    assert payload.get("cas_taxonomy") and item.get("cas_note")


async def test_fact_result_can_identify_exact_row_again(market_rule, world):
    await world.publish("600519.SH", 1500, 300, 1300)
    rows = await market_facts(FactQueryIn(codes=["IS.REVENUE"]), owner, world.runs)
    assert all(row.model_dump().get("ref") for row in rows) and rows


async def test_standard_label_filter_does_not_return_unrelated_rows(market_rule, world):
    await world.publish("600519.SH", 1500, 300, 1300)
    rows = await market_facts(FactQueryIn(labels=["营业收入"]), owner, world.runs)
    assert rows and all(row.label == "营业收入" for row in rows)


async def test_metric_filter_respects_requested_minimum(market_rule, world):
    await world.publish("600519.SH", 1500, 300, 1300)
    rows = await market_metrics(
        MetricQueryIn(
            metric="gross_margin", period_from=Y2025, value_min=Decimal("0.95")
        ),
        owner,
        world.runs,
    )
    assert rows == []
    included = await market_metrics(
        MetricQueryIn(
            metric="gross_margin", period_from=Y2025, value_min=Decimal("0.8")
        ),
        owner,
        world.runs,
    )
    assert [row.value for row in included] == [Decimal("0.8")]


async def test_unverified_public_tables_cannot_be_ranked_or_used_for_a_metric(
    world, editor, db, registry
):
    await world.publish("600519.SH", 1500, 300, 1300)
    query = FactQuery(codes=("IS.REVENUE",), order="value_desc")
    await refused(
        world.runs.query_market(owner, query),
        409,
        "edition_unverified",
    )
    await refused(
        world.runs.query_metric("gross_margin", query, owner=owner),
        409,
        "edition_unverified",
    )
    await publish(editor, db)
    results = await world.runs.query_market(owner, query)
    assert {row.subject for row in results} == {"600519.SH"}
    assert {row.version_no for row in results} == {1}
    for app in ("knowlab", "knowfeed", "knowmart"):
        await refused(
            world.runs.query_market(Owner(ALICE, app), query),
            409,
            "edition_unverified",
        )


async def test_old_personal_reference_does_not_hide_public_correction(
    db, open_world, editor, registry
):
    available = open_world
    await available.deliver(references=[(ALICE, "old-reference")])
    _, corrected, _ = await available.deliver(content=CSV + b"9,9\n", revision=2)
    for owner_id in (ALICE, "bob"):
        pending = (await available.resolve(owner_id)).items[0]
        assert pending.status == "unverified" and pending.reason == "rule_missing"
        assert not pending.chosen
    await publish(editor, db)
    with_reference = (await available.resolve(ALICE)).items[0]
    without_reference = (await available.resolve("bob")).items[0]
    assert without_reference.chosen[0].finding.state == "satisfied"
    assert without_reference.chosen[0].version_no == corrected.version_no
    assert corrected.version_no in {
        c.version_no for c in with_reference.chosen + with_reference.candidates
    }


async def test_proved_correction_without_table_is_not_an_empty_market(
    world, market_rule
):
    from dataclasses import replace
    from datetime import date

    from test_public_originals_db import observed_report
    from test_user_facts_db import report

    issuer = "600519.SH"
    await world.publish(issuer, 1500, 300, 1300)
    date_of_change = date(2026, 3, 29)
    await world.lib.deliver_public_with_receipt(
        "knowfeed",
        "cninfo",
        "changed",
        "changed.pdf",
        b"%PDF-1.7\nrevised",
        replace(report(issuer), disclosed_on=date_of_change),
        origin=observed_report(issuer, 2, date_of_change),
    )
    query = FactQuery(codes=("IS.REVENUE",))
    original = await world.runs.query_market(owner, query, first_release=True)
    assert {row.version_no for row in original} == {1}
    await refused(world.runs.query_market(owner, query), 409, "reading_pending")
    await refused(
        world.runs.query_metric(
            "gross_margin", query, owner=owner, disclosure="latest"
        ),
        409,
        "reading_pending",
    )
