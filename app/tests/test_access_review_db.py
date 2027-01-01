"""A referral never confers the right to see the contents of a user's file."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import test_user_facts_db as facts
from intake_support import place_file
from reading_support import choose, claim
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_index_cases_db import browser
from test_origin_review_db import assigned
from test_user_facts_db import world as world

from app.application.dto.data_desk import Change, DeskResult, Queue
from app.application.errors.exceptions import NotFoundError
from app.domain.processing_order import FACTS_VERSION
from app.domain.security.staff_policy import VERSION
from app.infrastructure.repositories import auth_user
from app.infrastructure.repositories import data_desk as desk

ROOT = "http://knowbase/api/admin/v1/user-data"
AUDIT = "knowbase.audit"


async def problem(db, world, monkeypatch, *, base=None):
    m, v = await place_file(
        db, world.lib, "alice", "private.pdf", b"%PDF-1.7\nprivate", base=base
    )
    n = v.version_no
    await world.lib.consent_processing(
        "alice", m.id, n, await choose(world.lib, "alice", m.id, n, "table")
    )
    grant = await claim(world.runs, m.id, "table", version=n)
    await world.runs.write_facts(
        "knowfeed", grant.id, FACTS_VERSION, facts.statements(1500, 300, 1300, ok=False)
    )
    case, actor = await quality_case(db, monkeypatch)
    return case, actor, m, grant


async def quality_case(db, monkeypatch):
    case, actor = await assigned(db, monkeypatch, "reading_quality")
    monkeypatch.setattr(
        desk, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )
    return case, actor


async def person(example, name="auditor", role=AUDIT):
    account = await auth_user.SqlUserDirectory().upsert(
        issuer=example.issuer,
        subject=name,
        organization="sunmoon-staff",
        surface="admin",
        username=name,
        email=None,
        display_name=name,
        roles=[role],
        scopes=[],
    )
    return example.model_copy(
        update=dict(
            subject=name,
            actor_id=account["id"],
            session_epoch=account["session_epoch"],
            roles=(role,),
        )
    )


async def operate(actor, cmd):
    async def verify(target):
        assert target == actor.actor_id
        return actor

    return await desk.process(
        DeskResult(
            app="knowbase",
            assigned=actor.roles,
            current=actor.roles[0],
            operator=actor.actor_id,
            at=datetime.now(UTC),
            policy=VERSION,
            nonce="a" * 32,
        ),
        cmd,
        verify,
    )


async def refer(db, actor, case):
    command = dict(operation=str(uuid4()), revision=2, reason="correction")
    async with browser(db, actor) as client:
        path = f"{ROOT}/cases/{case}/access-reviews"
        res = await client.post(path, json=command)
        assert res.status_code == 200, res.text
        receipt = res.json()
        assert receipt["operation"] == command["operation"]
        assert receipt["origin"] == str(case)
        assert (await client.get(path + "?revision=2")).json() == receipt
    return UUID(receipt["case"])


async def claim_review(operator, case):
    return await operate(
        operator,
        Change(
            action="claim",
            case_id=case,
            revision=1,
            operation=uuid4(),
            policy=VERSION,
            nonce="a" * 32,
        ),
    )


async def test_referral_conflicts_assignment_and_visible_totals(db, world, monkeypatch):
    case, actor, m, grant = await problem(db, world, monkeypatch)
    auditor = await person(actor)
    alternate = await person(actor, "other")
    review = await refer(db, actor, case)
    mine = actor.model_copy(update={"roles": (AUDIT,)})
    available = Queue(action="queue", view="available", policy=VERSION, nonce="a" * 32)
    for excluded in (actor, mine):
        assert (await operate(excluded, available)).count == 0
        with pytest.raises(NotFoundError):
            await claim_review(excluded, review)
    assert (await operate(auditor, available)).count == 1
    results = await asyncio.gather(
        *(claim_review(p, review) for p in (auditor, alternate)), return_exceptions=True
    )
    assert sum(isinstance(r, DeskResult) for r in results) == 1, results
    chosen, other = (
        (auditor, alternate)
        if isinstance(results[0], DeskResult)
        else (alternate, auditor)
    )
    async with browser(db, other) as client:
        assert (await client.get(ROOT + "/access-reviews")).json()["items"] == []
        assert (
            await client.post(
                f"{ROOT}/access-reviews/{review}/lookup", json={"revision": 2}
            )
        ).status_code == 404
    async with browser(db, chosen) as client:
        line = (await client.get(ROOT + "/access-reviews")).json()["items"]
        assert len(line) == 1 and line[0]["case"] == str(review)
        assert line[0]["bytes_used"] == len(b"%PDF-1.7\nprivate")
        assert "alice" not in str(line) and "private.pdf" not in str(line)
        path = f"{ROOT}/access-reviews/{review}/lookup"
        assert (
            await client.post(path, json={"revision": 2, "owner": "alice"})
        ).status_code == 422
        res = await client.post(path, json={"revision": 2})
        assert res.status_code == 200, res.text
        assert m.id in res.text and grant.id in res.text
        [binding] = [i for i in res.json()["items"] if i["kind"] == "binding"]
        assert binding["allowed"] == "table"
        assert binding["rule"] == FACTS_VERSION and binding["operation"]
        assert any(
            i["kind"] == "permission"
            and i["operation"] == binding["operation"]
            and i["allowed"] == "table"
            for i in res.json()["items"]
        )
        assert not any(
            term in res.text
            for term in ("private.pdf", "alice", "%PDF", "600519", "object_key")
        )
        await desk.release_revoked(chosen, ("knowbase.intake",))
        assert (await client.post(path, json={"revision": 2})).status_code == 404
        assert (await client.get(ROOT + "/access-reviews")).json()["items"] == []
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 0


async def test_reading_trail_is_not_a_grant_and_cursor_stays_in_the_case(
    db, world, monkeypatch
):
    case, actor, m, grant = await problem(db, world, monkeypatch)
    reviewer = await person(actor)
    review = await refer(db, actor, case)
    await claim_review(reviewer, review)
    path = f"{ROOT}/access-reviews/{review}/lookup"
    base = {"revision": 2}
    ref = "private-work-title"
    async with browser(db, reviewer) as c:

        async def find(**extra):
            response = await c.post(path, json={**base, **extra})
            assert response.status_code == 200, response.text[:200]
            assert ref not in response.text and "alice" not in response.text
            return response.json()

        initial = await find()
        assert {e["kind"] for e in initial["items"]} == {"permission", "binding"}
        assert not (await find(by="material", match=str(uuid4())))["items"]
        assert (await find(by="material", match=m.id))["items"] == initial["items"]
        assert (await c.post(path, json={"revision": 1})).status_code == 409
        await sql(
            db,
            """UPDATE user_data_run_grant SET revoked_at=now(),
             revoke_reason='withdrawn',ref=:ref WHERE id=:id""",
            ref=ref,
            id=grant.id,
        )
        await sql(
            db,
            """
          INSERT INTO user_data_read(id,at,owner_subject,app,item_id,version_no,sha256,
             reader,operation,grant_id,beneficiary,reader_role)
          SELECT gen_random_uuid(),now()-interval '1 minute','alice','knowfeed',:item,
            CASE WHEN n=508 THEN NULL WHEN n=509 THEN 2 ELSE 1 END,repeat('1',64),
            'not-a-customer',CASE WHEN n=507 THEN 'check' ELSE 'content' END,
            :grant,CASE WHEN n=510 THEN 'bob' ELSE 'alice' END,'machine'
          FROM generate_series(1,510) n""",
            item=m.id,
            grant=grant.id,
        )
        records = []
        cursor = None
        while True:
            result = await find(by="task", match=ref, after=cursor, limit=47)
            records.extend(result["items"])
            cursor = result["after"]
            if not cursor:
                break
            assert cursor == records[-1]["id"] and len(records) < 600
        assert len(records) == len({e["id"] for e in records}) == 508
        assert {e["current"] for e in records} == {"ended"}
        assert sum(e["kind"] == "check" for e in records) == 1
        assert sum(e["kind"] == "read" for e in records) == 506
        assert (await find(by="authorization", match=grant.id))["items"] == records[:20]
        receipt = next(e for e in records if e["kind"] == "read")
        assert (await find(by="call", match=receipt["id"]))["items"] == [receipt]
        assert (
            await c.post(
                path,
                json=dict(revision=2, after=receipt["id"], by="task", match="other"),
            )
        ).status_code == 404
        old = await sql(db, "SELECT id FROM user_data_read WHERE version_no IS NULL")
        [unverified] = (await find(by="call", match=str(old)))["items"]
        assert (
            unverified["missing"]
            and unverified["version"] is None
            and not unverified["authorization"]
        )
        assert await sql(db, "SELECT count(*) FROM user_data_read") == 510


async def test_review_resolution_original_number_and_no_rewrite(db, world, monkeypatch):
    case, actor, _, _ = await problem(db, world, monkeypatch)
    auditor = await person(actor)
    review = await refer(db, actor, case)
    await claim_review(auditor, review)
    path = f"{ROOT}/access-reviews/{review}/resolution"
    report = dict(operation=str(uuid4()), revision=2, outcome="incomplete")
    lookup = ROOT + "/access-reviews/resolution"
    async with browser(db, auditor) as c:
        assert (
            await c.get(lookup, params=dict(operation=report["operation"]))
        ).status_code == 404
        replies = await asyncio.gather(*(c.post(path, json=report) for _ in range(2)))
        assert replies[0].status_code == 200 and replies[0].json() == replies[1].json()
        saved = await c.get(lookup, params=dict(operation=report["operation"]))
        assert saved.json() == replies[0].json()
        assert (
            await c.get(path, params=dict(operation=report["operation"]))
        ).status_code == 405
    async with browser(db, await person(actor, "second")) as other:
        assert (
            await other.get(lookup, params=dict(operation=report["operation"]))
        ).status_code == 404
    async with browser(db, auditor) as c:
        assert (
            await c.post(path, json={**report, "outcome": "confirmed"})
        ).status_code == 409
        assert (await c.get(ROOT + "/access-reviews")).json()["items"] == []
    async with browser(db, actor) as c:
        result = await c.get(f"{ROOT}/cases/{case}/access-reviews?revision=2")
        assert result.json()["outcome"] == "incomplete"
        assert (
            await c.get(lookup, params=dict(operation=report["operation"]))
        ).status_code == 403
    assert (
        await sql(db, "SELECT count(*) FROM data_case_event WHERE kind='resolved'") == 1
    )
    assert await sql(db, "SELECT count(*) FROM data_case WHERE closed_at IS NULL") == 1


async def test_versioned_personal_reads_follow_only_the_recorded_holding(
    db, world, monkeypatch
):
    case, actor, item, _ = await problem(db, world, monkeypatch)
    reviewer = await person(actor)
    review = await refer(db, actor, case)
    await claim_review(reviewer, review)
    holding = await sql(
        db,
        "SELECT id FROM user_data_holding WHERE item_id=:item AND subject='alice'",
        item=item.id,
    )
    for pin in (holding, uuid4()):
        await sql(
            db,
            """
            INSERT INTO user_data_read(id,at,owner_subject,app,item_id,version_no,
                sha256,reader,operation,reading)
            VALUES (gen_random_uuid(),now(),'alice','knowbase',:item,1,repeat('1',64),
              'alice','rendition',
              jsonb_build_object('holding',CAST(:h AS text),'kind','facts'))
        """,
            item=item.id,
            h=str(pin),
        )
    async with browser(db, reviewer) as c:
        path = f"{ROOT}/access-reviews/{review}/lookup"
        first = (await c.post(path, json={"revision": 2})).json()["items"]
        rows = [e for e in first if e["purpose"] == "rendition"]
        assert len(rows) == 2 and sum(r["missing"] for r in rows) == 1
        [actual] = [r for r in rows if r["authorization"] == str(holding)]
        assert actual["allowed"] == "facts" and actual["basis"] == "upload"
        assert actual["current"] == "active" and actual["transfer"] == "denied"
        await sql(
            db,
            "UPDATE user_data_holding SET ended_at=now(),end_reason='revoked' "
            "WHERE id=:id",
            id=holding,
        )
        second = (
            await c.post(
                path, json=dict(revision=2, by="authorization", match=str(holding))
            )
        ).json()["items"]
        assert len(second) == 2 and all(r["current"] == "ended" for r in second)
        assert actual["id"] in {r["id"] for r in second}
