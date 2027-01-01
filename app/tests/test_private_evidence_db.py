"""Private-case evidence. The current duty alone cannot open a file."""

import asyncio
from uuid import UUID, uuid4

import pytest
from test_access_review_db import ROOT, claim_review, person, problem
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_index_cases_db import browser
from test_user_facts_db import world as world

from app.application.errors.exceptions import NotFoundError
from app.infrastructure.repositories.data_desk import release_revoked
from app.interfaces.endpoints import private_evidence as endpoint


@pytest.mark.asyncio
async def test_duty_does_not_confer_a_private_read(db, world, monkeypatch):
    case, actor, m, _ = await problem(db, world, monkeypatch)
    path = f"{ROOT}/cases/{case}/evidence"
    async with browser(db, actor) as client:
        offered = await client.get(path, params=dict(revision=2))
        assert offered.status_code == 200, offered.text
        assert offered.json() == {"eligible": False}
        assert "private.pdf" not in offered.text
        assert str(m.id) not in offered.text
        result = await client.post(
            path,
            json=dict(
                revision=2,
                operation=str(uuid4()),
                purpose="correction",
                minutes=10,
                version=1,
                fields={"original": str(uuid4())},
            ),
        )
        assert result.status_code == 403


READ = ("knowbase.evidence",)
WITH_EXPORT = (*READ, "knowbase.evidence_export")
REVIEW = "knowbase.evidence_review"


def command(**kwargs):
    return dict(revision=2, operation=str(uuid4()), **kwargs)


async def active(db, world, monkeypatch, *, allow=True):
    case, actor, material, _ = await problem(db, world, monkeypatch)
    path = f"{ROOT}/cases/{case}/evidence"

    async def same(request):
        return actor

    monkeypatch.setattr(endpoint, "recheck_admin_access", same)
    async with browser(db, actor, qualifications=WITH_EXPORT) as client:
        res = await client.get(path, params={"revision": 2})
        assert res.status_code == 200, res.text
        options = res.json()
        assert options["eligible"] and options["request"] is None
        assert options["material"] == material.id
        assert set(options["fields"]) == {"source", "original", "table"}
        app = command(
            purpose="appeal",
            minutes=15,
            version=1,
            fields=options["fields"],
            export=True,
        )
        fake = dict(app, fields={"table": str(uuid4())})
        assert (await client.post(path, json=fake)).status_code == 409
        assert (await client.post(path, json=dict(app, version=2))).status_code == 409
        resp = await client.post(path, json=app)
        assert resp.status_code == 200, resp.text
        item = resp.json()
        assert item["state"] == "pending"
        key = item["case"]
        assert (await client.post(path, json=app)).json()["case"] == key
        assert (await client.post(path, json=dict(app, minutes=1))).status_code == 409
        assert (
            await client.post(path, json=dict(app, operation=str(uuid4())))
        ).status_code == 409
    reviewer = await person(actor, "reviewer", REVIEW)
    with pytest.raises(NotFoundError):
        await claim_review(actor.model_copy(update={"roles": (REVIEW,)}), UUID(key))
    await claim_review(reviewer, UUID(key))
    url = f"{ROOT}/evidence/{key}"
    async with browser(db, reviewer, library=world.lib) as client:
        res = await client.get(url + "/review?revision=2")
        assert res.status_code == 200 and res.json()["application"] == app
        assert not any(
            x in res.text for x in ("private.pdf", "alice", "%PDF", "object_key")
        )
        evaluation = (
            command(
                outcome="approve",
                fields=["table"],
                minutes=5,
                reason="narrowed",
                export=True,
            )
            if allow
            else command(outcome="return", reason="wrong_scope")
        )
        assert (
            await client.post(
                url + "/review",
                json=command(
                    outcome="approve", fields=["table"], minutes=16, reason="narrowed"
                ),
            )
        ).status_code == 403
        response = await client.post(url + "/review", json=evaluation)
        assert response.status_code == 200, response.text
        assert response.json()["state"] == ("approved" if allow else "returned")
        repeated = await client.post(url + "/review", json=evaluation)
        assert repeated.status_code == 200, repeated.text
        assert repeated.json()["decision"] == response.json()["decision"]
        op = evaluation["operation"]
        result = await client.get(f"{ROOT}/evidence/receipts/{op}")
        assert result.status_code == 200
        assert result.json()["request"]["case"] == key
        assert (
            await client.get(f"{ROOT}/evidence/receipts/{app['operation']}")
        ).status_code == 404
        check = command(approval=op, field="table", action="view")
        assert (await client.post(url + "/access", json=check)).status_code == 403
    return actor, reviewer, path, url, check


