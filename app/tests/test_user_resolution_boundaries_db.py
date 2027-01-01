from dataclasses import replace
from datetime import date, timedelta

import pytest
from display_support import set_display
from intake_support import place_file
from test_user_resolution_db import ALICE, BOB, CSV, annual
from test_user_resolution_db import db as db
from test_user_resolution_db import world as world

from app.domain.user_data import UserDataError
from app.domain.user_library import Description, SubscriptionScope
from app.domain.user_resolution import DescriptionKey, PeriodRule, TaskParams, key_id


async def test_late_actual_disclosure_is_excluded_after_statutory_deadline(world):
    await world.report(ALICE, 2025, disclosed=date(2026, 7, 2))
    result = await world.resolve([annual(count=1)], TaskParams(date(2026, 6, 1)))
    assert all(not row.chosen for row in result.items)


async def test_nonempty_required_need_survives_fixed_window_without_year_end(world):
    need = replace(
        annual(count=1), period=PeriodRule("fixed", date(2025, 1, 1), date(2025, 3, 31))
    )
    with pytest.raises(UserDataError) as error:
        await world.resolve([need])
    assert error.value.code == "period_invalid" and need.key in str(error.value)


def test_equivalent_topic_filters_find_same_preference():
    def ident(topics):
        return key_id(DescriptionKey(None, "disclosure", topics=topics).checked())

    assert ident(("equity", "dividend")) == ident(("dividend", "equity"))


async def test_two_purchases_keep_both_frozen_versions_selectable(world):
    material, first = await world.report(ALICE, 2025)
    await world.lib.set_license(ALICE, material.id, "sale", attest=True)
    await world.lib.purchase(ALICE, material.id, BOB, "trade-one")
    _, second = await place_file(
        world.db,
        world.lib,
        ALICE,
        "revision.csv",
        CSV + b"version2",
        base=(material.id, 1),
    )
    await world.lib.purchase(ALICE, material.id, BOB, "trade-two")
    key = DescriptionKey(
        "600519.SH", "annual_report", date(2025, 1, 1), date(2025, 12, 31)
    )
    candidates = await world.resolver.repo.candidates(BOB, "knowbench", key)
    assert {row.version_no for row in candidates} == {
        first.version_no,
        second.version_no,
    }


async def test_failed_upload_leaves_no_unreferenced_bytes(world):
    from intake_support import stage_file

    from app.domain.library_intake import IntakeDecision
    from app.infrastructure.repositories import (
        library_intake,
        library_transfers,
        staging_cleanup,
    )

    lib = world.lib
    before = dict(lib.objects.data)
    batch, item, stamp = await stage_file(world.db, lib, ALICE, "report.csv", CSV)
    staged = dict(lib.objects.data)
    async with world.db() as session:
        with pytest.raises(UserDataError):
            await library_intake.save(
                session,
                lib.uploads,
                ALICE,
                batch,
                item,
                IntakeDecision(action="new", review=stamp),
                Description(doc_type="typo"),
                False,
            )
        assert lib.objects.data == staged
        async with session.begin():
            [row] = await library_transfers.read_batch(
                session, ALICE, batch, lib.uploads
            )
            assert row.state == "ready" and not row.receipt
        await library_transfers.withdraw(session, ALICE, batch, item, lib.now())
        assert (
            await staging_cleanup.clean(session, lib.now(), lib.objects, lib.prefix)
            == 1
        )
    assert lib.objects.data == before
    assert await lib.repo.shelf(ALICE) == []


async def test_revised_format_matches_selected_payload(world):
    material, original = await world.report(ALICE, 2025)
    _, version = await place_file(
        world.db,
        world.lib,
        ALICE,
        "correction.pdf",
        b"%PDF-1.4\nexample",
        base=(material.id, 1),
    )
    assert version.media_type == "application/pdf"
    only_csv = replace(annual(count=1), formats=("csv",))
    only_pdf = replace(annual(count=1), formats=("pdf",))
    result = await world.resolve([only_csv])
    assert [(c.version_no, c.sha256) for c in result.items[0].chosen] == [
        (original.version_no, original.sha256)
    ]
    assert (await world.resolve([only_pdf])).items[0].status == "not_shown"

    await set_display(
        world.lib, ALICE, material.id, "knowbench", version_no=version.version_no
    )
    await set_display(
        world.lib,
        ALICE,
        material.id,
        "knowbench",
        visible=False,
        version_no=original.version_no,
    )
    assert not (await world.resolve([only_csv])).items[0].chosen
    current = await world.resolve([only_pdf])
    assert [(c.version_no, c.sha256) for c in current.items[0].chosen] == [
        (version.version_no, version.sha256)
    ]


async def test_purchased_versions_remain_downloadable(world):
    material, first = await world.report(ALICE, 2025)
    await world.lib.set_license(ALICE, material.id, "sale", attest=True)
    await world.lib.purchase(ALICE, material.id, BOB, "trade-one")
    _, second = await place_file(
        world.db, world.lib, ALICE, "report.csv", CSV + b"2", base=(material.id, 1)
    )
    await world.lib.purchase(ALICE, material.id, BOB, "trade-two")
    versions = await world.lib.versions(BOB, material.id)
    assert {row.version_no for row in versions} == {first.version_no, second.version_no}
    for row in versions:
        saved, _ = await world.lib.download(
            BOB, "knowbase", material.id, row.version_no
        )
        assert saved.sha256 == row.sha256


async def test_subscription_starts_on_agreed_day(world):
    start = world.clock.now.date() + timedelta(days=10)
    scope = SubscriptionScope(
        "topic", start, start + timedelta(days=1), "daily check", topic="results"
    )
    await world.lib.subscribe(ALICE, "daily", 1, scope, "user")
    with pytest.raises(UserDataError, match="has not started"):
        await world.lib.live_subscription("knowfeed", ALICE, "daily", 1)


async def test_preference_fills_remaining_places(world):
    first, _ = await world.report(ALICE, 2025, name="a.csv")
    second, _ = await world.report(ALICE, 2025, name="b.csv", origin_csv=CSV + b"x")
    need = annual(count=1, min_count=2, max_count=2)
    before = (await world.resolve([need])).items[0]
    assert {c.material_id for c in before.chosen} == {first.id, second.id}
    await world.resolver.record_preference(
        ALICE, "expert:fa-1@2", before.key, [first.id]
    )
    after = (await world.resolve([need])).items[0]
    assert before.key == after.key and after.status == "resolved"
    assert [c.material_id for c in after.chosen] == [first.id, second.id]
