"""结构化财务数据（SDD 0047 第四节，第 2 步 2c）。

写回原样层与标准化层、恒等式质检、按运行查、跨全市场筛选排名、指标、出处到页。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest
from original_sample import report_origin
from reading_support import incoming
from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_public_originals_db import market_rule as market_rule
from test_public_originals_db import observed_report
from test_user_data import Clock, MemoryObjects

from app.application.services.user_library_service import UserLibraryService
from app.application.services.user_run_service import UserRunService
from app.domain.processing_order import FACTS_VERSION
from app.domain.public_access import PublicGate
from app.domain.user_data import Owner, UserDataError
from app.domain.user_facts import FactQuery, RawFact, StandardFact, check_batch
from app.domain.user_library import PUBLIC_OWNER, Description
from app.domain.user_runs import GrantRequestItem, InputPin
from app.infrastructure.repositories.user_library import SqlUserLibraryRepository
from app.infrastructure.repositories.user_runs import SqlUserRunRepository

ALICE = "alice"
BOB = "bob"
Y2025, Y2024 = date(2025, 12, 31), date(2024, 12, 31)


def report(subject: str) -> Description:
    return Description(
        subject=subject,
        doc_type="annual_report",
        period_start=date(2025, 1, 1),
        period_end=Y2025,
        disclosed_on=date(2026, 3, 28),
    )


def statements(revenue: int, cost: int, prior_revenue: int, *, assets=1000, ok=True):
    """一份年报抽出来的几行：利润表本期与上年同期（万元），资产负债表期末（万元）。"""
    raw = [
        RawFact(
            "营业收入",
            Decimal(revenue),
            "万元",
            period_end=Y2025,
            duration="year",
            consolidation="consolidated",
            statement_label="合并利润表",
            page=88,
        ),
        RawFact(
            "营业收入",
            Decimal(prior_revenue),
            "万元",
            period_end=Y2024,
            duration="year",
            consolidation="consolidated",
            statement_label="合并利润表",
            page=88,
        ),
        RawFact(
            "营业成本",
            Decimal(cost),
            "万元",
            period_end=Y2025,
            duration="year",
            consolidation="consolidated",
            statement_label="合并利润表",
            page=88,
        ),
        RawFact(
            "资产总计",
            Decimal(assets),
            "万元",
            period_end=Y2025,
            duration="instant",
            consolidation="consolidated",
            page=84,
            statement_label="合并资产负债表",
        ),
        RawFact(
            "负债合计",
            Decimal(400),
            "万元",
            period_end=Y2025,
            duration="instant",
            consolidation="consolidated",
            page=85,
            statement_label="合并资产负债表",
        ),
        RawFact(
            "所有者权益合计",
            Decimal(600 if ok else 500),
            "万元",
            period_end=Y2025,
            duration="instant",
            consolidation="consolidated",
            page=85,
            statement_label="合并资产负债表",
        ),
    ]
    return [replace(row, row_no=n + 1) for n, row in enumerate(raw)]


class World:
    def __init__(self, db, *, gate: PublicGate | None = None) -> None:
        self.db = db
        clock = Clock()
        objects = MemoryObjects()
        library = SqlUserLibraryRepository(lambda: db)
        self.lib = UserLibraryService(library, objects, prefix="p", clock=clock)
        self.runs = UserRunService(
            library,
            SqlUserRunRepository(lambda: db),
            objects,
            prefix="p",
            clock=clock,
            gate=gate,
        )

    async def publish(self, subject: str, revenue: int, cost: int, prior: int, **kw):
        material, version, _ = await self.lib.deliver_public_with_receipt(
            "knowfeed",
            "cninfo",
            f"ar-{subject}",
            f"{subject}-2025.pdf",
            b"%PDF-1.7\n" + subject.encode(),
            report(subject),
            origin=observed_report(subject),
        )
        grant = await self.runs.issue_processing(
            "knowfeed",
            incoming(material.id, version.version_no, report_origin(subject), "table"),
        )
        raw = statements(revenue, cost, prior, **kw)
        table = await self.runs.write_facts("knowfeed", grant.id, FACTS_VERSION, raw)
        return material, version, table


@pytest.fixture
def world(db) -> World:
    return World(db)


async def refused(work, status: int, code: str) -> None:
    with pytest.raises(UserDataError) as caught:
        await work
    assert (caught.value.status, caught.value.code) == (status, code)


async def test_facts_are_a_table_reading_with_quality_recorded(market_rule, world):
    material, version, table = await world.publish("600519.SH", 1500, 300, 1300)
    assert (table.kind, table.status, table.rendition_no) == ("table", "ready", 1)
    # The split equation passes. The separately reported total is missing.
    assert table.detail["quality_passed"] is None
    assert table.detail["quality"][0]["passed"] is True
    assert table.detail["quality"][1]["missing"] == ["BS.TOTAL_LIABILITIES_EQUITY"]
    assert {c["check"] for c in table.detail["quality"]} == {
        "assets_equal_liabilities_plus_equity",
        "assets_equal_liabilities_and_equity",
    }
    # 恒等式对不上：照实记，不改数
    _, _, broken = await world.publish("000858.SZ", 900, 400, 800, ok=False)
    assert broken.detail["quality_passed"] is False
    assert Decimal(broken.detail["quality"][0]["diff"]) == Decimal(1_000_000)

    rows = await world.runs.query_market(
        Owner(ALICE, "knowbench"),
        FactQuery(subjects=("600519.SH",), codes=("IS.REVENUE",)),
    )
    assert [(r.period_end, r.value, r.page, r.unit) for r in rows] == [
        (Y2025, Decimal("15000000.000000"), 88, "元"),
        (Y2024, Decimal("13000000.000000"), 88, "元"),
    ]
    assert (rows[0].material_id, rows[0].rendition_no) == (material.id, 1)
    raw = await world.runs.query_market(
        Owner(ALICE, "knowbench"),
        FactQuery(layer="raw", subjects=("600519.SH",), labels=("营业成本",)),
    )
    assert [(r.label, r.value, r.unit) for r in raw] == [
        ("营业成本", Decimal("300.000000"), "万元")
    ]


async def test_market_screening_ranking_and_metrics(market_rule, world):
    await world.publish("600519.SH", 1500, 300, 1300)
    await world.publish("000858.SZ", 900, 400, 800)
    await world.publish("000568.SZ", 400, 100, 350)
    ranked = await world.runs.query_market(
        Owner(ALICE, "knowbench"),
        FactQuery(codes=("IS.REVENUE",), period_from=Y2025, order="value_desc"),
    )
    assert [r.subject for r in ranked] == ["600519.SH", "000858.SZ", "000568.SZ"]
    screened = await world.runs.query_market(
        Owner(ALICE, "knowbench"),
        FactQuery(
            codes=("IS.REVENUE",), period_from=Y2025, value_min=Decimal(5_000_000)
        ),
    )
    assert sorted(r.subject for r in screened) == ["000858.SZ", "600519.SH"]
    margins = await world.runs.query_metric(
        "gross_margin", FactQuery(period_from=Y2025), owner=Owner(ALICE, "knowbench")
    )
    by_subject = {m.subject: m.value for m in margins}
    assert by_subject["600519.SH"] == Decimal("0.8")
    assert by_subject["000568.SZ"] == Decimal("0.75")
    leap = await world.runs.query_metric(
        "revenue_growth",
        FactQuery(period_from=date(2024, 2, 29)),
        owner=Owner(ALICE, "knowbench"),
    )
    assert any(row.period_end == Y2025 and row.value is not None for row in leap)
    growth = await world.runs.query_metric(
        "revenue_growth",
        FactQuery(subjects=("000858.SZ",), period_from=Y2025),
        owner=Owner(ALICE, "knowbench"),
    )
    assert [(g.period_end, g.value.quantize(Decimal("0.0001"))) for g in growth] == [
        (Y2025, Decimal("0.1250"))
    ]
    assert {i.period_end for i in growth[0].inputs} == {Y2025, Y2024}
    await refused(
        world.runs.query_market(
            Owner(ALICE, "knowbench"),
            FactQuery(codes=("IS.REVENUE", "IS.COST"), order="value_desc"),
        ),
        422,
        "order_invalid",
    )
    await refused(
        world.runs.query_market(
            Owner(ALICE, "knowbench"), FactQuery(codes=("IS.NOPE",))
        ),
        422,
        "code_invalid",
    )


async def test_roe_and_eps_respect_disclosure_date_and_pinned_reports(
    market_rule, world, monkeypatch
):
    stock = "600519.SH"
    pins = []
    for correction, profit in enumerate((20, 30)):
        day = date(2026, 3, 28 + correction)
        material, version, _ = await world.lib.deliver_public_with_receipt(
            "knowfeed",
            "cninfo",
            f"ar-{correction}",
            f"report-{correction}.pdf",
            b"%PDF-1.7\n" + str(correction).encode(),
            replace(report(stock), disclosed_on=day),
            origin=observed_report(stock, correction + 1, day),
        )
        grant = await world.runs.issue_processing(
            "knowfeed",
            incoming(
                material.id,
                version.version_no,
                report_origin(stock, correction + 1),
                "table",
            ),
        )
        raw = []
        for label, amount, unit, duration in [
            ("归母净利润", Decimal(profit), "元", "year"),
            ("归母权益", Decimal(100), "元", "instant"),
            ("基本每股收益", Decimal("1.25"), "元/股", "year"),
        ]:
            raw.append(
                RawFact(
                    label,
                    amount,
                    unit,
                    period_end=Y2025,
                    duration=duration,
                    consolidation="consolidated",
                    page=4,
                    row_no=len(raw) + 1,
                    statement_label="合并资产负债表"
                    if duration == "instant"
                    else "合并利润表",
                )
            )
        table = await world.runs.write_facts("knowfeed", grant.id, FACTS_VERSION, raw)
        pins.append(
            InputPin(
                material.id,
                version.version_no,
                version.sha256,
                rendition_kind="table",
                rendition_no=1,
                rendition_sha256=table.sha256,
            )
        )
    query = FactQuery(subjects=(stock,), period_from=Y2025, duration="year")
    assert pins[0].material_id == pins[1].material_id
    assert [p.version_no for p in pins] == [1, 2]
    for first, day in ((True, 28), (False, 29)):
        facts = await world.runs.query_market(
            Owner(ALICE, "knowbench"), query, first_release=first
        )
        assert {r.disclosed_on for r in facts} == {date(2026, 3, day)}
    for policy, expected in (("first", "0.20"), ("latest", "0.30")):
        result = await world.runs.query_metric(
            "roe_simple", query, owner=Owner(ALICE, "knowbench"), disclosure=policy
        )
        assert [(row.duration, row.value) for row in result] == [
            ("year", Decimal(expected))
        ]
    await world.runs.grant_by_user(
        ALICE,
        "knowbench",
        "delegation",
        "pinned-roe",
        [GrantRequestItem(pins[0], "public", PUBLIC_OWNER)],
    )
    pinned = await world.runs.query_metric(
        "roe_simple",
        query,
        executor_app="knowbench",
        reader="runner",
        beneficiary=ALICE,
        run_ref="pinned-roe",
        disclosure="latest",
    )
    assert [row.value for row in pinned] == [Decimal("0.20")]
    eps = replace(query, codes=("IS.EPS_BASIC",))
    for rows in [
        await world.runs.query_market(Owner(ALICE, "knowbench"), eps),
        await world.runs.query_facts("knowbench", "runner", ALICE, "pinned-roe", eps),
    ]:
        assert rows
        assert {(row.value, row.unit) for row in rows} == {(Decimal("1.25"), "元/股")}

    # A metric must not select the flow and the closing balance at two
    # different instants. Advance the isolated clock after the first lookup.
    prior = world.runs.runs.facts

    async def after_lookup(*args, **kwargs):
        rows = await prior(*args, **kwargs)
        world.runs.now.now += timedelta(hours=1)
        return rows

    monkeypatch.setattr(world.runs.runs, "facts", after_lookup)
    owner = Owner(ALICE, "knowbench")
    measured = await world.runs.query_metric("roe_simple", query, owner=owner)
    assert [row.value for row in measured] == [Decimal("0.20")]
    await refused(world.runs.query_market(owner, query), 409, "edition_unverified")
    reference = measured[0].inputs[0]
    cited = await world.runs.query_market(
        owner, FactQuery(ids=(reference.ref.split(":")[1],))
    )
    assert cited == [reference]


async def test_run_scope_reads_only_what_the_grant_pinned(world):
    maotai, v_maotai, table = await world.publish("600519.SH", 1500, 300, 1300)
    await world.publish("000858.SZ", 900, 400, 800)
    pin = InputPin(
        maotai.id,
        v_maotai.version_no,
        v_maotai.sha256,
        rendition_kind="table",
        rendition_no=1,
        rendition_sha256=table.sha256,
    )
    await world.runs.grant_by_user(
        ALICE,
        "knowbench",
        "delegation",
        "task-1",
        [GrantRequestItem(pin, "public", PUBLIC_OWNER)],
    )
    rows = await world.runs.query_facts(
        "knowbench", "runner", ALICE, "task-1", FactQuery(codes=("IS.REVENUE",))
    )
    assert {r.subject for r in rows} == {"600519.SH"}
    assert (
        await world.runs.query_facts(
            "knowbench", "runner", BOB, "task-1", FactQuery(codes=("IS.REVENUE",))
        )
        == []
    )
    margin = await world.runs.query_metric(
        "gross_margin",
        FactQuery(),
        executor_app="knowbench",
        reader="runner",
        beneficiary=ALICE,
        run_ref="task-1",
    )
    assert [m.value for m in margin if m.period_end == Y2025] == [Decimal("0.8")]


async def test_market_queries_follow_the_switch(market_rule, db):
    closed = World(db, gate=PublicGate(enabled=False))
    await refused(
        closed.runs.query_market(
            Owner(ALICE, "knowbench"), FactQuery(codes=("IS.REVENUE",))
        ),
        403,
        "public_access_closed",
    )
    await refused(
        closed.runs.query_metric(
            "gross_margin", FactQuery(), owner=Owner(ALICE, "knowbench")
        ),
        403,
        "public_access_closed",
    )


async def test_market_queries_need_the_qualification_when_required(market_rule, db):
    """跨全市场的筛选、排名是资格问题（决定 ⑪）：要资格时只认登记的用户。"""
    world = World(
        db, gate=PublicGate(qualification="listed", qualified=frozenset({ALICE}))
    )
    await world.publish("600519.SH", 1500, 300, 1300)
    assert await world.runs.query_market(
        Owner(ALICE, "knowbench"), FactQuery(codes=("IS.REVENUE",))
    )
    await refused(
        world.runs.query_market(
            Owner(BOB, "knowbench"), FactQuery(codes=("IS.REVENUE",))
        ),
        403,
        "qualification_required",
    )
    await refused(
        world.runs.query_metric(
            "gross_margin", FactQuery(), owner=Owner(BOB, "knowbench")
        ),
        403,
        "qualification_required",
    )


async def test_bad_batches_are_refused(world):
    material, version, _ = await world.lib.deliver_public_with_receipt(
        "knowfeed",
        "cninfo",
        "ar-x",
        "x.pdf",
        b"%PDF-1.7\nreport",
        report("600519.SH"),
        origin=report_origin(),
    )
    grant = await world.runs.issue_processing(
        "knowfeed", incoming(material.id, version.version_no, report_origin(), "table")
    )
    raw = statements(1, 1, 1)
    await refused(
        world.runs.write_facts("knowbench", grant.id, FACTS_VERSION, raw),
        403,
        "service_scope_denied",
    )
    await refused(
        world.runs.write_facts(
            "knowfeed", grant.id, FACTS_VERSION, [replace(raw[0], unit="")]
        ),
        422,
        "unit_invalid",
    )
    await refused(
        world.runs.write_facts("knowfeed", grant.id, FACTS_VERSION, []),
        422,
        "facts_invalid",
    )
    await refused(
        world.runs.write_facts("knowfeed", grant.id, "periodic-statements-4", raw),
        403,
        "outside_consent",
    )
    saved = await world.runs.write_facts(
        "knowfeed", grant.id, FACTS_VERSION, [replace(raw[0], unit="美元")]
    )
    assert saved.detail["standard_rows"] == 0 and saved.detail["mapping_issues"] == {
        "unit": 1
    }


def test_derived_facts_must_name_real_codes_unique_keys_and_in_range_rows():
    raw = statements(1, 1, 1)
    valid = StandardFact(
        "IS.REVENUE", Decimal(1), Y2025, "year", "consolidated", (0,), "r"
    )
    for standard, code in (
        ([replace(valid, code="IS.NOPE")], "code_invalid"),
        ([replace(valid, derived_from=(99,))], "derived_from_invalid"),
        ([valid, valid], "facts_duplicate"),
    ):
        with pytest.raises(UserDataError) as caught:
            check_batch(raw, standard)
        assert (caught.value.status, caught.value.code) == (422, code)
