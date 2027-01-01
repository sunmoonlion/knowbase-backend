"""Exercise receipt, publication and edition separately in a migrated schema."""

import asyncio
from dataclasses import replace
from datetime import date
from uuid import uuid4

import pytest
from original_sample import report_origin
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_public_originals_db import REPORT_2025
from test_public_originals_db import open_world as open_world
from test_user_data import CSV

from app.domain.original_evidence import Origin
from app.domain.user_data import UserDataError
from app.domain.user_library import Description


async def send(world, origin, channel="archive", *, data=CSV, desc=REPORT_2025):
    return await world.lib.deliver_public_with_receipt(
        "knowfeed",
        channel,
        "entry-117",
        "资料.csv",
        data,
        desc,
        origin=origin,
        source_url=f"https://{channel}.example.test/117",
    )


async def test_release_concurrent_relays_correction_and_stale_arrival(db, open_world):
    a, b = await asyncio.gather(
        send(open_world, report_origin(), "primary"),
        send(open_world, report_origin(handoff=uuid4()), "relay"),
    )
    assert a[1].id == b[1].id and a[0].id == b[0].id and a[2] != b[2]
    await open_world.lib.add_public_references(
        "knowfeed", a[0].id, 1, [("alice", "r1")]
    )
    changed = CSV + b"11,22\n"
    revised = replace(REPORT_2025, disclosed_on=date(2026, 6, 1))
    fix = await send(open_world, report_origin(revision=2), data=changed, desc=revised)
    assert fix[2] and fix[0].id == a[0].id and fix[1].version_no == 2
    late = await send(open_world, report_origin(handoff=uuid4()), "third")
    assert late[1].id == a[1].id and not late[2] and late[0].current_version == 2
    replay = await send(open_world, report_origin(), "primary")
    assert replay[1].id == late[1].id and not replay[2]
    assert await sql(db, "select count(*) from knowledge_arrival") == 4
    assert await sql(db, "select count(*) from user_data_version") == 2
    assert (
        await sql(
            db, "select count(*) from reading_correction where owner_subject='alice'"
        )
        == 1
    )
    assert (
        await sql(
            db,
            "select count(*) from outbox_message where topic='reading.correction.v1'",
        )
        == 1
    )
    assert await sql(db, "select count(*) from user_data_read") == 0
    page = await open_world.lib.sources("alice", a[0].id, 1, None, 0)
    assert {r.channel for r in page.sources} == {"primary", "relay", "third"}
    assert {r.revision for r in page.sources} == {"1"}
    assert page.corrected and not page.more
    for actor, edition in [("alice", 2), ("bob", 1)]:
        with pytest.raises(UserDataError):
            await open_world.lib.sources(actor, a[0].id, edition, None, 0)


async def test_conflicts_retain_evidence_without_grants_or_versions(db, open_world):
    original = report_origin()
    await send(open_world, original)
    changed = CSV + b"3,4\n"
    for proof, reason in [
        (original, "handoff_conflict"),
        (report_origin(handoff=uuid4()), "conflicting_content"),
        (report_origin(revision=3), "unconfirmed_change"),
        (
            report_origin(handoff=uuid4()).model_copy(update={"evidence": None}),
            "missing_evidence",
        ),
        (
            report_origin(handoff=uuid4()).model_copy(
                update={"publication": "distinct"}
            ),
            "identity_conflict",
        ),
    ]:
        for _ in range(2):
            with pytest.raises(UserDataError) as exc:
                await send(open_world, proof, data=changed)
            assert (exc.value.status, exc.value.code) == (409, "original_review")
        key = await sql(
            db,
            "select object_key from knowledge_arrival where reason=:reason",
            reason=reason,
        )
        assert await open_world.lib.objects.get(key) == changed
    assert (
        await sql(db, "select count(*) from knowledge_arrival where decision='review'")
        == 5
    )
    assert await sql(db, "select count(*) from user_data_version") == 1
    assert await sql(db, "select count(*) from user_data_holding") == 1


async def test_different_edition_or_issuer_same_channel_and_bytes(db, open_world):
    m, _, _ = await send(open_world, report_origin())
    abstract = replace(REPORT_2025, edition="summary")
    other, _, _ = await send(open_world, report_origin(handoff=uuid4()), desc=abstract)
    separate, _, _ = await send(open_world, report_origin("independent"))
    assert len({m.id, other.id, separate.id}) == 3


async def test_bulletin_scopes_and_missing_session(db, open_world):
    dims = {"market": "市场甲", "series": "果品到货", "business_date": "2026-11-18"}
    desc = Description(doc_type="other_text")

    async def bulletin(publisher, issue, session=None):
        return await send(
            open_world,
            Origin(
                handoff=uuid4(),
                kind="bulletin",
                issuer=publisher,
                publication=issue,
                revision="n1",
                evidence="archive/sheet",
                dimensions={**dims, **({"session": session} if session else {})},
            ),
            desc=desc,
        )

    with pytest.raises(UserDataError):
        await bulletin("market-a", "15")
    assert await sql(db, "select reason from knowledge_arrival") == "missing_session"
    first, _, _ = await bulletin("market-a", "15", "上午")
    second, _, _ = await bulletin("market-a", "16", "下午")
    third, _, _ = await bulletin("market-b", "15", "上午")
    assert len({first.id, second.id, third.id}) == 3
    with pytest.raises(UserDataError):
        await bulletin("market-a", "15", "夜场")
    assert await sql(db, "select count(*) from user_data_item") == 3
