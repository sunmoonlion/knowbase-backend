"""Only a verified, exactly identified printed value can become a standard fact."""

import asyncio
import json
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from intake_support import place_file
from reading_support import choose, historical_revision
from sqlalchemy.exc import DBAPIError
from test_drop_legacy_data_db import _run
from test_durable_delivery_db import ROOT, sql
from test_durable_delivery_db import db as db
from test_user_facts_db import ALICE, refused, report, statements
from test_user_facts_db import world as world

from app.domain.processing_order import FACTS_VERSION
from app.domain.statement_mapping import (
    ACCOUNTS,
    LINES,
    NOTES,
    RULE,
    locations,
    standardize,
)
from app.domain.user_data import UserDataError
from app.domain.user_facts import RawFact


def test_every_approved_mapping_is_in_the_pinned_provider_chart():
    path = ROOT.parents[1] / "contracts/data-request/v1/chart-of-accounts.json"
    assert set(locations().values()) == set(LINES) | set(NOTES)
    assert {c.code for c in ACCOUNTS.concepts} >= set(locations().values())
    if path.exists():
        assert json.loads(path.read_text()) == ACCOUNTS.raw


def test_scopes_units_missing_and_zero_are_distinct():
    doc = report("600519.SH")
    row = statements(90_000, 300, 0)[0]
    for kw, expected in (
        ({"value": None}, "source"),
        ({"currency": "USD"}, "currency"),
        ({"unit_source": "above_title"}, "unit"),
        ({"unit_source": "conflict"}, "unit"),
        ({"unit_source": "conflict", "currency": "XXX", "unit": "待核"}, "unit"),
        ({"unit": "元/股"}, "unit"),
        ({"unit": "待核"}, "unit"),
        ({"label": "营业收"}, "unmapped"),
        ({"statement_label": "合并现金流量表"}, "unmapped"),
        ({"period_end": date(2023, 12, 31)}, "period"),
        ({"duration": "quarter"}, "period"),
        ({"consolidation": "parent"}, "scope"),
        ({"row_no": None}, "position"),
        ({"unit": "亿元", "value": Decimal("1E16")}, "range"),
    ):
        mapped = standardize([replace(row, **kw)], doc)
        assert mapped.issues == {0: expected} and not mapped.facts
    for number in (-90_000, 0, 90_000):
        [item] = standardize([replace(row, value=Decimal(number))], doc).facts
        assert (
            item.value == number * 10_000
            and item.rule == RULE
            and item.derived_from == (0,)
        )
    assert standardize([row], replace(doc, doc_type="order_form")).issues == {
        0: "scope"
    }
    full = replace(row, label="营业总收入")
    assert [f.code for f in standardize([full, row], doc).facts] == [
        "IS.TOTAL_REVENUE",
        "IS.REVENUE",
    ]
    duplicate = standardize([row, replace(row, row_no=9)], doc)
    assert not duplicate.facts and duplicate.issues == {0: "ambiguous", 1: "ambiguous"}
    [eps] = standardize(
        [replace(row, label="基本每股收益", unit="元/股", value=Decimal("1.25"))], doc
    ).facts
    assert (eps.code, eps.value) == ("IS.EPS_BASIC", Decimal("1.25"))


def test_source_parts_must_reproduce_label_and_amount_line():
    row = statements(1, 1, 1)[0]
    source = replace(row, label_parts=((88, 1, "营业"), (89, 3, "收入")))
    [fact] = standardize([source], report("600519.SH")).facts
    assert fact.code == "IS.REVENUE"
    for edited in (
        replace(source, label="营业总收入"),
        replace(source, page=3),
        replace(source, row_no=4),
    ):
        with pytest.raises(UserDataError, match="inconsistent printed label"):
            edited.checked()


async def approved(world):
    item, version = await place_file(
        world.db, world.lib, ALICE, "release.pdf", b"%PDF-1.7\nrelease"
    )
    choice = await choose(world.lib, ALICE, item.id, 1, "table")
    await world.lib.consent_processing(ALICE, item.id, 1, choice)
    [order] = await world.runs.pending_processing("knowfeed")
    return version, order


