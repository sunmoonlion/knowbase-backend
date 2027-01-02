"""按描述查、解析、确认、偏好（数据第四版，SDD 0043 第三节，块 2）。

展开规则是纯函数，单测；其余走真数据库。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, timedelta

import pytest
from display_support import set_display
from disposal_support import restrict
from intake_support import place_file
from original_sample import report_origin
from reading_support import choose, claim
from test_durable_delivery_db import db as db
from test_user_data import CSV, Clock, MemoryObjects

from app.application.services.call_rate import RateLimiter
from app.application.services.user_library_service import UserLibraryService
from app.application.services.user_resolution_service import UserResolutionService
from app.application.services.user_run_service import UserRunService
from app.domain.user_data import UserDataError
from app.domain.user_library import Description
from app.domain.user_resolution import (
    CONTRACT_VERSION,
    DescriptionKey,
    NeedSpec,
    PeriodRule,
    TaskParams,
    expand,
    key_id,
)
from app.infrastructure.repositories.user_library import SqlUserLibraryRepository
from app.infrastructure.repositories.user_resolution import (
    SqlUserResolutionRepository,
)
from app.infrastructure.repositories.user_runs import SqlUserRunRepository

ALICE = "alice"
BOB = "bob"
MAOTAI = "600519.SH"
TASK_DAY = date(2027, 3, 15)


def annual(count=3, **kw) -> NeedSpec:
    return NeedSpec(
        key="annual",
        name="年报",
        doc_type="annual_report",
        period=PeriodRule("latest", count=count, disclosed_by_task_date=True),
        formats=("csv", "pdf"),
        **{"subject": MAOTAI, **kw},
    )


PARAMS = TaskParams(task_date=TASK_DAY)


def test_latest_periods_hold_back_the_one_not_yet_due():
    """2027-03-15 要最近 2 年、截至任务日期已披露：2026 年报法定 4-30 前披露，
    先标 tentative，另展开 2025、2024 两期备着。"""
    wanted = expand(annual(count=2), PARAMS)
    assert [(w.key.period_end, w.tentative) for w in wanted] == [
        (date(2026, 12, 31), True),
        (date(2025, 12, 31), False),
        (date(2024, 12, 31), False),
    ]
    assert isinstance(wanted[1].key, DescriptionKey)
    assert wanted[1].key.period_start == date(2025, 1, 1)
    plain = expand(
        NeedSpec(
            **{**annual(count=2).__dict__, "period": PeriodRule("latest", count=2)}
        ),
        PARAMS,
    )
    assert [w.key.period_end.year if w.key.period_end else None for w in plain] == [
        2026,
        2025,
    ]
    half = NeedSpec(
        key="half",
        name="半年报",
        doc_type="semiannual_report",
        period=PeriodRule("fixed", date(2024, 1, 1), date(2026, 12, 31)),
        formats=("pdf",),
    )
    assert [w.key.period_end for w in expand(half, PARAMS)] == [
        date(2026, 6, 30),
        date(2025, 6, 30),
        date(2024, 6, 30),
    ]


def test_tables_are_for_tabular_data_only():
    with pytest.raises(UserDataError) as caught:
        annual(tables=((None, ("营业收入",)),)).checked()
    assert caught.value.code == "tables_invalid"
    ok = NeedSpec(
        **{
            **annual().__dict__,
            "formats": ("excel",),
            "tables": (("利润表", ("营业收入",)),),
        }
    ).checked()
    assert ok.as_dict()["tables"] == [{"sheet": "利润表", "columns": ["营业收入"]}]


class World:
    def __init__(self, db) -> None:
        self.db = db
        self.clock = Clock()
        self.clock.now = self.clock.now.replace(year=2027, month=3, day=15)
        objects = MemoryObjects()
        library = SqlUserLibraryRepository(lambda: db)
        runs = SqlUserRunRepository(lambda: db)
        self.lib = UserLibraryService(
            library, objects, prefix="user-data", clock=self.clock
        )
        self.runs = UserRunService(
            library, runs, objects, prefix="user-data", clock=self.clock
        )
        self.resolver = UserResolutionService(
            SqlUserResolutionRepository(lambda: db),
            library,
            runs,
            clock=self.clock,
            limiter=RateLimiter(1000),
        )

    async def report(
        self, subject, year, *, show=True, disclosed=None, name=None, origin_csv=CSV
    ):
        material, version = await place_file(
            self.db,
            self.lib,
            subject,
            name or f"maotai-{year}.csv",
            origin_csv + str(year).encode(),
            description=Description(
                subject=MAOTAI,
                doc_type="annual_report",
                period_start=date(year, 1, 1),
                period_end=date(year, 12, 31),
                disclosed_on=disclosed or date(year + 1, 4, 1),
            ),
            confirm=True,
        )
        if show:
            await set_display(self.lib, subject, material.id, "knowbench")
        return material, version

    async def resolve(self, needs, params=PARAMS, consumer="expert:fa-1@2"):
        return await self.resolver.resolve(
            ALICE, "knowbench", consumer, CONTRACT_VERSION, needs, params
        )


@pytest.fixture
def world(db) -> World:
    return World(db)


async def refused(work, status: int, code: str) -> None:
    with pytest.raises(UserDataError) as caught:
        await work
    assert (caught.value.status, caught.value.code) == (status, code)


def statuses(resolution):
    return [(i.key.period_end.year, i.status) for i in resolution.items]


async def test_resolve_marks_each_period(world):
    y2025, _ = await world.report(ALICE, 2025)
    await world.report(ALICE, 2024, show=False)
    first = await world.resolve([annual()])
    # 2026 还没到截止、他也没有：不列；2025 已定；2024 没放开；2023 待确认
    assert statuses(first) == [
        (2025, "resolved"),
        (2024, "not_shown"),
        (2023, "to_confirm"),
    ]
    assert first.items[0].chosen[0].material_id == y2025.id
    assert first.revision == 1

    # 2026 年报 3-10 就披露了、他也有：用它，去掉最老的一期
    await world.report(ALICE, 2026, disclosed=date(2027, 3, 10))
    second = await world.resolve([annual()])
    assert statuses(second) == [
        (2026, "resolved"),
        (2025, "resolved"),
        (2024, "not_shown"),
    ]
    # 披露在任务日期之后的不算
    late = await world.resolve([annual()], TaskParams(task_date=date(2027, 3, 5)))
    assert statuses(late)[0] == (2025, "resolved")


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        ((), ("to_confirm", None)),
        (("collected",), ("to_confirm", None)),
        (("upload",), ("not_collectable", "source_restricted")),
        (("output",), ("not_collectable", "source_restricted")),
    ],
)
async def test_type_does_not_decide_supply(world, sources, expected):
    table = NeedSpec(
        key="ledger",
        name="内部台账",
        doc_type="other_table",
        period=PeriodRule("none"),
        formats=("csv",),
        subject=MAOTAI,
        sources=sources,
    )
    result = await world.resolve([table])
    assert [(i.status, i.reason) for i in result.items] == [expected]


async def test_disabled_material_cannot_be_used(world):
    material, _ = await world.report(ALICE, 2025)
    await restrict(world.db, world.lib, material.id)
    result = await world.resolve([annual(count=1)])
    assert [(i.status, i.reason) for i in result.items] == [("unusable", "disabled")]


async def test_several_candidates_need_a_choice_priority_or_preference(world):
    old, _ = await world.report(ALICE, 2025, disclosed=date(2026, 3, 1), name="a.csv")
    new, _ = await world.report(
        ALICE, 2025, disclosed=date(2026, 3, 20), name="b.csv", origin_csv=CSV + b"x"
    )
    result = await world.resolve([annual(count=1)])
    assert result.items[0].status == "ambiguous"
    assert {c.material_id for c in result.items[0].candidates} == {old.id, new.id}
    newest = await world.resolve([annual(count=1, priority="newest")])
    assert newest.items[0].chosen[0].material_id == new.id
    await world.resolver.record_preference(
        ALICE, "expert:fa-1@2", result.items[0].key, [old.id]
    )
    preferred = await world.resolve([annual(count=1)])
    assert (preferred.items[0].status, preferred.items[0].reason) == (
        "resolved",
        "preference",
    )
    assert preferred.items[0].chosen[0].material_id == old.id
    # 偏好只认同一个使用者
    other = await world.resolve([annual(count=1)], consumer="expert:fa-2@1")
    assert other.items[0].status == "ambiguous"
    prefs = await world.resolver.preferences(ALICE, "expert:fa-1@2")
    assert [(p.key_id, p.material_ids) for p in prefs] == [
        (key_id(result.items[0].key), (old.id,))
    ]


async def test_a_request_without_a_subject_looks_across_subjects(world):
    """不限主体的（decisions ⑭）：不按主体筛；找不到交不了 knowfeed。"""
    y2025, _ = await world.report(ALICE, 2025)
    anyone = annual(count=1, subject=None)
    result = await world.resolve([anyone])
    assert result.items[0].key.subject is None
    assert [c.material_id for c in result.items[0].chosen] == [y2025.id]
    policy = NeedSpec(
        key="rules",
        name="业务规则",
        doc_type="business_rule",
        period=PeriodRule("recent", months=12),
        formats=("pdf",),
    )
    missing = await world.resolve([policy])
    assert [(i.status, i.reason) for i in missing.items] == [
        ("not_collectable", "no_subject")
    ]


async def test_an_empty_list_first_then_step_zero_adds_to_it(world):
    """请专家时先建空清单，第 0 步提出的出新修订（decisions ⑭）。"""
    await world.report(ALICE, 2025)
    empty = await world.resolve([])
    assert (empty.revision, empty.items) == (1, ())
    added = await world.resolver.add_needs(
        ALICE, "knowbench", empty.id, [annual(count=1)]
    )
    assert added.revision == 2
    assert [i.status for i in added.items] == ["resolved"]
    await refused(
        world.resolver.add_needs(ALICE, "knowbench", empty.id, []),
        422,
        "needs_invalid",
    )


async def test_the_user_revises_the_list_before_confirming(world):
    """用户确认前改了（换主体、加一样）：整份换掉重新解析，出新修订。"""
    await world.report(ALICE, 2025)
    first = await world.resolve([annual(count=1)])
    other = annual(count=1, subject="000858.SZ")
    extra = NeedSpec(
        key="half",
        name="半年报",
        doc_type="semiannual_report",
        period=PeriodRule("latest", count=1),
        formats=("pdf",),
        subject=MAOTAI,
    )
    revised = await world.resolver.revise_needs(
        ALICE, "knowbench", first.id, [other, extra]
    )
    assert (revised.id, revised.revision) == (first.id, 2)
    assert [(i.need_key, i.key.subject, i.status) for i in revised.items] == [
        ("annual", "000858.SZ", "to_confirm"),
        ("half", MAOTAI, "to_confirm"),
    ]
    await refused(
        world.resolver.revise_needs(BOB, "knowbench", first.id, [other]),
        404,
        "resolution_not_found",
    )


async def test_reading_must_be_ready(world):
    from test_durable_delivery_db import sql

    need = annual(count=1, reading="text")
    absent = await world.resolve([need])
    assert absent.items[0].status == "to_confirm"

    async def confirm(snapshot):
        return await world.resolver.confirm(
            ALICE,
            "knowbench",
            "description",
            [{"key": snapshot.items[0].key.as_dict(), "need_key": need.key}],
            {},
            resolution_id=snapshot.id,
            revision=snapshot.revision,
        )

    prior, branches = await confirm(absent)
    assert branches == [{"item_id": "c1", "branch": "supply"}]
    material, version = await world.report(ALICE, 2025)
    await refused(confirm(absent), 409, "resolution_changed")
    result = await world.resolve([need])
    personal = await world.resolve(
        [annual(count=1, reading="text", sources=("upload",))]
    )
    for listing in (result, personal):
        assert not listing.uploads()
        (item,) = listing.items
        assert (item.status, item.reason) == ("awaiting_reading", "reading_missing")
        assert not item.chosen and [c.material_id for c in item.candidates] == [
            material.id
        ]
        await refused(confirm(listing), 403, "outside_resolution")
    # An existing confirmation for a true absence is not evidence of processing.
    assert prior.valid(world.clock.now)
    again = await world.resolve([need])
    assert again.items[0].status == "awaiting_reading"
    table = await world.resolve([annual(count=1, reading="table")])
    assert table.items[0].status == "awaiting_reading"
    detail = await world.resolver.review.detail(ALICE, table.id, 1, 0, world.clock())
    assert detail.editions[0].progress.state == "unsupported"
    assert await sql(world.db, "select count(*) from reading_attempt") == 0
    assert await sql(world.db, "select count(*) from user_data_confirmation") == 1
    await world.lib.consent_processing(
        ALICE, material.id, 1, await choose(world.lib, ALICE, material.id, 1, "text")
    )
    grant = await claim(world.runs, material.id)
    await world.runs.write_rendition("knowfeed", grant.id, "text", "text-1", b"text")
    result = await world.resolve([need])
    chosen = result.items[0].chosen[0]
    assert (result.items[0].status, chosen.rendition_kind, chosen.rendition_no) == (
        "resolved",
        "text",
        1,
    )


async def test_confirmation_is_authorization_not_proof_of_running_collection(world):
    await world.report(ALICE, 2025)
    result = await world.resolve([annual(count=3)])
    waiting = next(i for i in result.items if i.status == "to_confirm")
    resolved = next(i for i in result.items if i.status == "resolved")
    await refused(
        world.resolver.confirm(
            ALICE,
            "knowbench",
            "description",
            [{"key": resolved.key.as_dict(), "need_key": "annual"}],
            {},
            resolution_id=result.id,
            revision=result.revision,
        ),
        403,
        "outside_resolution",
    )
    confirmation, branches = await world.resolver.confirm(
        ALICE,
        "knowbench",
        "description",
        [{"key": waiting.key.as_dict(), "need_key": "annual"}],
        {"prematch": [{"item": "c1", "channel": "cninfo", "eta_hours": 2}]},
        task_ref="task-1",
        resolution_id=result.id,
        revision=result.revision,
    )
    assert branches == [{"item_id": "c1", "branch": "supply"}]
    assert confirmation.expires_at - confirmation.created_at == timedelta(days=7)
    assert confirmation.needs[0]["key"] == "annual"
    again = await world.resolve([annual(count=3)])
    assert [i.status for i in again.items if i.key == waiting.key] == ["to_confirm"]

    checked = await world.resolver.check_confirmation(
        "knowfeed", confirmation.id, ALICE
    )
    assert checked.items[0]["key"] == waiting.key.as_dict()
    await refused(
        world.resolver.check_confirmation("knowfeed", confirmation.id, BOB),
        404,
        "confirmation_not_found",
    )
    await refused(
        world.resolver.check_confirmation("knowbench", confirmation.id, ALICE),
        403,
        "service_scope_denied",
    )
    world.clock.now += timedelta(days=8)
    await refused(
        world.resolver.check_confirmation("knowfeed", confirmation.id, ALICE),
        403,
        "confirmation_expired",
    )


async def test_confirm_without_a_resolution_urls_and_ready_branch(world):
    await world.report(ALICE, 2025)
    have = DescriptionKey(MAOTAI, "annual_report", date(2025, 1, 1), date(2025, 12, 31))
    lack = DescriptionKey(MAOTAI, "annual_report", date(2022, 1, 1), date(2022, 12, 31))
    _, branches = await world.resolver.confirm(
        ALICE,
        "knowbench",
        "description",
        [{"key": have.as_dict()}, {"key": lack.as_dict()}],
        {},
    )
    assert [b["branch"] for b in branches] == ["ready", "supply"]
    url, _ = await world.resolver.confirm(
        ALICE, "knowlab", "url", [{"url": "https://www.pbc.gov.cn/a.html"}], {}
    )
    assert url.items[0]["url"] == "https://www.pbc.gov.cn/a.html"
    await refused(
        world.resolver.confirm(ALICE, "knowlab", "url", [{"url": "ftp://x"}], {}),
        422,
        "url_invalid",
    )
    await refused(
        world.resolver.confirm(ALICE, "knowmart", "url", [{"url": "https://a"}], {}),
        422,
        "app_invalid",
    )


async def test_new_needs_make_a_revision_and_keep_the_rest(world):
    await world.report(ALICE, 2025)
    first = await world.resolve([annual(count=1)])
    policy = NeedSpec(
        key="policy",
        name="法律",
        subject=MAOTAI,
        doc_type="law",
        period=PeriodRule("none"),
        formats=("pdf",),
        required=False,
    )
    await refused(
        world.resolver.add_needs(ALICE, "knowbench", first.id, [annual(count=1)]),
        422,
        "need_key_taken",
    )
    second = await world.resolver.add_needs(ALICE, "knowbench", first.id, [policy])
    assert (second.id, second.revision) == (first.id, 2)
    assert second.items[0] == first.items[0]
    assert (second.items[1].need_key, second.items[1].status) == (
        "policy",
        "to_confirm",
    )
    old = await world.resolver.get_resolution(ALICE, "knowbench", first.id, 1)
    assert len(old.items) == 1
    await refused(
        world.resolver.get_resolution(BOB, "knowbench", first.id, None),
        404,
        "resolution_not_found",
    )


@pytest.mark.parametrize("operation", ["append", "replace", "refresh"])
async def test_stale_resolution_cannot_erase_a_concurrent_append(
    world, monkeypatch, operation
):
    first = await world.resolve([annual(count=1)])
    # Make refresh produce a changed result instead of returning the old snapshot.
    await world.report(ALICE, 2025)
    original = world.resolver._resolve_needs
    ready, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        result = await original(*args, **kwargs)
        ready.set()
        await release.wait()
        return result

    extra = NeedSpec(
        key="extra",
        name="额外资料",
        doc_type="law",
        period=PeriodRule("none"),
        formats=("pdf",),
        required=False,
    )
    monkeypatch.setattr(world.resolver, "_resolve_needs", delayed)
    if operation == "append":
        pending = world.resolver.add_needs(ALICE, "knowbench", first.id, [extra])
    elif operation == "replace":
        pending = world.resolver.revise_needs(ALICE, "knowbench", first.id, [extra])
    else:
        pending = world.resolver.refresh_for_run("knowbench", ALICE, first.id)
    slow = asyncio.create_task(pending)
    try:
        await asyncio.wait_for(ready.wait(), 5)
        monkeypatch.setattr(world.resolver, "_resolve_needs", original)
        winner = await world.resolver.add_needs(
            ALICE, "knowbench", first.id, [replace(extra, key="winner")]
        )
        release.set()
        with pytest.raises(UserDataError) as caught:
            await asyncio.wait_for(slow, 5)
        assert (caught.value.status, caught.value.code) == (409, "resolution_changed")
        current = await world.resolver.get_resolution(
            ALICE, "knowbench", first.id, None
        )
        assert current == winner
        assert current.revision == first.revision + 1
        assert {n.key for n in current.needs} == {"annual", "winner"}
        # An explicit retry recomputes from the winner, retaining both additions.
        if operation == "append":
            retry = await world.resolver.add_needs(
                ALICE, "knowbench", first.id, [extra]
            )
            assert {n.key for n in retry.needs} == {"annual", "winner", "extra"}
            assert retry.revision == winner.revision + 1
    finally:
        release.set()
        if not slow.done():
            slow.cancel()
        await asyncio.gather(slow, return_exceptions=True)


async def test_lookup_answers_in_or_out_and_is_rate_limited(world):
    key = DescriptionKey(MAOTAI, "annual_report", date(2025, 1, 1), date(2025, 12, 31))
    assert await world.resolver.lookup(ALICE, "knowbench", key) == ("absent", None)
    material, _ = await world.report(ALICE, 2025, show=False)
    assert await world.resolver.lookup(ALICE, "knowbench", key) == ("held", "own")
    await set_display(world.lib, ALICE, material.id, "knowbench")
    assert await world.resolver.lookup(ALICE, "knowbench", key) == ("shown", "own")
    assert await world.resolver.lookup(BOB, "knowbench", key) == ("absent", None)
    world.resolver.limiter = RateLimiter(1)
    await world.resolver.lookup(ALICE, "knowbench", key)
    await refused(
        world.resolver.lookup(ALICE, "knowbench", key), 429, "too_many_lookups"
    )
    await refused(
        world.resolver.lookup(
            BOB, "knowbench", DescriptionKey("茅台", "annual_report")
        ),
        422,
        "subject_invalid",
    )


async def test_the_runtime_adds_needs_but_cannot_confirm(world):
    """0048 第五节 `request_data`：执行的应用替运行中的专家提新需求，只出修订。"""
    await world.report(ALICE, 2025)
    first = await world.resolve([annual(count=1)])
    extra = NeedSpec(
        **{
            **annual(count=1).__dict__,
            "key": "older",
            "period": PeriodRule("fixed", date(2022, 1, 1), date(2022, 12, 31)),
        }
    )
    await refused(
        world.resolver.add_needs_for_run("knowlab", ALICE, first.id, [extra]),
        404,
        "resolution_not_found",
    )
    second = await world.resolver.add_needs_for_run(
        "knowbench", ALICE, first.id, [extra]
    )
    assert second.revision == 2
    assert [(i.need_key, i.status) for i in second.items] == [
        ("annual", "resolved"),
        ("older", "to_confirm"),
    ]


async def test_data_arrives_refresh_then_grant_by_the_confirmation(world):
    """所有者 10-27 定：等数据的委托数据齐了自动接着跑——执行的应用重解析清单，
    凭本人那次确认续签；签进去的只能是清单里的候选。"""
    from app.domain.user_runs import GrantBasis, GrantRequestItem, InputPin

    have, have_version = await world.report(ALICE, 2025)
    first = await world.resolve([annual(count=2)])
    lacking = next(i for i in first.items if i.status == "to_confirm")
    confirmation, _ = await world.resolver.confirm(
        ALICE,
        "knowbench",
        "description",
        [{"key": lacking.key.as_dict(), "need_key": "annual"}],
        {},
        task_ref="knowbench:k-1",
        resolution_id=first.id,
        revision=first.revision,
    )
    # 确认不是作业进度：消费方按自己的 demand 等待；未到的数据仍待确认。
    waiting = await world.resolver.refresh_for_run("knowbench", ALICE, first.id)
    assert [i.status for i in waiting.items] == ["resolved", "to_confirm"]
    same = await world.resolver.refresh_for_run("knowbench", ALICE, first.id)
    assert same.revision == waiting.revision == first.revision
    await refused(
        world.resolver.refresh_for_run("knowmart", ALICE, first.id),
        403,
        "service_scope_denied",
    )
    await refused(
        world.resolver.refresh_for_run("knowbench", BOB, first.id),
        404,
        "resolution_not_found",
    )
    # 到了（这里用他自己上传代替 knowfeed 交付）：缺的那期定了，已定的原样
    year = lacking.key.period_end.year
    got, got_version = await world.report(ALICE, year)
    fresh = await world.resolver.refresh_for_run("knowbench", ALICE, first.id)
    assert fresh.revision == waiting.revision + 1
    assert [i.status for i in fresh.items] == ["resolved", "resolved"]
    assert fresh.items[0] == first.items[0]

    async def check(**kw):
        args = {
            "caller": "knowbench",
            "subject": ALICE,
            "confirmation_id": confirmation.id,
            "ref": "knowbench:k-1",
            "resolution_id": first.id,
            "revision": fresh.revision,
            **kw,
        }
        return await world.resolver.confirmed_for_run(**args)

    await refused(check(ref="knowbench:other"), 403, "confirmation_mismatch")
    await refused(check(subject=BOB), 404, "confirmation_not_found")
    await refused(check(caller="knowlab"), 404, "confirmation_not_found")
    resolution, confirmed_items = await check()
    assert confirmed_items == {i.scope for i in fresh.items}
    assert {key for key, _ in confirmed_items} == {"annual"}

    def item(material, version, basis: GrantBasis = "display", ref="app:knowbench"):
        return GrantRequestItem(
            InputPin(material.id, version.version_no, version.sha256), basis, ref
        )

    grant = await world.runs.grant_by_confirmation(
        "knowbench",
        ALICE,
        confirmation.id,
        "knowbench:k-1",
        resolution,
        [item(have, have_version), item(got, got_version)],
        confirmed_items=confirmed_items,
    )
    assert (grant.process, grant.beneficiary, grant.issued_by) == (
        "delegation",
        ALICE,
        f"confirmation:{confirmation.id}",
    )
    assert {i.material_id for i in grant.items} == {have.id, got.id}
    # 清单外的一份、别的专家版本的绑定：不签
    other, other_version = await world.report(ALICE, 2019)
    await refused(
        world.runs.grant_by_confirmation(
            "knowbench",
            ALICE,
            confirmation.id,
            "knowbench:k-1",
            resolution,
            [item(other, other_version)],
            confirmed_items=confirmed_items,
        ),
        403,
        "outside_resolution",
    )
    await refused(
        world.runs.grant_by_confirmation(
            "knowbench",
            ALICE,
            confirmation.id,
            "knowbench:k-1",
            resolution,
            [item(other, other_version, "frozen_binding", "expert:fa-9@1")],
            confirmed_items=confirmed_items,
        ),
        403,
        "binding_mismatch",
    )
    await refused(
        world.runs.grant_by_confirmation(
            "knowlab",
            ALICE,
            confirmation.id,
            "knowbench:k-1",
            resolution,
            [item(have, have_version)],
            confirmed_items=confirmed_items,
        ),
        422,
        "app_invalid",
    )
    # 运行中专家新加的需求项：同一张清单的新修订，但不能借这次确认签
    extra = NeedSpec(
        **{
            **annual(count=1).__dict__,
            "key": "older",
            "period": PeriodRule("fixed", date(2019, 1, 1), date(2019, 12, 31)),
        }
    )
    grown = await world.resolver.add_needs_for_run(
        "knowbench", ALICE, first.id, [extra]
    )
    widened, still = await check(revision=grown.revision)
    assert still == confirmed_items
    assert "older" not in {key for key, _ in still}
    assert any(i.need_key == "older" and i.chosen for i in widened.items)
    await refused(
        world.runs.grant_by_confirmation(
            "knowbench",
            ALICE,
            confirmation.id,
            "knowbench:k-1",
            widened,
            [item(other, other_version)],
            confirmed_items=still,
        ),
        403,
        "outside_resolution",
    )
    world.clock.now += timedelta(days=8)
    await refused(check(), 403, "confirmation_expired")


def test_vocabulary_v2_classes_and_dimensions():
    """SDD 0049：大类按发布者、细类是文献类型，编码不重名；大类展开成细类。"""
    from app.domain import vocabulary as v

    assert not set(v.DOC_TYPES) & set(v.DOC_CLASSES)
    assert v.types_of("annual_report") == ("annual_report",)
    assert set(v.types_of("news")) == {
        "financial_news",
        "recommended_news",
        "negative_news",
    }
    assert v.class_of("regulatory_letter") == "policy"
    v.check_attributes(
        "research_company",
        {"institution": "中信证券", "forecast": ["initiation"], "market": "cn"},
    )
    for doc_type, attrs in (
        ("interim_announcement", {"institution": "x"}),
        ("research_company", {"forecast": ["buy"]}),
        ("research_company", {"color": "red"}),
    ):
        with pytest.raises(v.VocabularyError):
            v.check_attributes(doc_type, dict(attrs))


async def test_announcements_match_by_disclosure_window_topics_and_class(world):
    """非定期报告按披露日落在窗里匹配；事项缩小范围；声明写大类就是这个发布者的都行。"""

    async def announce(name, disclosed, topics, doc_type="interim_announcement"):
        material, _ = await place_file(
            world.db,
            world.lib,
            ALICE,
            name,
            CSV + name.encode(),
            description=Description(
                subject=MAOTAI,
                doc_type=doc_type,
                disclosed_on=disclosed,
                topics=topics,
            ),
            confirm=True,
        )
        await set_display(world.lib, ALICE, material.id, "knowbench")
        return material

    buyback = await announce("回购.csv", date(2027, 1, 10), ("equity",))
    await announce("分红.csv", date(2026, 12, 1), ("dividend",))
    await announce("老回购.csv", date(2025, 6, 1), ("equity",))
    recent = NeedSpec(
        key="buyback",
        name="近一年回购",
        doc_type="interim_announcement",
        period=PeriodRule("recent", months=12),
        formats=("csv",),
        min_count=1,
        max_count=10,
        topics=("equity",),
    )
    result = await world.resolve([recent])
    item = result.items[0]
    assert (item.status, item.key.period_start, item.key.period_end) == (
        "resolved",
        date(2026, 3, 15),
        TASK_DAY,
    )
    assert [c.material_id for c in item.chosen] == [buyback.id]
    # 大类「公告」：窗里的公告都算（回购、分红两份），老的不算
    whole = NeedSpec(
        **{**recent.__dict__, "key": "all", "doc_type": "disclosure", "topics": ()}
    )
    assert len((await world.resolve([whole])).items[0].chosen) == 2
    # recent 只给非定期报告；定期报告用 latest
    await refused(
        world.resolve(
            [
                NeedSpec(
                    **{**annual().__dict__, "period": PeriodRule("recent", months=3)}
                )
            ]
        ),
        422,
        "period_invalid",
    )


async def test_edition_is_part_of_the_key(world):
    """版本形态进键：要全文的不拿摘要充数。"""
    await place_file(
        world.db,
        world.lib,
        ALICE,
        "maotai-2025-summary.csv",
        CSV + b"summary",
        description=Description(
            subject=MAOTAI,
            doc_type="annual_report",
            period_start=date(2025, 1, 1),
            period_end=date(2025, 12, 31),
            disclosed_on=date(2026, 4, 1),
            edition="summary",
        ),
        confirm=True,
    )
    full = await world.resolve([annual(count=1)])
    assert full.items[0].status == "to_confirm"  # 只有摘要：全文还要去采
    summary = await world.resolve(
        [NeedSpec(**{**annual(count=1).__dict__, "edition": "summary"})]
    )
    assert summary.items[0].status == "not_shown"  # 摘要在、没放开给 knowbench


@pytest.mark.parametrize(
    "doc_type,end",
    [
        ("annual_report", date(2025, 12, 31)),
        ("q1_report", date(2025, 3, 31)),
        ("semiannual_report", date(2025, 6, 30)),
        ("q3_report", date(2025, 9, 30)),
    ],
)
async def test_periodic_results_topic_reuses_untagged_report(db, world, doc_type, end):
    material, _ = await place_file(
        db,
        world.lib,
        ALICE,
        "report.csv",
        CSV,
        description=Description(
            subject=MAOTAI,
            doc_type=doc_type,
            period_start=date(2025, 1, 1),
            period_end=end,
            disclosed_on=date(2026, 4, 1),
        ),
        confirm=True,
    )
    await set_display(world.lib, ALICE, material.id, "knowbench")
    repo = SqlUserResolutionRepository(lambda: db)
    key = DescriptionKey(
        subject=MAOTAI,
        doc_type=doc_type,
        period_start=date(2025, 1, 1),
        period_end=end,
        topics=("results",),
    )
    found = await repo.candidates(ALICE, "knowbench", key)
    assert [c.material_id for c in found] == [material.id]
    # 别的事项、主体、报告期与摘要版本均不能借业绩标签放宽。
    for changed in (
        replace(key, topics=("dividend",)),
        replace(key, subject="000858.SZ"),
        replace(key, period_start=date(2024, 1, 1)),
        replace(key, edition="summary"),
    ):
        assert await repo.candidates(ALICE, "knowbench", changed) == []
    assert await repo.candidates(BOB, "knowbench", key) == []


async def test_nonperiodic_results_still_requires_topic_match(db, world):
    material, _ = await place_file(
        db,
        world.lib,
        ALICE,
        "announcement.csv",
        CSV,
        description=Description(
            subject=MAOTAI,
            doc_type="interim_announcement",
            disclosed_on=date(2025, 6, 1),
        ),
        confirm=True,
    )
    await set_display(world.lib, ALICE, material.id, "knowbench")
    repo = SqlUserResolutionRepository(lambda: db)
    key = DescriptionKey(
        subject=MAOTAI,
        doc_type="interim_announcement",
        period_start=date(2025, 1, 1),
        period_end=date(2025, 12, 31),
    )
    assert [c.material_id for c in await repo.candidates(ALICE, "knowbench", key)] == [
        material.id
    ]
    assert (
        await repo.candidates(ALICE, "knowbench", replace(key, topics=("results",)))
        == []
    )


@pytest.mark.parametrize("reverse", [False, True])
async def test_confirmed_reading_is_not_overwritten_by_same_material_other_reading(
    world, reverse
):
    from app.domain.user_runs import GrantRequestItem, InputPin

    material, version = await place_file(
        world.db,
        world.lib,
        ALICE,
        "report.pdf",
        b"%PDF-1.7\nexample",
        process=True,
        description=Description(
            subject=MAOTAI,
            doc_type="annual_report",
            period_start=date(2025, 1, 1),
            period_end=date(2025, 12, 31),
            disclosed_on=date(2026, 4, 1),
        ),
        confirm=True,
    )
    await set_display(world.lib, ALICE, material.id, "knowbench")
    processing = await claim(world.runs, material.id, "pages")
    pages = await world.runs.write_rendition(
        "knowfeed",
        processing.id,
        "pages",
        "pages-pdfplumber-1",
        b'[{"page":1,"text":"report"}]',
    )
    await world.runs.write_rendition(
        "knowfeed",
        (await claim(world.runs, material.id)).id,
        "text",
        "pdf-text-1",
        b"report",
    )
    needs = [
        replace(
            annual(count=1),
            key=k,
            reading=k,
            period=PeriodRule("fixed", date(2025, 1, 1), date(2025, 12, 31)),
        )
        for k in ("pages", "text")
    ]
    if reverse:
        needs.reverse()
    resolution = await world.resolve(needs)
    assert len(resolution.items) == 2
    assert all(i.status == "resolved" for i in resolution.items)
    request = GrantRequestItem(
        InputPin(
            material.id,
            version.version_no,
            version.sha256,
            rendition_kind="pages",
            rendition_no=pages.rendition_no,
            rendition_sha256=pages.sha256,
        ),
        "display",
        "app:knowbench",
    )

    async def issue(request=request, confirmed=frozenset({"pages", "text"})):
        return await world.runs.grant_by_confirmation(
            "knowbench",
            ALICE,
            "confirmed",
            "knowbench:multi-reading",
            resolution,
            [request],
            confirmed_items=frozenset(
                i.scope for i in resolution.items if i.need_key in confirmed
            ),
        )

    grant = await issue()
    got = await world.runs.read_reading(
        "knowbench", "runner", grant.id, material.id, 1, "pages"
    )
    assert got.pages[0].text == "report"
    await refused(issue(confirmed=frozenset({"text"})), 403, "outside_resolution")
    await refused(
        issue(replace(request, pin=replace(request.pin, rendition_sha256="0" * 64))),
        403,
        "outside_resolution",
    )


async def test_empty_freeze_is_repeatable(world):
    await world.lib.upsert_expert("expert-one", ALICE, "Example", "1")
    assert await world.lib.freeze_binding(ALICE, "expert-one", "1") == []
    material, _ = await world.report(ALICE, 2025)
    await world.lib.show(ALICE, material.id, "expert:expert-one")
    assert await world.lib.freeze_binding(ALICE, "expert-one", "1") == []


async def test_freeze_retries_after_storage_interruption(world, monkeypatch):
    await world.lib.upsert_expert("example", ALICE, "Example", "1")
    materials = []
    for year in (2024, 2025):
        material, _ = await world.report(ALICE, year)
        await world.lib.show(ALICE, material.id, "expert:example")
        materials.append(material.id)
    from app.infrastructure.repositories import user_library

    save = user_library._ensure_use
    pending = 0

    async def interrupted(session, use):
        nonlocal pending
        pending += 1
        if pending == 2:
            raise ConnectionError("simulated database outage")
        return await save(session, use)

    monkeypatch.setattr(user_library, "_ensure_use", interrupted)
    with pytest.raises(ConnectionError):
        await world.lib.freeze_binding(ALICE, "example", "1")
    monkeypatch.setattr(user_library, "_ensure_use", save)
    recovered = await world.lib.freeze_binding(ALICE, "example", "1")
    assert {use.material_id for use, _ in recovered} == set(materials)


async def test_concurrent_public_delivery_reports_one_creator_and_preserves_correction(
    world,
):
    import asyncio
    from dataclasses import replace

    from app.domain.user_library import Description
    from app.domain.user_resolution import DescriptionKey

    original = Description(
        subject="600519.SH",
        doc_type="annual_report",
        period_start=date(2025, 1, 1),
        period_end=date(2025, 12, 31),
        disclosed_on=date(2026, 4, 10),
    )
    args = ("knowfeed", "cninfo", "revised-original", "annual.csv")
    first, replay = await asyncio.gather(
        *(
            world.lib.deliver_public_with_receipt(
                *args, CSV, original, origin=report_origin()
            )
            for _ in range(2)
        )
    )
    assert sorted([first[-1], replay[-1]]) == [False, True]
    assert first[0].id == replay[0].id
    revised = replace(original, disclosed_on=date(2026, 8, 15))
    material, second, created = await world.lib.deliver_public_with_receipt(
        *args,
        CSV + b"more",
        revised,
        origin=report_origin(revision=2),
        source_url="https://example.org/version-2",
    )
    assert (
        created
        and material.description.disclosed_on
        == second.disclosed_on
        == revised.disclosed_on
    )
    assert second.source_url == "https://example.org/version-2"
    assert original.doc_type
    key = DescriptionKey(
        subject=original.subject,
        doc_type=original.doc_type,
        period_start=original.period_start,
        period_end=original.period_end,
    )
    candidates = await world.resolver.repo.candidates(
        ALICE, "knowbench", key, public_access=True
    )
    assert [
        (c.version_no, c.disclosed_on)
        for c in candidates
        if c.material_id == material.id
    ] == [(1, original.disclosed_on), (2, revised.disclosed_on)]


async def test_resolution_requires_this_app_and_version(world):
    material, _ = await world.report(ALICE, 2025)
    await place_file(
        world.db, world.lib, ALICE, None, CSV + b"2025-2", base=(material.id, 1)
    )
    await set_display(world.lib, ALICE, material.id, "knowlab", version_no=2)
    found = await world.resolve([annual()])
    assert [c.version_no for c in found.items[0].chosen] == [1]
    offered = await world.lib.column(ALICE, "knowbench")
    assert [e.version.version_no for e in offered] == [1]
    assert [e.version.version_no for e in await world.lib.column(ALICE, "knowlab")] == [
        2
    ]
    await set_display(world.lib, ALICE, material.id, "knowbench", visible=False)
    assert (await world.resolve([annual()])).items[0].status == "not_shown"


async def test_new_needs_pin_the_publication_before_searching(world):
    for overrides, status, code in (
        (dict(industry="银行"), 422, "industry_invalid"),
        (dict(industry="ind_0021"), 422, "classification_required"),
        (
            dict(industry="ind_8888", classification_revision=1),
            422,
            "classification_invalid",
        ),
        (
            dict(industry="ind_0021", classification_revision=2),
            409,
            "classification_changed",
        ),
    ):
        await refused(world.resolve([annual(count=3, **overrides)]), status, code)
    result = await world.resolve(
        [annual(industry="ind_0021", classification_revision=1)]
    )
    assert all(
        item.key.as_dict()["classification_revision"] == 1 for item in result.items
    )
    loaded = await world.resolver.get_resolution(ALICE, "knowbench", result.id, None)
    assert loaded.needs == result.needs and loaded.items == result.items


async def test_no_historical_evidence_never_settles_a_public_correction(world):
    original = Description(
        subject=MAOTAI,
        doc_type="annual_report",
        period_start=date(2025, 1, 1),
        period_end=date(2025, 12, 31),
        disclosed_on=date(2026, 3, 1),
    )
    for revision in (1, 2):
        await world.lib.deliver_public_with_receipt(
            "knowfeed",
            "channel",
            "source",
            "report.csv",
            CSV + str(revision).encode(),
            replace(original, disclosed_on=date(2026, 3, revision)),
            origin=report_origin(revision=revision),
        )
    result = await world.resolve([annual(count=1)])
    (item,) = result.items
    assert (item.status, item.chosen) == ("unverified", ())
    assert {c.version_no for c in item.candidates} == {1, 2}


async def test_reopen_and_refresh_do_not_reveal_or_replace_revoked_selection(world):
    original, _ = await world.report(ALICE, 2025)
    view = await world.resolve([annual(count=1)])
    assert view.items[0].chosen[0].material_id == original.id
    await set_display(world.lib, ALICE, original.id, "knowbench", visible=False)
    other, _ = await world.report(
        ALICE, 2025, name="alternate.csv", origin_csv=CSV + b"B"
    )
    assert (await world.resolve([annual(count=1)])).items[0].chosen[
        0
    ].material_id == other.id

    for snapshot in (
        await world.resolver.get_resolution(ALICE, "knowbench", view.id, view.revision),
        await world.resolver.get_for_run("knowbench", ALICE, view.id, None),
        await world.resolver.refresh_mine(ALICE, "knowbench", view.id),
        await world.resolver.refresh_for_run("knowbench", ALICE, view.id),
    ):
        (entry,) = snapshot.items
        assert (entry.status, entry.reason) == ("unverified", "access_changed")
        assert not entry.chosen and not entry.candidates
    # The original receipt remains immutable, without granting new access.
    original_view = await world.resolver.repo.resolution(view.id, view.revision)
    assert original_view == view


async def test_refresh_keeps_the_agreed_periods_when_an_early_report_arrives(world):
    prior, _ = await world.report(ALICE, 2025)
    first = await world.resolve([annual(count=2)])
    assert statuses(first) == [(2025, "resolved"), (2024, "to_confirm")]
    await world.report(ALICE, 2026, disclosed=date(2027, 3, 10))
    for view in (
        await world.resolver.refresh_mine(ALICE, "knowbench", first.id),
        await world.resolver.refresh_for_run("knowbench", ALICE, first.id),
    ):
        assert statuses(view) == statuses(first)
        assert view.revision == 1 and view.items[0].chosen[0].material_id == prior.id
    await world.report(ALICE, 2024)
    updated = await world.resolver.refresh_for_run("knowbench", ALICE, first.id)
    assert statuses(updated) == [(2025, "resolved"), (2024, "resolved")]
    assert updated.revision == 2
    assert statuses(await world.resolve([annual(count=2)])) == [
        (2026, "resolved"),
        (2025, "resolved"),
    ]
