"""Compare the published unit and evidence across identical files."""

from uuid import uuid4

import pytest
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_knowledge_identity_db import send
from test_public_originals_db import open_world as open_world
from test_user_data import CSV

from app.domain.original_evidence import Origin
from app.domain.user_data import UserDataError
from app.domain.user_library import Description

TEXT = Description(doc_type="other_text")
TABLE = Description(doc_type="other_table")


def proof(number: str, *, kind="publication", issuer="institute", **evidence) -> Origin:
    return Origin.model_validate(
        dict(
            handoff=uuid4(),
            kind=kind,
            issuer=issuer,
            publication=number,
            revision="1",
            evidence=f"archive/{number}",
        )
        | evidence
    )


async def test_observation_identifies_a_measurement_not_the_clock_or_value(
    db, open_world
):
    async def record(number, timestamp, method, **changes):
        terms = dict(
            object="station-7",
            metric="air temperature",
            observed_at=timestamp,
            basis=method,
        )
        return await send(
            open_world,
            proof(number, kind="observation", dimensions=terms, **changes),
            desc=TABLE,
        )

    t = "2026-12-31T20:00:00+08:00"
    first, ver, _ = await record("13", t, "instant")
    mean, _, _ = await record("14", t, "mean/PT1H")
    assert mean.id != first.id
    _, alias, created = await record("13", "2026-12-31T12:00:00Z", "instant")
    assert not created and alias.id == ver.id
    with pytest.raises(UserDataError):
        await record("15", "2026-12-31T12:00:00Z", "instant")
    with pytest.raises(UserDataError):
        await record("16", "2026-12-31T12:00:00", "instant")
    seen = await sql(
        db,
        "select evidence from knowledge_arrival where version_id=:v and decision='new'",
        v=ver.id,
    )
    assert isinstance(seen, dict)
    assert seen["origin"]["dimensions"]["observed_at"] == t
    assert seen["terms"]["observed_at"] == "2026-12-31T12:00:00Z"
    assert (
        await sql(db, "select count(*) from knowledge_arrival where decision='review'")
        == 2
    )
    assert await sql(db, "select count(*) from user_data_item") == 2


async def test_issued_erratum_replacement_and_corrected_edition_keep_different_links(
    db, open_world
):
    async def issue(number, **extras):
        return await send(open_world, proof(number, **extras), desc=TEXT)

    item, v1, _ = await issue("S1")
    await open_world.lib.add_public_references(
        "knowfeed", item.id, 1, [("alice", "original")]
    )
    link = dict(publication="S1", revision="1", edition="full", kind="erratum")
    erratum, _, _ = await issue("E", related=link)
    newer, _, _ = await issue("S2", related=link | dict(kind="replaces"))
    assert len({item.id, erratum.id, newer.id}) == 3
    assert await sql(db, "select count(*) from reading_correction") == 0
    _, v2, _ = await send(
        open_world,
        proof("S1", correction=True, corrects="1", revision="2"),
        desc=TEXT,
        data=CSV + b"4,5\n",
    )
    assert v2.version_no == 2 and v2.material_id == item.id
    await open_world.lib.add_public_references(
        "knowfeed", newer.id, 1, [("alice", "new")]
    )
    page = await open_world.lib.sources("alice", newer.id, 1, None, 0)
    relation = page.sources[0].related
    assert relation and relation.model_dump() == link | dict(kind="replaces")
    assert (
        await sql(
            db,
            """SELECT count(*) FROM knowledge_arrival a
               JOIN knowledge_arrival b ON b.id=a.related WHERE b.version_id=:v""",
            v=v1.id,
        )
        == 2
    )
    assert await sql(db, "select count(*) from reading_correction") == 1
    for number, fields in [
        ("E", {}),
        ("E", dict(related=link | dict(kind="replaces"))),
        ("S3", dict(related=link, issuer="other")),
        ("S4", dict(related=link | dict(revision="unknown"))),
        ("S1", dict(related=link)),
    ]:
        with pytest.raises(UserDataError) as caught:
            await issue(number, **fields)
        assert caught.value.code == "original_review"
    assert await sql(db, "select count(*) from user_data_version") == 4
    assert await sql(db, "select count(*) from reading_correction") == 1
    assert await sql(db, "select count(*) from user_data_read") == 0
