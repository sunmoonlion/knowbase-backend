"""Real statement checks, visible receipts, and intake assignment boundaries."""

from dataclasses import replace
from decimal import Decimal

import pytest
import test_user_facts_db as facts
from intake_support import place_file
from sqlalchemy.exc import DBAPIError
from test_drop_legacy_data_db import _run
from test_durable_delivery_db import ROOT, sql
from test_durable_delivery_db import db as db
from test_origin_review_db import assigned
from test_user_facts_db import world as world

from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.processing_order import FACTS_VERSION
from app.domain.statement_mapping import standardize
from app.domain.statement_quality import assessment
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.repositories.reading_review import reading_review


@pytest.mark.parametrize(
    "case",
    ["currency", "missing", "failed", "unit", "source", "period", "scope", "complete"],
)
async def test_assessment(world, db, monkeypatch, case):
    source = facts.statements

    def rows(*args, **kw):
        raw = source(*args, **kw)
        standard = standardize(raw, facts.report("600519.SH")).facts
        raw.append(replace(raw[3], label="负债和所有者权益总计", page=85))
        standard.append(
            replace(standard[3], code="BS.TOTAL_LIABILITIES_EQUITY", derived_from=(6,))
        )
        if case == "currency":
            raw[5] = replace(raw[5], currency="USD")
            standard[5] = replace(standard[5], currency="USD")
        elif case == "missing":
            standard.pop(5)
            raw.pop(5)
            standard[-1] = replace(standard[-1], derived_from=(5,))
        elif case == "unit":
            raw[5] = replace(raw[5], unit="股")
        elif case == "source":
            raw[5] = replace(raw[5], value=None)
        elif case == "period":
            raw[5] = replace(raw[5], period_end=facts.Y2024)
        elif case == "scope":
            raw[5] = replace(raw[5], consolidation="parent")
        # Keep the independent quality checks against previously derived values.
        if case not in ("missing", "failed", "complete"):
            report = assessment(raw, standard)
            checks = report["quality"]
            assert isinstance(checks, list)
            first, second = checks
            assert first["passed"] is None and first["issues"] == [case]
            assert second["passed"] is True and report["quality_passed"] is None
        return raw

    monkeypatch.setattr(facts, "statements", rows)
    _, _, table = await world.publish("600519.SH", 1500, 300, 1300, ok=case != "failed")
    count = await sql(
        db,
        "SELECT count(*) FROM data_case WHERE source_id=:r AND closed_at IS NULL",
        r=table.id,
    )
    check, total = [
        x for x in table.detail["quality"] if x["period_end"] == facts.Y2025.isoformat()
    ]
    assert total["passed"] is True and Decimal(total["diff"]) == 0
    if case == "complete":
        assert table.detail["quality_passed"] is True and check["passed"] is True
        assert count == 0
        return
    assert count == 1
    assert table.detail["quality_passed"] is (False if case == "failed" else None)
    if case == "failed":
        assert Decimal(check["diff"]) == 1_000_000
    else:
        assert check["diff"] is None and check["passed"] is None
        if case == "missing":
            assert check["missing"] == ["BS.TOTAL_EQUITY"]
        else:
            assert check["missing"] == ["BS.TOTAL_EQUITY"]
            if case != "period":
                assert table.detail["mapping_issues"] == {case: 1}