async def test_narrow_scope_recheck_export_receipt_and_stop(db, world, monkeypatch):
    actor, reviewer, path, url, check = await active(db, world, monkeypatch)
    async with browser(db, actor, qualifications=READ, library=world.lib) as client:
        assert (
            await client.post(url + "/access", json=dict(check, field="original"))
        ).status_code == 403
        assert (
            await client.post(url + "/access", json=dict(check, approval=str(uuid4())))
        ).status_code == 403
        export = dict(check, action="export", operation=str(uuid4()))
        assert (await client.post(url + "/access", json=export)).status_code == 403
        assert await sql(db, "SELECT count(*) FROM evidence_access") == 0
        read = await client.post(url + "/access", json=check)
        assert read.status_code == 200, read.text
        assert "no-store" in read.headers["cache-control"]
        assert read.json()["content"] and not read.json()["filename"]
        reply = await client.post(url + "/access", json=check)
        assert reply.status_code == 409 and "content" not in reply.json()
        receipt = await client.get(f"{ROOT}/evidence/receipts/{check['operation']}")
        assert receipt.json()["access"] == read.json()["receipt"]
        assert "content" not in receipt.json()
        assert await sql(db, "SELECT count(*) FROM evidence_access") == 1
    async with browser(
        db, actor, qualifications=WITH_EXPORT, library=world.lib
    ) as client:
        data = await client.post(url + "/access", json=export)
        assert data.status_code == 200, data.text
        assert data.json()["filename"].endswith(".json")
        stop = command(reason="completed")
        ended = await client.post(url + "/end", json=stop)
        assert ended.status_code == 200, ended.text
        assert ended.json()["state"] == "ended"
        assert (await client.post(url + "/end", json=stop)).json()[
            "ended"
        ] == ended.json()["ended"]
        assert (
            await client.post(url + "/access", json=dict(check, operation=str(uuid4())))
        ).status_code == 403
        assert await sql(db, "SELECT count(*) FROM evidence_access") == 2
        assert await sql(db, "SELECT count(*) FROM user_data_read") == 0


async def test_return_then_apply_again_and_revoke_extra_qualification(
    db, world, monkeypatch
):
    actor, _, path, url, check = await active(db, world, monkeypatch, allow=False)
    async with browser(db, actor, qualifications=READ, library=world.lib) as client:
        assert (await client.post(url + "/access", json=check)).status_code == 403
        scope = (await client.get(path + "?revision=2")).json()
        assert scope["request"]["state"] == "returned"
        ask = command(
            purpose="security",
            version=1,
            fields={"source": scope["fields"]["source"]},
            minutes=2,
        )
        request = await client.post(path, json=ask)
        assert request.status_code == 200, request.text
        await release_revoked(actor, ("knowbase.intake",))
        result = (await client.get(path + "?revision=2")).json()["request"]
        assert result["state"] == "ended" and result["ended"]["reason"] == "revoked"
        assert (
            await sql(
                db,
                "SELECT count(*) FROM data_case "
                "WHERE source_state='evidence_review' AND closed_at IS NULL",
            )
            == 0
        )
        assert await sql(db, "SELECT count(*) FROM evidence_access") == 0


async def test_in_flight_revocation_never_delivers_the_loaded_part(
    db, world, monkeypatch
):
    actor, reviewer, path, url, check = await active(db, world, monkeypatch)
    loaded = asyncio.Event()
    release = asyncio.Event()

    async def paused(request):
        loaded.set()
        await release.wait()
        return actor

    monkeypatch.setattr(endpoint, "recheck_admin_access", paused)
    async with browser(db, actor, qualifications=READ, library=world.lib) as client:
        read = asyncio.create_task(client.post(url + "/access", json=check))
        try:
            await asyncio.wait_for(loaded.wait(), 5)
            async with browser(db, reviewer) as other:
                stopped = await other.post(url + "/end", json=command(reason="risk"))
                assert stopped.status_code == 200, stopped.text
        finally:
            release.set()
        response = await read
        assert response.status_code == 403
        assert "content" not in response.json()
        assert await sql(db, "SELECT count(*) FROM evidence_access") == 0


