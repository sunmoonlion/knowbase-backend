"""A higher rendition number is not approval or evidence of a successful revision."""

from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

import pytest
import test_fact_resolution_db as needs
from sqlalchemy.exc import DBAPIError
from standard_staff_stub import registry as registry
from test_classification_admin import editor as editor
from test_drop_legacy_data_db import _run
from test_durable_delivery_db import ROOT, sql
from test_durable_delivery_db import db as db
from test_public_originals_db import market_rule as market_rule
from test_user_facts_db import ALICE
from test_user_facts_db import world as world

from app.domain.statement_mapping import RULE
from app.domain.user_data import Owner
from app.domain.user_facts import FactQuery
from app.domain.user_library import PUBLIC_OWNER
from app.domain.user_runs import GrantRequestItem, InputPin


async def unapproved(db, material, *, rule: str = "unapproved"):
    revision = uuid4()
    await sql(
        db,
        """INSERT INTO user_data_rendition
        (id,version_id,kind,rendition_no,processor,processor_version,status,
         sha256,detail,created_at,ready_at)
        SELECT :id,v.id,'table',2,'knowbase','unapproved','ready',
          repeat('2',64),'{}',now(),now() FROM user_data_version v
          WHERE v.item_id=:mid AND v.version_no=1
    """,
        id=revision,
        mid=material.id,
    )
    fact = uuid4()
    await sql(
        db,
        """INSERT INTO user_data_fact
        (id,rendition_id,item_id,version_no,subject_code,chart_version,code,
         value,currency,period_end,duration,consolidation,derived_from,rule,page)
        SELECT :fact,:id,item_id,version_no,subject_code,chart_version,code,
          900000001,currency,period_end,duration,consolidation,derived_from,
          :rule,page FROM user_data_fact
         WHERE item_id=:mid AND code='IS.REVENUE'
         ORDER BY period_end DESC LIMIT 1
    """,
        fact=fact,
        rule=rule,
        id=revision,
        mid=material.id,
    )
    return revision, str(fact)


async def test_unapproved_table_cannot_displace_a_public_reading(
    market_rule, world, db
):
    item, _, _ = await world.publish("600519.SH", 1500, 300, 1300)
    _, ref = await unapproved(db, item)
    assert not await world.runs.query_market(
        Owner(ALICE, "knowbench"), FactQuery(ids=(ref,))
    )
    rows = await world.runs.query_market(
        Owner(ALICE, "knowbench"), FactQuery(codes=("IS.REVENUE",))
    )
    assert [(r.rendition_no, r.value) for r in rows] == [
        (1, Decimal("15000000")),
        (1, Decimal("13000000")),
    ]


async def test_unapproved_table_cannot_fill_a_personal_demand(db):
    world = needs.World(db)
    item = await needs.report_with_facts(world, 2025, {2025: 123})
    await unapproved(db, item)
    result = needs.by_year(await world.resolve([needs.need()]))
    assert [c.rendition_no for c in result[2025].chosen] == [1]


async def migrate(db, direction):
    versions = ROOT / "alembic/versions"
    # The projection depends on the approved pointer. Unwind it first.
    scripts = [
        next(versions.glob(pattern))
        for pattern in (
            "*_0056_approved_reading.py",
            "*_0062_reading_index.py",
            "*_0078_restrictions.py",
            "*_0082_recusal.py",
            "*_0083_sharing.py",
            "*_0084_share_inbox.py",
            "*_0086_contributions.py",
            "*_0087_contribution_notice.py",
        )
    ]
    if direction == "downgrade":
        scripts.reverse()
    async with db() as s, s.begin():
        await (await s.connection()).run_sync(_run, scripts, direction)


@pytest.mark.parametrize("rule", [RULE, "unapproved"])
async def test_switch_preserves_proven_history_without_sharing_another_pin(
    market_rule, db, world, rule
):
    item, v, original = await world.publish("600519.SH", 1500, 300, 1300)
    q = FactQuery(codes=("IS.REVENUE",))
    before = await world.runs.query_market(Owner(ALICE, "knowbench"), q)
    first = FactQuery(ids=(before[0].ref.split(":")[1],))
    for ref, pin in (
        ("whole", InputPin(item.id, v.version_no, v.sha256)),
        (
            "pinned",
            InputPin(
                item.id,
                v.version_no,
                v.sha256,
                rendition_kind="table",
                rendition_no=1,
                rendition_sha256=original.sha256,
            ),
        ),
    ):
        await world.runs.grant_by_user(
            ALICE,
            "knowbench",
            "delegation",
            ref,
            [GrantRequestItem(pin, "public", PUBLIC_OWNER)],
        )
    revision, other = await unapproved(db, item, rule=rule)
    await migrate(db, "downgrade")
    await migrate(db, "upgrade")
    assert await sql(db, "SELECT count(*) FROM approved_reading") == 1
    assert await world.runs.query_market(Owner(ALICE, "knowbench"), q) == before
    assert await world.runs.runs.rendition(v.id, "table", 2) is None

    async def run(ref, query):
        return await world.runs.query_facts("knowbench", "runner", ALICE, ref, query)

    await sql(db, "UPDATE approved_reading SET current=false")
    assert not await run("whole", q)
    assert not await world.runs.query_market(Owner(ALICE, "knowbench"), q)
    old = await run("pinned", q)
    assert [r.reading_status for r in old] == ["unconfirmed"] * len(before)
    assert old == [replace(r, reading_status="unconfirmed") for r in before]
    await sql(
        db,
        """INSERT INTO approved_reading
        SELECT id,version_id,kind,:op,true,now() FROM user_data_rendition
        WHERE id=:id""",
        op=uuid4(),
        id=revision,
    )
    if rule == RULE:
        assert [r.rendition_no for r in await run("whole", q)] == [2]
    else:
        # An approved table alone cannot grant an unverified definition.
        assert not await run("whole", q)
        assert not await world.runs.query_market(
            Owner(ALICE, "knowbench"), FactQuery(ids=(other,))
        )
    cited = [replace(r, reading_status="corrected") for r in before]
    assert await run("pinned", q) == cited
    assert not await run("pinned", FactQuery(ids=(other,)))
    assert await run("whole", first) == [cited[0]]
    assert await world.runs.query_market(Owner(ALICE, "knowbench"), first) == [cited[0]]
    with pytest.raises(DBAPIError, match="cannot discard approved reading history"):
        await migrate(db, "downgrade")
    await sql(db, "UPDATE user_data_item SET disabled_at=now()")
    assert not await run("whole", first)
    assert not await world.runs.query_market(Owner(ALICE, "knowbench"), first)


async def test_migration_keeps_inconsistent_grant_for_review_without_new_attempt(
    db, world
):
    item, version, _ = await world.publish("600519.SH", 1500, 300, 1300)
    await migrate(db, "downgrade")
    await sql(
        db,
        "UPDATE user_data_run_grant SET ref='reading:'||cast(:wrong as text)",
        wrong=str(uuid4()),
    )
    await migrate(db, "upgrade")
    assert not await world.runs.runs.renditions(version.id)
    assert not await world.runs.pending_processing("knowfeed")
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 1
    assert await sql(db, "SELECT count(*) FROM user_data_rendition") == 1
    assert not await world.runs.query_market(Owner(ALICE, "knowbench"), FactQuery())
