"""An approved reading is still not permission to search an unindexed version."""

from uuid import UUID

import pytest
from display_support import set_display, withdraw_input
from index_support import publish_indexes
from intake_support import place_file
from reading_support import claim
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_registered_data_functions import world as world

from app.application.ports.knowledge_provider import ProviderTimeoutError
from app.domain.processing_order import TEXT_VERSION
from app.domain.user_data import UserDataError
from app.domain.user_library import PUBLIC_OWNER
from app.domain.user_runs import GrantRequestItem, InputPin


async def public_target(world):
    material, version = await world.publish()
    grant = await world.runs.grant_by_user(
        "alice",
        "knowbench",
        "delegation",
        "task-search",
        [
            GrantRequestItem(
                InputPin(material.id, 1, version.sha256), "public", PUBLIC_OWNER
            )
        ],
    )
    return material, grant


async def test_unindexed_pages_do_not_escape_to_a_function(world, db):
    await public_target(world)
    before = await sql(db, "SELECT count(*) FROM user_data_read")
    assert isinstance(before, int)
    result = await world.facts(
        name="search_evidence", run="task-search", query="渠道库存"
    )
    after = await sql(db, "SELECT count(*) FROM user_data_read")
    assert isinstance(after, int)
    assert (
        result["materials_searched"],
        len(result["passages"]),
        after - before,
    ) == (0, 0, 0)
    assert result["coverage"] == "unavailable"


async def indexed_uploads(world, db, monkeypatch, *, count=2):
    grants = []
    for i in range(count):
        content = f"服务期限\n设备{i}维护期为三年".encode()
        item, version = await place_file(
            db, world.lib, "alice", f"contract{i}.txt", content, process=True
        )
        grant = await claim(world.runs, item.id)
        await world.runs.write_rendition(
            "knowfeed",
            grant.id,
            "text",
            TEXT_VERSION,
            content,
        )
        await set_display(world.lib, "alice", item.id, "knowbench")
        grants.append(
            await world.runs.grant_by_user(
                "alice",
                "knowbench",
                "delegation",
                "warranty",
                [
                    GrantRequestItem(
                        InputPin(item.id, 1, version.sha256), "display", "app:knowbench"
                    )
                ],
            )
        )
    return grants, await publish_indexes(db, monkeypatch)


async def test_hybrid_search_records_only_returned_slice_and_does_not_expand_scope(
    world, db, monkeypatch
):
    grants, provider = await indexed_uploads(world, db, monkeypatch)
    q = dict(name="search_evidence", run="warranty", query="维护期", top_k=1)
    result = await world.facts(**q)
    assert (result["method"], result["coverage"], result["materials_searched"]) == (
        "hybrid",
        "complete",
        2,
    )
    [hit] = result["passages"]
    assert hit["source"]["page"] is None and hit["source"]["line"] == 2
    assert hit["snippet"].endswith("维护期为三年")
    assert provider.calls == [(["dataset-1"], ["document-1", "document-2"], 1)]
    receipt = await sql(
        db, "SELECT reading FROM user_data_read WHERE reader LIKE 'function:%'"
    )
    assert (
        receipt
        and receipt["kind"] == "passages"
        and receipt["positions"]
        == [dict(page=None, line=2, start=0, end=len(hit["snippet"]))]
    )
    scope = await sql(db, "SELECT scope FROM evidence_lookup")
    assert scope and len(scope) == 2 and "维护期" not in str(scope)
    other = await world.facts(**q, sub="bob")
    assert other["coverage"] == "no_scope" and len(provider.calls) == 1
    missing = await world.facts(**{**q, "query": "延期"})
    assert missing["coverage"] == "complete" and missing["passages"] == []
    assert (
        await sql(
            db, "SELECT count(*) FROM user_data_read WHERE reader LIKE 'function:%'"
        )
        == 1
    )
    await withdraw_input(world.runs, "alice", grants[0])
    limited = await world.facts(**q)
    assert limited["materials_searched"] == 1 and len(provider.calls[-1][1]) == 1


@pytest.mark.parametrize(
    "fault", ["foreign", "forged", "revoked", "timeout", "dataset"]
)
async def test_bad_provider_scope_or_late_revocation_cannot_release_passages(
    world, db, monkeypatch, fault
):
    [grant], provider = await indexed_uploads(world, db, monkeypatch, count=1)

    async def interrupt():
        if fault == "revoked":
            await withdraw_input(world.runs, "alice", grant)
        if fault == "timeout":
            raise ProviderTimeoutError("unknown")

    def respond(rows):
        if fault == "foreign":
            rows[0]["document_id"] = "not-in-this-run"
        elif fault == "forged":
            rows[0]["content"] = "不属于原文的段落"
        elif fault == "dataset":
            rows[0]["content"] = "维护"
            rows[0]["dataset_id"] = "wrong"
        return rows

    provider.during = interrupt
    provider.respond = respond
    outcome = await world.facts(name="search_evidence", run="warranty", query="维护期")
    if fault == "forged":
        assert outcome["coverage"] == "partial" and not outcome["passages"]
    else:
        assert "error" in outcome
    assert len(provider.calls) == 1
    assert (
        await sql(
            db, "SELECT count(*) FROM user_data_read WHERE reader LIKE 'function:%'"
        )
        == 0
    )
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 1
    key = await sql(db, "SELECT call_id FROM evidence_lookup")
    if fault == "timeout":
        assert isinstance(key, UUID)
        assert await sql(db, "SELECT state FROM evidence_lookup") == "unconfirmed"
        with pytest.raises(UserDataError, match="original function call"):
            await world.runs.search_evidence(
                "knowbench", "alice", key, [(grant, grant.items[0])], "另一问题", 1
            )
        assert len(provider.calls) == 1
