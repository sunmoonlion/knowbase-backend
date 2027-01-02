"""Receipt checks for an existing handoff have no write or read side effects."""

import hashlib
import json
from uuid import uuid4

import pytest
from disposal_support import remove_from_web
from original_sample import header, private_origin, report_origin
from test_collection_boundaries_db import beneficiaries, params
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_library_web_http import INTERNAL
from test_library_web_http import api as api
from test_standard_publication_db import complete
from test_user_data import CSV
from test_user_facts_db import Y2024, Y2025
from test_user_facts_db import world as world

from app.domain.processing_order import FactKeyModel, HandoffItem
from app.domain.user_data import UserDataError


async def test_only_a_live_handoff_and_the_original_item_can_check_readings(api, db):
    client, state, services = api
    state["service"] = "knowfeed"
    origin = private_origin()
    sent = await client.post(
        f"{INTERNAL}/service/collected-originals",
        params=params(),
        headers=header(origin),
        files={"file": ("report.csv", CSV)},
        data={"beneficiaries": json.dumps(beneficiaries())},
    )
    assert sent.status_code == 201
    [row] = sent.json()
    request = dict(
        handoff=str(origin.handoff),
        subject="alice",
        item_ref="confirmed:item-1",
        material_id=row["material_id"],
        version_no=1,
        sha256=hashlib.sha256(CSV).hexdigest(),
        kinds=["text"],
    )

    async def look(**changes):
        return await client.get(
            f"{INTERNAL}/processing/handoffs/{origin.handoff}",
            headers={"X-SunMoon-Item": json.dumps(request | changes)},
        )

    before = await sql(db, "SELECT count(*) FROM outbox_message")
    result = await look()
    assert result.status_code == 200, result.text
    assert result.json()["readings"]["text"]["state"] == "missing"
    assert "no-store" in result.headers["cache-control"]
    for change in (
        dict(subject="bob"),
        dict(item_ref="other"),
        dict(sha256="f" * 64),
        dict(version_no=2),
        dict(material_id=str(uuid4())),
    ):
        assert (await look(**change)).status_code == 404
    for change in (
        dict(kinds=["text", "text"]),
        dict(kinds=[]),
        dict(rule="another"),
        dict(handoff=str(uuid4())),
    ):
        assert (await look(**change)).status_code == 422
    state["service"] = "knowbench"
    assert (await look()).status_code == 403
    state["service"] = "knowfeed"
    await remove_from_web(client, row["material_id"])
    assert (await look()).status_code == 404
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 0
    assert await sql(db, "SELECT count(*) FROM user_data_run_grant") == 0
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 0
    assert await sql(db, "SELECT count(*) FROM outbox_message") == before


async def test_each_line_needs_its_own_evidence_and_current_reference(
    db, world, monkeypatch
):
    complete(monkeypatch)
    material, version, table = await world.publish("600519.SH", 1500, 300, 1300)
    [entry] = await world.lib.add_public_references(
        "knowfeed", material.id, 1, [("alice", "supply:1")]
    )
    item = HandoffItem(
        handoff=report_origin().handoff,
        subject="alice",
        item_ref="supply:1",
        material_id=material.id,
        version_no=1,
        sha256=version.sha256,
        kinds=("pages", "table"),
    )

    async def checked(request=item):
        result = await world.runs.handoff_readings("knowfeed", request)
        assert result.matches(request)
        assert result.readings["pages"].state == "missing"
        return result.readings["table"]

    ok = await checked()
    assert ok.state == "ready" and ok.rendition_no == 1 and ok.sha256 == table.sha256
    assert ok.operation == await sql(
        db, "SELECT operation FROM reading_attempt WHERE rendition_id=:r", r=table.id
    )
    key = FactKeyModel(
        kind="facts", subject="600519.SH", codes=["IS.REVENUE"], period_end=Y2025
    )
    wanted = item.model_copy(update={"facts": key})
    assert (await checked(wanted)).state == "ready"
    for change in (
        dict(consolidation="parent"),
        dict(duration="quarter"),
        dict(period_end=Y2024.replace(year=2023)),
    ):
        gap = await checked(
            item.model_copy(update={"facts": key.model_copy(update=change)})
        )
        assert gap.reason == "fields" and gap.missing == ("IS.REVENUE",)
    # Approval and a boolean flag cannot replace the recorded checks.
    await sql(
        db,
        "UPDATE user_data_rendition SET detail=detail-'quality' WHERE id=:r",
        r=table.id,
    )
    evidence = await checked()
    assert (evidence.state, evidence.reason) == ("review", "evidence")
    await sql(db, "UPDATE user_data_holding SET ended_at=now() WHERE id=:k", k=entry.id)
    with pytest.raises(UserDataError, match="handoff"):
        await checked()
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 0
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 1