async def test_assigned_quality_is_pinned_and_checked_on_each_open(
    db, world, monkeypatch
):
    m, _, _ = await world.publish("600519.SH", 1500, 300, 1300, ok=False)
    case, actor = await assigned(db, monkeypatch, "reading_quality")

    async def open_as(operator, rev=2):
        async with db() as session, session.begin():
            return await reading_review(Assigned(session, operator), case, rev)

    with pytest.raises(ForbiddenError):
        await open_as(actor.model_copy(update={"roles": ("knowbase.supervisor",)}))
    with pytest.raises(AppException) as stale:
        await open_as(actor, 1)
    assert stale.value.status_code == 409
    with pytest.raises(NotFoundError):
        await open_as(actor.model_copy(update={"subject": "other"}))
    detail = await open_as(actor)
    assert detail.public and detail.version == 1 and detail.rendition == 1
    assert detail.operation and detail.handoff
    assert detail.checks[0].passed is False
    assert len(detail.evidence) == 3
    assert detail.evidence[0].label == "资产总计" and detail.evidence[0].page == 84
    assert detail.evidence[0].raw is not None
    assert Decimal(detail.evidence[0].raw) == 1000
    assert detail.evidence[0].value is not None
    assert Decimal(detail.evidence[0].value) == 10000000
    await sql(db, "UPDATE user_data_item SET disabled_at=now() WHERE id=:id", id=m.id)
    with pytest.raises(NotFoundError):
        await open_as(actor)
    await sql(db, "UPDATE user_data_item SET disabled_at=NULL WHERE id=:id", id=m.id)
    assert await open_as(actor) == detail
    await sql(
        db,
        "UPDATE auth_user SET roles='[]' WHERE id=:id",
        id=actor.actor_id,
    )
    await sql(
        db,
        """UPDATE auth_user SET roles='["knowbase.intake"]' WHERE id=:id""",
        id=actor.actor_id,
    )
    assert (
        await sql(
            db, "SELECT session_epoch FROM auth_user WHERE id=:id", id=actor.actor_id
        )
        != actor.session_epoch
    )
    with pytest.raises(NotFoundError):
        await open_as(actor)
    assert await sql(db, "SELECT count(*) FROM data_case_event") == 1


async def test_review_upgrade_preserves_prior_receipts_and_refuses_loss(db, world):
    target = next((ROOT / "alembic/versions").glob("*_0052_reading_quality.py"))

    async def migrate(direction):
        async with db() as session, session.begin():
            await (await session.connection()).run_sync(_run, [target], direction)

    await migrate("downgrade")
    await migrate("upgrade")
    await migrate("downgrade")
    _, _, table = await world.publish("600519.SH", 1500, 300, 1300, ok=False)
    assert await sql(db, "SELECT count(*) FROM data_case") == 0
    await migrate("upgrade")
    assert (
        await sql(db, "SELECT count(*) FROM data_case WHERE source_id=:id", id=table.id)
        == 1
    )
    with pytest.raises(DBAPIError, match="cannot discard reading review evidence"):
        await migrate("downgrade")
    assert (
        await sql(
            db, "SELECT sha256 FROM user_data_rendition WHERE id=:id", id=table.id
        )
        == table.sha256
    )
    assert await sql(db, "SELECT count(*) FROM data_case_event") == 1


async def test_private_assignment_does_not_disclose_values_or_raw_positions(
    db, world, monkeypatch
):
    from reading_support import choose, claim

    item, _ = await place_file(
        db, world.lib, "alice", "private.pdf", b"%PDF-1.7\nprivate"
    )
    await world.lib.consent_processing(
        "alice", item.id, 1, await choose(world.lib, "alice", item.id, 1, "table")
    )
    grant = await claim(world.runs, item.id, "table")
    raw = facts.statements(1500, 300, 1300, ok=False)

    async def write():
        return await world.runs.write_facts("knowfeed", grant.id, FACTS_VERSION, raw)

    receipt = await write()
    assert (await write()).id == receipt.id
    case, actor = await assigned(db, monkeypatch, "reading_quality")
    async with db() as session, session.begin():
        detail = await reading_review(Assigned(session, actor), case, 2)
    assert detail.operation and detail.kind == "table" and detail.version == 1
    assert not detail.public and not detail.evidence and not detail.checks
    assert "private.pdf" not in detail.model_dump_json()
    assert await sql(db, "SELECT count(*) FROM data_case") == 1
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 0


def test_supply_membership_routes_the_desk_without_granting_a_knowbase_job():
    from app.infrastructure.security.staff import active_roles

    org = "sunmoon-staff"
    role = dict(owner=org, isEnabled=True, roles=[], groups=[])
    user = dict(
        owner=org,
        name="examiner",
        id="subject",
        isAdmin=False,
        isForbidden=False,
        roles=[
            dict(role, name="knowbase.intake"),
            dict(role, name="knowfeed.collect_ops"),
            dict(role, name="knowfeed.supervisor", groups=["indirect"]),
            dict(role, name="knowbase.supervisor", isEnabled=False),
        ],
    )

    def roles(*, desk: bool):
        return active_roles(
            user, organization=org, subject=user["id"], name=user["name"], desk=desk
        )

    assert roles(desk=False) == ("knowbase.intake",)
    assert roles(desk=True) == (
        "knowbase.intake",
        "knowfeed.collect_ops",
    )
