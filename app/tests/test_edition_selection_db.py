"""Real publication, owner, edition and grant boundaries under changing evidence."""

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

from original_sample import report_origin
from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_freshness_db import POLICY, action, authorize, drafted, preview, recorded
from test_user_data import CSV
from test_user_resolution_db import ALICE, MAOTAI, annual, refused
from test_user_resolution_db import world as world

from app.domain.edition_request import Fixed, Selection
from app.domain.original_evidence import Observation
from app.domain.user_library import Description
from app.domain.user_runs import GrantRequestItem, InputPin

AT = datetime(2026, 7, 1, 10, tzinfo=UTC)
THROUGH = AT - timedelta(minutes=30)
LATEST = Selection(mode="latest", at=AT, max_age_seconds=1800)


async def publish(editor, db):
    client, actor = editor
    await drafted(editor, db)
    await authorize(db, actor, "reviewer", edit=False, publish=True)
    return await recorded(client, action(await preview(client), "publish"))


async def deliver(world, number, **fields):
    release = AT - timedelta(days=30) if number == 1 else AT - timedelta(days=3)
    observation = Observation.model_validate(
        {
            "source": "issuer",
            "record": "catalog",
            "revision": 1,
            "proof": "history",
            "changes": POLICY["changes"],
            "purposes": ["delegation"],
            "since": release,
            "through": THROUGH,
            "checked": AT,
            "disclosed": release,
            "effective": release,
            "discovered": release + timedelta(minutes=1),
            "obtained": release + timedelta(minutes=2),
            "initial": number == 1,
            **fields,
        }
    )
    origin = report_origin(revision=number, handoff=uuid4()).model_copy(
        update={"observation": observation}
    )
    return await world.lib.deliver_public_with_receipt(
        "knowfeed",
        "channel",
        "source",
        "report.csv",
        CSV + str(number).encode(),
        Description(
            subject=MAOTAI,
            doc_type="annual_report",
            period_start=date(2025, 1, 1),
            period_end=date(2025, 12, 31),
            disclosed_on=release.date(),
        ),
        origin=origin,
    )


async def resolve(world, selection=LATEST, **changes):
    result = await world.resolve([annual(count=1, selection=selection, **changes)])
    stored = await world.resolver.get_resolution(
        ALICE, "knowbench", result.id, result.revision
    )
    assert stored.items == result.items and stored.needs == result.needs
    return stored


async def issue(world, result, candidate):
    pin = InputPin(candidate.material_id, candidate.version_no, candidate.sha256)
    return await world.runs.grant_by_confirmation(
        "knowbench",
        ALICE,
        "confirmed",
        "knowbench:annual",
        result,
        [GrantRequestItem(pin, "public", "public")],
        confirmed_items=frozenset(
            i.scope for i in result.items if i.need_key == "annual"
        ),
    )


async def test_history_cutoff_latest_and_exact_are_different_demands(
    world, editor, db, registry
):
    publication = await publish(editor, db)
    material, original, _ = await deliver(world, 1)
    await deliver(world, 2)
    for when, version in [
        (AT - timedelta(days=3, seconds=1), 1),
        (AT - timedelta(days=3), 2),
        (THROUGH, 2),
    ]:
        selected = await resolve(world, Selection(mode="as_of", at=when))
        (row,) = selected.items[0].chosen
        assert row.version_no == version and row.finding.through == THROUGH
        assert (
            row.finding.rule == publication["revision"] and row.finding.expires is None
        )
    latest = await resolve(world)
    (chosen,) = latest.items[0].chosen
    assert chosen.version_no == 2 and chosen.finding.expires == AT
    assert chosen.finding.observations[0].checked == AT
    assert await issue(world, latest, chosen)
    for selection in (
        Selection(mode="as_of", at=THROUGH + timedelta(seconds=1)),
        Selection(mode="latest", at=AT, max_age_seconds=1740),
        Selection(mode="latest", at=AT, max_age_seconds=0),
    ):
        unverified = await resolve(world, selection)
        item = unverified.items[0]
        assert item.status == "unverified" and not item.chosen
        assert item.reason == "coverage_missing"
        await refused(issue(world, unverified, chosen), 403, "outside_resolution")
    client, _ = editor
    await recorded(client, action(await preview(client), "retire"))
    assert (await resolve(world)).items[0].reason == "rule_missing"
    await refused(issue(world, latest, chosen), 409, "evidence_changed")
    fixed = Selection(
        mode="fixed",
        fixed=Fixed(material_id=material.id, version_no=1, sha256=original.sha256),
    )
    (pinned,) = (await resolve(world, fixed)).items
    assert pinned.key.period_end == date(2025, 12, 31)
    (exact,) = pinned.chosen
    assert exact.version_no == 1 and not exact.finding.expires
    assert await sql(db, "select count(*) from user_data_run_grant") == 1


