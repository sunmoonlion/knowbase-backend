"""The authorization register projects rights, not actual reads or task approvals."""

from datetime import timedelta

import pytest
from display_support import set_display
from intake_support import place_file
from reading_support import claim, historical_revision
from test_durable_delivery_db import db as db
from test_method_path_grants_db import siblings, withdraw
from test_user_runs_db import ALICE, BOB, CSV, item
from test_user_runs_db import world as world

from app.domain.authorizations import AuthorizationQuery
from app.domain.user_data import UserDataError
from app.domain.user_library import SubscriptionScope


async def page(world, user=ALICE, **kw):
    return await world.runs.authorizations(user, AuthorizationQuery(**kw))


async def test_buyer_sees_only_the_purchased_version_and_their_own_work(world):
    asset, v1 = await world.upload(ALICE)
    await world.lib.set_license(ALICE, asset.id, "sale", attest=True)
    await world.lib.purchase(ALICE, asset.id, BOB, "order-original")
    await place_file(
        world.db, world.lib, ALICE, None, CSV + b"7,7\n", base=(asset.id, 1)
    )
    await set_display(world.lib, BOB, asset.id, "knowbench", version_no=1)
    grant = await world.runs.grant_by_user(
        BOB,
        "knowbench",
        "delegation",
        "buyer-task",
        [item(v1, "display", "app:knowbench")],
    )
    owner = await page(world, view="received")
    assert {i.version_no for i in owner.items} == {1, 2}
    assert all(i.basis == "upload" for i in owner.items)
    buyer = await page(world, BOB, view="received", material_id=asset.id)
    [held] = buyer.items
    assert (held.version_no, held.basis, held.reference) == (
        1,
        "purchase",
        "order-original",
    )
    assert not (await page(world, BOB, view="received", version_no=2)).items
    assert not (await page(world, authorization_id=grant.id)).items
    assert not (await page(world, search="buyer-task")).items
    [run] = (await page(world, BOB, search="BUYER-TASK")).items
    assert (
        run.kind == "run" and run.reference == "buyer-task" and run.scope == "content"
    )
    assert not (await world.runs.reads(BOB, None, as_owner=False))["items"]
    await world.lib.revoke_purchase(ALICE, asset.id, BOB, "order-original")
    [ended] = (await page(world, BOB, view="received", state="ended")).items
    assert ended.authorization_id == held.authorization_id and ended.name is None
    assert not (await page(world, BOB, kind="run", state="active")).items


async def test_cursor_stays_in_subject_and_breaks_ties_with_item_and_version(world):
    pins = []
    for name in ("first.csv", "second.csv"):
        asset, version = await world.upload(ALICE, name, CSV + name.encode())
        await set_display(world.lib, ALICE, asset.id, "knowbench")
        pins.append(item(version, "display", "app:knowbench"))
    for index, ttl in enumerate([900, 600, 600, 600, 600]):
        await world.runs.grant_by_user(
            ALICE, "knowbench", "delegation", f"batch-{index}", pins, ttl_seconds=ttl
        )
    seen = []
    token = None
    while True:
        rows = await page(world, kind="run", limit=3, after=token)
        seen.extend(rows.items)
        token = rows.next_after
        if not token:
            break
        with pytest.raises(UserDataError):
            await page(world, BOB, after=token)
        with pytest.raises(UserDataError):
            await page(world, kind="display", after=token)
    assert len({r.key for r in seen}) == len(seen) == 10
    assert seen == sorted(seen, key=lambda r: (r.expires_at, r.authorization_id, r.key))
    assert len((await page(world, days=1)).items) == 10
    assert len((await page(world, kind="display", search="kNowBench")).items) == 2
    world.clock.now += timedelta(seconds=650)
    mixed = (await page(world)).items
    assert [r.state for r in mixed] == ["active"] * 4 + ["expired"] * 8
    assert [r.kind for r in mixed[:4]] == ["run", "run", "display", "display"]
    assert not (await page(world, kind="run", search="%")).items