@pytest.mark.parametrize("loss", ["expiry", "qualifications", "assignment"])
async def test_inspection_follows_the_specific_approval(db, world, monkeypatch, loss):
    actor, reviewer, path, url, check = await active(db, world, monkeypatch)
    async with browser(
        db, actor, qualifications=WITH_EXPORT, library=world.lib
    ) as client:
        batch = await asyncio.gather(
            *(client.post(url + "/access", json=check) for _ in range(2))
        )
        assert sorted(r.status_code for r in batch) == [200, 409]
        assert sum("content" in r.json() for r in batch) == 1
        if loss == "expiry":
            await sql(
                db,
                """UPDATE private_evidence
              SET decided_at=clock_timestamp()-interval '2 minutes',
                  expires_at=clock_timestamp()-interval '1 minute'""",
            )
            state = (await client.get(path + "?revision=2")).json()
            assert state["request"]["state"] == "expired"
        elif loss == "qualifications":
            await release_revoked(actor, ("knowbase.intake",))
            # A later reassignment of the qualification cannot reopen the old grant.
            await release_revoked(actor, ("knowbase.intake", *WITH_EXPORT))
            assert (await client.get(path + "?revision=2")).json()["request"][
                "state"
            ] == "ended"
        else:
            await sql(
                db,
                """UPDATE data_case SET revision=revision+1,assignee=NULL,
              assigned_epoch=NULL WHERE duty='knowbase.intake'""",
            )
            assert (await client.get(path + "?revision=2")).status_code == 404
            assert (
                await sql(
                    db,
                    "SELECT count(*) FROM private_evidence WHERE ended_at IS NOT NULL",
                )
                == 1
            )
        next_part = dict(check, operation=str(uuid4()), part=1)
        res = await client.post(url + "/access", json=next_part)
        assert res.status_code in (403, 404)
        assert "content" not in res.json()
        assert await sql(db, "SELECT count(*) FROM evidence_access") == 1


async def test_request_does_not_allow_a_second_authorization_or_hidden_fields(
    db, world, monkeypatch
):
    actor, reviewer, path, url, check = await active(
        db, world, monkeypatch, allow=False
    )
    async with browser(db, actor, qualifications=READ, library=world.lib) as client:
        scope = (await client.get(path + "?revision=2")).json()
        ask = command(
            purpose="security",
            version=1,
            fields={"source": scope["fields"]["source"]},
            minutes=2,
        )
        assert (await client.post(path, json=dict(ask, export=True))).status_code == 403
        results = await asyncio.gather(
            *(
                client.post(path, json=dict(ask, operation=str(uuid4())))
                for _ in range(2)
            )
        )
        assert sorted(x.status_code for x in results) == [200, 409]
        item = next(x.json() for x in results if x.status_code == 200)
        key = item["case"]
        await claim_review(reviewer, UUID(key))
        base = f"{ROOT}/evidence/{key}"
        async with browser(db, reviewer) as other:
            vote = command(
                outcome="approve", reason="necessary", fields=["source"], minutes=2
            )
            for grant in (dict(vote, export=True), dict(vote, fields=["original"])):
                assert (
                    await other.post(base + "/review", json=grant)
                ).status_code == 403
            assert (await other.post(base + "/review", json=vote)).status_code == 200
        query = dict(check, approval=vote["operation"], field="source")
        result = await client.post(base + "/access", json=query)
        assert result.status_code == 200 and "sha256" in result.json()["content"]
        assert "private" not in result.text and "alice" not in result.text
        assert (
            await client.post(url + "/access", json=dict(query, operation=str(uuid4())))
        ).status_code == 403
        assert await sql(db, "SELECT count(*) FROM evidence_access") == 1