@pytest.mark.parametrize("ok", [False, True])
async def test_failed_and_missing_balance_do_not_override_other_fields(world, ok):
    material, version, _ = await world.publish("600519.SH", 1500, 300, 1300, ok=ok)
    await world.lib.add_public_references(
        "knowfeed", material.id, 1, [("alice", "supply:1")]
    )
    item = HandoffItem(
        handoff=report_origin().handoff,
        subject="alice",
        item_ref="supply:1",
        material_id=material.id,
        version_no=1,
        sha256=version.sha256,
        kinds=("table",),
    )
    result = await world.runs.handoff_readings("knowfeed", item)
    assert result.readings["table"].reason == "balance"
    key = FactKeyModel(
        kind="facts",
        subject="600519.SH",
        codes=["BS.TOTAL_ASSETS"],
        duration="instant",
        period_end=Y2025,
    )
    result = await world.runs.handoff_readings(
        "knowfeed", item.model_copy(update={"facts": key})
    )
    assert result.readings["table"].reason == "balance"
    key = FactKeyModel(
        kind="facts", subject="600519.SH", codes=["IS.REVENUE"], period_end=Y2025
    )
    result = await world.runs.handoff_readings(
        "knowfeed", item.model_copy(update={"facts": key})
    )
    assert result.readings["table"].state == "ready"


async def test_resolution_cannot_bypass_a_missing_whole_table_or_field_check(db):
    from test_fact_resolution_db import by_year, need, report_with_facts
    from test_user_resolution_db import World, annual

    owner = World(db)
    await report_with_facts(owner, 2025, {2025: 130})
    # The single mapped income field is independently verifiable. A whole table is not.
    fields = by_year(await owner.resolve([need()]))
    assert fields[2025].status == "resolved"
    [report] = (await owner.resolve([annual(count=1, reading="table")])).items
    assert (report.status, report.reason) == ("awaiting_reading", "reading_missing")
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 0


async def test_resolution_and_confirmation_can_only_use_verified_facts(db):
    from test_fact_resolution_db import by_year, need, report_with_facts
    from test_user_resolution_db import ALICE, World

    owner = World(db)
    await report_with_facts(owner, 2025, {2025: 130})
    await sql(
        db, "UPDATE user_data_rendition SET detail=detail-'quality' WHERE kind='table'"
    )
    result = await owner.resolve([need()])
    item = by_year(result)[2025]
    assert (item.status, item.reason) == ("awaiting_reading", "reading_missing")
    assert len(item.candidates) == 1 and not item.chosen
    detail = await owner.resolver.review.detail(
        ALICE, result.id, 1, result.items.index(item), owner.clock()
    )
    assert detail.editions[0].progress.state == "review"
    assert detail.editions[0].progress.reason == "evidence"
    with pytest.raises(UserDataError) as error:
        await owner.resolver.confirm(
            ALICE,
            "knowbench",
            "description",
            [{"key": item.key.as_dict(), "need_key": "revenue"}],
            {},
            resolution_id=result.id,
            revision=result.revision,
        )
    assert error.value.code == "outside_resolution"
    assert await sql(db, "SELECT count(*) FROM user_data_confirmation") == 0
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 0
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 1