async def test_path_rows_share_parent_but_do_not_share_revocation(world):
    parent, first, second = await siblings(world)
    leaf = str(first.read.path[-1].call_id)
    paths = await page(world, kind="method", search="同一版")
    assert len(paths.items) == 2 and len({r.key for r in paths.items}) == 2
    assert not (await page(world, kind="run")).items
    assert not (await page(world, BOB, search="同一版")).items
    receipt = await world.runs.method_receipt(ALICE, "knowbench", leaf)
    await world.runs.revoke_method_read(
        ALICE, "knowbench", parent.id, leaf, withdraw(receipt)
    )
    current, ended = (await page(world, authorization_id=parent.id)).items
    assert current.method == second.read and current.state == "active"
    assert ended.method == first.read and ended.state == "ended"


async def test_subscription_state_matches_original_scope_days(world):
    start = world.clock.now.date() + timedelta(days=1)
    scope = SubscriptionScope("topic", start, start, "single day", topic="results")
    await world.lib.subscribe(ALICE, "daily", 1, scope, "user")
    [future] = (await page(world)).items
    assert future.state == "scheduled" and future.starts_at.date() == start
    assert future.reference == "daily" and future.revision == 1
    world.clock.now += timedelta(days=1, hours=11, minutes=59)
    assert (
        await world.lib.live_subscription("knowfeed", ALICE, "daily", 1)
    ).scope == scope.as_dict()
    assert (await page(world)).items[0].state == "active"
    world.clock.now += timedelta(minutes=1)
    with pytest.raises(UserDataError, match="expired"):
        await world.lib.live_subscription("knowfeed", ALICE, "daily", 1)
    assert (await page(world)).items[0].state == "expired"


async def test_authorization_reports_only_pinned_readings_for_this_version(world):
    source, version = await world.upload(ALICE, "scan.csv", process=True)
    other, plain = await world.upload(ALICE, "extra.csv", CSV + b"2,3")
    processing = await claim(world.runs, source.id)
    text = await world.runs.write_rendition(
        "knowfeed", processing.id, "text", "text-1", b"first"
    )
    for asset in (source, other):
        await set_display(world.lib, ALICE, asset.id, "knowbench")
    grant = await world.runs.grant_by_user(
        ALICE,
        "knowbench",
        "delegation",
        "only-one",
        [
            item(
                version,
                "display",
                "app:knowbench",
                rendition_kind="text",
                rendition_no=1,
                rendition_sha256=text.sha256,
            ),
            item(plain, "display", "app:knowbench"),
        ],
    )
    await historical_revision(world.db, version, "text", "new")
    rights = (await page(world, authorization_id=grant.id)).items
    assert {
        str(r.material_id): [(v.kind, v.revision) for v in r.renditions] for r in rights
    } == {source.id: [("text", 1)], other.id: []}


async def test_operator_access_follows_each_item_not_the_entire_review(world):
    first, original = await world.upload(ALICE)
    other, untouched = await world.upload(ALICE, "second.csv", CSV + b"2,2\n")
    scope = (ALICE, "knowlab", "review", "two-pins")
    await world.lib.consent_platform(*scope, [(first.id, 1), (other.id, 1)])
    use = "platform:knowlab:review:two-pins"
    grant = await world.runs.grant_by_service(
        "knowlab",
        "platform",
        ALICE,
        "two-pins/operator",
        [item(v, "platform", use) for v in (original, untouched)],
        reader_role="operator",
    )

    async def counts() -> dict[str, int | None]:
        rows = (await page(world, kind="platform")).items
        return {str(r.material_id): r.operator_reads for r in rows}

    assert await counts() == {first.id: 0, other.id: 0}
    for _ in range(2):
        await world.runs.read("knowlab", "op-7", grant.id, first.id, 1, "content")
    assert await counts() == {first.id: 2, other.id: 0}
    assert (await world.runs.preview_platform(*scope)).released == 2
    assert not (await page(world, BOB, kind="platform")).items