async def test_atomic_duplicate_and_changed_receipt(world, db):
    _, order = await approved(world)
    results = await asyncio.gather(
        *(world.runs.issue_processing("knowfeed", order) for _ in range(2)),
        return_exceptions=True,
    )
    [grant] = [r for r in results if not isinstance(r, BaseException)]
    [error] = [r for r in results if isinstance(r, UserDataError)]
    assert error.status == 409
    raw = statements(90_000, 1000, 50_000)

    async def settle(rows, problems=()):
        return await world.runs.write_facts(
            "knowfeed", grant.id, order.rule, rows, problems=problems
        )

    first, second = await asyncio.gather(settle(raw), settle(raw))
    assert first == second and first.rendition_no == 1
    await refused(
        settle([replace(raw[0], value=Decimal(0)), *raw[1:]]), 409, "processing_changed"
    )
    await refused(settle(raw, ("different",)), 409, "processing_changed")
    assert await sql(db, "select count(*) from user_data_run_grant") == 1
    assert await sql(db, "select count(*) from user_data_rendition") == 1
    assert await sql(db, "select count(*) from user_data_fact_raw") == 6
    assert await sql(db, "select count(*) from user_data_fact") == 6
    assert await sql(db, "select count(*) from data_case") == 1
    assert (
        await sql(
            db,
            "select value from user_data_fact where code='IS.REVENUE' "
            "order by period_end desc limit 1",
        )
        == 900_000_000
    )
    assert (
        await world.runs.processing_progress("knowfeed", order.operation)
    ).status == "ready"


async def test_lost_permission_after_derivation_cannot_write(world, db, monkeypatch):
    _, order = await approved(world)
    grant = await world.runs.issue_processing("knowfeed", order)
    save = world.runs.runs.add_fact_batch

    async def withdraw(*args, **kw):
        await world.lib.withdraw_processing(
            ALICE, order.material_id, 1, order.operation
        )
        return await save(*args, **kw)

    monkeypatch.setattr(world.runs.runs, "add_fact_batch", withdraw)
    await refused(
        world.runs.write_facts("knowfeed", grant.id, order.rule, statements(10, 9, 8)),
        403,
        "grant_inactive",
    )
    assert (
        await world.runs.processing_progress("knowfeed", order.operation)
    ).status == "withdrawn"
    assert not await world.runs.pending_processing("knowfeed")
    for table in (
        "user_data_rendition",
        "user_data_fact_raw",
        "user_data_fact",
        "data_case",
        "user_data_read",
    ):
        assert await sql(db, "select count(*) from " + table) == 0


async def test_stale_order_remains_unconfirmed_and_does_not_requeue(world, db):
    _, order = await approved(world)
    await sql(
        db,
        "UPDATE reading_attempt SET rule='previous' WHERE operation=:key",
        key=order.operation,
    )
    assert not await world.runs.pending_processing("knowfeed")
    progress = await world.runs.processing_progress("knowfeed", order.operation)
    assert progress.rule == "previous" and progress.status == "unconfirmed"
    assert await sql(db, "select count(*) from user_data_run_grant") == 0


async def test_migration_does_not_supply_missing_evidence_or_discard_new_rows(
    db, world
):
    item, version = await place_file(
        db, world.lib, ALICE, "prior.pdf", b"%PDF-1.7\nprior"
    )
    prior = await historical_revision(
        db, version, "table", RawFact("原始值", Decimal(0), "元")
    )
    migration = next((ROOT / "alembic/versions").glob("*_0054_source_rows.py"))

    async def migrate(action):
        async with db() as s, s.begin():
            await (await s.connection()).run_sync(_run, [migration], action)

    await migrate("downgrade")
    await migrate("upgrade")
    assert (
        await sql(
            db,
            "select count(*) from user_data_fact_raw "
            "where unit_source is null and value=0",
        )
        == 1
    )
    assert (
        await sql(
            db, "select sha256 from user_data_rendition where id=:key", key=prior.id
        )
        == prior.sha256
    )
    _, order = await approved(world)
    grant = await world.runs.issue_processing("knowfeed", order)
    receipt = await world.runs.write_facts(
        "knowfeed", grant.id, FACTS_VERSION, statements(750, 200, 500)
    )
    with pytest.raises(DBAPIError, match="cannot discard source or mapping evidence"):
        await migrate("downgrade")
    assert (
        await sql(
            db, "select sha256 from user_data_rendition where id=:key", key=receipt.id
        )
        == receipt.sha256
    )