async def test_changes_invalidate_evidence_without_replacing_prior_receipts(
    world, editor, db, registry
):
    await publish(editor, db)
    await deliver(world, 1)
    initial = await resolve(world)
    (first,) = initial.items[0].chosen
    await deliver(world, 2)
    await refused(issue(world, initial, first), 409, "evidence_changed")
    later = await resolve(world)
    (second,) = later.items[0].chosen
    assert second.version_no == 2
    await deliver(world, 2, revision=2, withdrawn=AT - timedelta(minutes=1))
    await refused(issue(world, later, second), 409, "evidence_changed")
    rejected = await resolve(world)
    assert rejected.items[0].reason == "withdrawn_or_expired"
    assert not rejected.items[0].chosen
    old = await world.resolver.get_resolution(ALICE, "knowbench", initial.id, 1)
    assert old.items[0].status == "unverified" and not old.items[0].chosen
    immutable = await world.resolver.repo.resolution(initial.id, 1)
    assert immutable.items[0].chosen == (first,)
    view = await world.resolver.review.detail(ALICE, initial.id, 1, 0, world.clock())
    assert view.editions[0].prior == first.finding
    assert view.editions[0].finding.state != "satisfied"
    assert await sql(db, "select count(*) from user_data_run_grant") == 0


async def test_two_authorities_disagree_and_reading_cannot_hide_it(
    world, db, editor, registry
):
    await publish(editor, db)
    await deliver(world, 1)
    await deliver(world, 1, source="archive", expires=AT)
    for reading in ("original", "table"):
        result = await resolve(world, reading=reading)
        assert (
            result.items[0].status == "unverified"
            and result.items[0].reason == "conflict"
        )
        assert not result.uploads()
        await refused(
            world.resolver.confirm(
                ALICE,
                "knowbench",
                "description",
                [dict(need_key="annual", key=result.items[0].key.as_dict())],
                {},
                resolution_id=result.id,
                revision=result.revision,
            ),
            403,
            "outside_resolution",
        )
    for table in ("user_data_confirmation", "user_data_run_grant", "reading_attempt"):
        assert await sql(db, "select count(*) from " + table) == 0


async def test_owner_rechecks_correction_without_rebinding_the_run(
    world, editor, db, registry
):
    await publish(editor, db)
    await deliver(world, 1)
    original = await resolve(world)
    await deliver(world, 2)
    service = await world.resolver.refresh_for_run("knowbench", ALICE, original.id)
    assert service.revision == 1
    assert service.items[0].reason == "evidence_changed"
    assert not service.items[0].chosen
    proposal = await world.resolver.refresh_mine(ALICE, "knowbench", original.id)
    assert proposal.revision == 2
    (corrected,) = proposal.items[0].chosen
    assert corrected.version_no == 2
    assert (
        await world.resolver.refresh_mine(ALICE, "knowbench", original.id)
    ) == proposal
    assert await world.resolver.repo.resolution(original.id, 1) == original
    for table in ("user_data_confirmation", "user_data_run_grant", "reading_attempt"):
        assert await sql(db, "select count(*) from " + table) == 0


async def test_same_need_cannot_turn_a_missing_period_approval_into_a_correction_grant(
    world, editor, db, registry
):
    await publish(editor, db)
    await deliver(world, 1)
    need = annual(count=2, selection=LATEST)
    initial = await world.resolve([need])
    ready, pending = initial.items
    assert ready.status == "resolved" and pending.status == "to_confirm"
    confirm, _ = await world.resolver.confirm(
        ALICE,
        "knowbench",
        "description",
        [{"key": pending.key.as_dict(), "need_key": need.key}],
        {},
        task_ref="knowbench:annual",
        resolution_id=initial.id,
        revision=initial.revision,
    )
    await deliver(world, 2)
    changed = await world.resolver.revise_needs(ALICE, "knowbench", initial.id, [need])
    (new,) = changed.items[0].chosen
    assert new.version_no == 2
    reviewed, approved = await world.resolver.confirmed_for_run(
        "knowbench", ALICE, confirm.id, "knowbench:annual", initial.id, changed.revision
    )
    await refused(
        world.runs.grant_by_confirmation(
            "knowbench",
            ALICE,
            confirm.id,
            "knowbench:annual",
            reviewed,
            [
                GrantRequestItem(
                    InputPin(new.material_id, new.version_no, new.sha256),
                    "public",
                    "public",
                )
            ],
            confirmed_items=approved,
        ),
        403,
        "outside_resolution",
    )
    assert await sql(db, "select count(*) from user_data_run_grant") == 0


async def test_confirmation_checks_list_revision_inside_the_write(
    world, db, monkeypatch
):
    first = await world.resolve([annual(count=1)])
    repo = world.resolver.repo
    original = repo.add_confirmation

    async def after_revision(*args, **kwargs):
        await world.resolver.revise_needs(
            ALICE, "knowbench", first.id, [annual(count=1, reading="pages")]
        )
        return await original(*args, **kwargs)

    monkeypatch.setattr(repo, "add_confirmation", after_revision)
    await refused(
        world.resolver.confirm(
            ALICE,
            "knowbench",
            "description",
            [{"key": first.items[0].key.as_dict(), "need_key": "annual"}],
            {},
            resolution_id=first.id,
            revision=first.revision,
        ),
        409,
        "resolution_changed",
    )
    for table in (
        "user_data_confirmation",
        "user_data_run_grant",
        "user_data_holding",
        "reading_attempt",
    ):
        assert await sql(db, "select count(*) from " + table) == 0