async def test_legacy_check_is_evidence_not_a_delivery(world):
    from uuid import UUID

    from app.infrastructure.models.user_data import UserDataRead

    asset, version = await world.upload(ALICE)
    scope = (ALICE, "knowlab", "review", "checks")
    await world.lib.consent_platform(*scope, [(asset.id, 1)])
    grant = await world.runs.grant_by_service(
        "knowlab",
        "platform",
        ALICE,
        "checks/operator",
        [item(version, "platform", "platform:knowlab:review:checks")],
        reader_role="operator",
    )
    async with world.db() as db, db.begin():
        check = UserDataRead(
            at=grant.issued_at,
            owner_subject=ALICE,
            app="knowlab",
            item_id=UUID(asset.id),
            sha256=version.sha256,
            version_no=1,
            reader="op",
            operation="check",
            grant_id=UUID(grant.id),
            beneficiary=ALICE,
            reader_role="operator",
        )
        db.add(check)
        await db.flush()
        check_id = check.id
    assert (await world.runs.preview_platform(*scope)).released == 0
    [row] = (await page(world, kind="platform")).items
    assert row.operator_reads == 0
    for owner in (True, False):
        assert not (await world.runs.reads(ALICE, asset.id, as_owner=owner))["items"]
    async with world.db() as db:
        assert (await db.get(UserDataRead, check_id)).operation == "check"


async def test_received_methods_only_prove_the_exact_holdings(world):
    from uuid import uuid4

    from test_durable_delivery_db import sql
    from test_personal_methods import notice

    from app.application.errors.exceptions import ConcurrencyConflictError
    from app.domain.personal_methods import HoldingNotice
    from app.infrastructure.repositories.personal_methods import receive

    acquired = {"view": "received"}
    assert not (await page(world, **acquired)).items
    tool = HoldingNotice(**notice())
    expert = HoldingNotice(**notice(kind="expert", author="writer"))
    async with world.db() as session:
        original = await receive(session, "author", tool)
        other = await receive(
            session,
            "author",
            tool.model_copy(update={"version": 2, "operation": uuid4()}),
        )
        buyer = await receive(session, "market", expert)
        again = await receive(
            session, "market", expert.model_copy(update={"operation": uuid4()})
        )
    assert again.holding_id == buyer.holding_id
    target = dict(acquired, authorization_id=original.holding_id)
    [held] = (await page(world, **target)).items
    assert (held.kind, held.version_no, held.name) == ("held_tool", 1, tool.title)
    assert (held.app, held.basis, held.reference) == (
        "knowlab",
        "author",
        str(tool.operation),
    )
    assert not (await page(world)).items
    assert not (await page(world, BOB, **acquired)).items
    assert not (await page(world, material_id=original.holding_id, **acquired)).items
    assert not (await page(world, state="active", **acquired)).items
    assert not (await page(world, days=30, **acquired)).items
    [latest] = (await page(world, version_no=2, **acquired)).items
    assert latest.authorization_id == other.holding_id
    query = dict(acquired, kind="held_expert", limit=1, search=expert.title)
    first = await page(world, **query)
    assert first.next_after
    last = await page(world, **query, after=first.next_after)
    assert not last.next_after
    sources = first.items + last.items
    assert {x.reference for x in sources} == {
        str(buyer.operation),
        str(again.operation),
    }
    assert all(x.basis == "market" and x.app == "knowmart" for x in sources)
    for source in [held, latest, *sources]:
        assert source.state == "unverified"
        assert source.material_id is source.scope is source.method is None
        assert source.expires_at is source.operator_reads is None
        assert not source.renditions
    with pytest.raises(ConcurrencyConflictError):
        async with world.db() as session:
            await receive(
                session,
                "author",
                tool.model_copy(
                    update={"operation": uuid4(), "digest": "sha256:" + "c" * 64}
                ),
            )
    [blocked] = (await page(world, **target)).items
    assert blocked.name is None and blocked.reference == held.reference
    assert not (await page(world, search=tool.title, **target)).items
    for table in ("user_data_run_grant", "user_data_read", "outbox_message"):
        assert not await sql(world.db, f"SELECT count(*) FROM {table}")
