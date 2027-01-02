"""The record browser filters the same authorized set for search, detail and totals."""

import asyncio
from uuid import uuid4

import pytest
from intake_support import place_file
from test_access_review_db import ROOT, person, problem
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_index_cases_db import browser
from test_public_originals_db import open_world as open_world
from test_user_data import CSV
from test_user_facts_db import world as world

BASE = ROOT + "/records"


@pytest.mark.asyncio
async def test_filter_and_count_only_assigned_editions(
    db, world, monkeypatch, open_world
):
    case, actor, material, _ = await problem(db, world, monkeypatch)
    hidden, _ = await place_file(
        db, world.lib, "bob", "private.pdf", b"%PDF-1.7\nhidden"
    )
    pub, v1, _ = await open_world.deliver()
    _, v2, _ = await open_world.deliver(content=CSV + b"9,9\n", revision=2)
    async with browser(db, actor) as client:
        result = await client.post(BASE + "/search", json={})
        assert result.status_code == 200, result.text
        body = result.json()
        assert body["total"] == 3
        assert len(body["records"]) == 3
        assert all(
            secret not in result.text
            for secret in ("alice", "private.pdf", "bob", str(hidden.id), v1.object_key)
        )
        private = next(r for r in body["records"] if not r["public"])
        assert (private["case"], private["revision"], private["name"]) == (
            str(case),
            2,
            None,
        )
        for scope in (
            {"q": "private.pdf"},
            {"material": hidden.id},
            {"subject": "alice"},
        ):
            page = await client.post(BASE + "/search", json=scope)
            assert page.json() == {"records": [], "total": 0, "after": None}
        for invalid in (
            {"owner": "alice"},
            {"offset": 0},
            {"category": "other", "doc_type": "annual_report"},
            {"start": "2025-01-02", "end": "2025-01-01"},
        ):
            assert (
                await client.post(BASE + "/search", json=invalid)
            ).status_code == 422
        terms = dict(
            category="disclosure",
            doc_type="annual_report",
            subject="600519.SH",
            start="2025-12-31",
            origin="disclosure",
            limit=1,
        )
        first = (await client.post(BASE + "/search", json=terms)).json()
        assert first["total"] == 2 and first["records"][0]["edition"] == v2.id
        second = (
            await client.post(BASE + "/search", json=dict(terms, after=first["after"]))
        ).json()
        assert second["total"] == 2 and second["records"][0]["edition"] == v1.id
        assert second["after"] is None
        url = BASE + "/" + private["edition"]
        detail = await client.get(url)
        assert (
            detail.status_code == 200 and detail.headers["cache-control"] == "no-store"
        )
        assert all(
            v not in detail.text
            for v in ("alice", "private.pdf", "hidden", v1.object_key)
        )
        assert (await client.get(BASE + "/" + v2.id)).json()["record"][
            "material"
        ] == pub.id
        other = await person(actor, "replacement", "knowbase.intake")
        await sql(
            db,
            "UPDATE data_case SET assignee=:next,"
            "assigned_epoch=:epoch, revision=revision+1 WHERE id=:case",
            case=case,
            next=other.actor_id,
            epoch=other.session_epoch,
        )
        assert (await client.get(url)).status_code == 404
        assert (
            await client.post(BASE + "/search", json={"material": material.id})
        ).json()["total"] == 0
        assert (
            await client.post(BASE + "/search", json={"after": private["edition"]})
        ).status_code == 409
    async with browser(db, other) as client:
        page = await client.post(BASE + "/search", json={"material": material.id})
        assert page.json()["total"] == 1
        await sql(
            db,
            "UPDATE auth_user SET active=false WHERE id=:actor",
            actor=other.actor_id,
        )
        assert (await client.get(url)).status_code in (403, 404)


@pytest.mark.asyncio
async def test_affiliations_require_current_public_version_and_one_operation(
    db, world, monkeypatch, open_world
):
    _, actor, _, _ = await problem(db, world, monkeypatch)
    pub, v1, _ = await open_world.deliver()
    _, v2, _ = await open_world.deliver(content=CSV + b"9,9\n", revision=2)
    async with browser(db, actor) as client:
        options = await client.get(BASE + "/options")
        assert options.status_code == 200
        assert len(options.json()["categories"]) == 7
        private = (
            await client.post(BASE + "/search", json={"origin": "upload"})
        ).json()["records"][0]
        path = BASE + "/" + v2.id + "/classification"
        detail = (await client.get(BASE + "/" + v2.id)).json()
        assert detail["editable"] and len(detail["versions"]) == 2
        cmd = dict(
            revision=detail["description_revision"],
            selection=dict(revision=1, service_industries=["ind_0022"]),
        )
        for key in (v1.id, private["edition"]):
            assert (
                await client.post(
                    BASE + "/" + key + "/classification/preview", json=cmd
                )
            ).status_code in (403, 404, 409)
        for invalid in (
            dict(doc_type="other_table"),
            dict(selection=dict(revision=1, industry="ind_0021")),
        ):
            assert (
                await client.post(path + "/preview", json={**cmd, **invalid})
            ).status_code == 422
        preview = await client.post(path + "/preview", json=cmd)
        assert preview.status_code == 200, preview.text
        op = str(uuid4())
        confirm = dict(
            **cmd,
            operation=op,
            signature=preview.json()["signature"],
            reason="根据公开出处复核",
        )
        results = await asyncio.gather(
            *(client.post(path, json=confirm) for _ in range(2))
        )
        assert all(r.status_code == 200 for r in results), [r.text for r in results]
        assert results[0].json() == results[1].json()
        receipt = await client.get(BASE + "/receipts/" + op)
        assert receipt.json() == results[0].json()
        assert (
            await client.post(path, json={**confirm, "reason": "另一条依据"})
        ).status_code == 409
        assert (
            await client.post(path, json={**confirm, "operation": str(uuid4())})
        ).status_code == 409
        scope = dict(revision=1, choices=[dict(services=["ind_0022"])])
        rows = (
            await client.post(BASE + "/search", json=dict(classification=scope))
        ).json()
        assert [r["edition"] for r in rows["records"]] == [v2.id]
        assert (
            await client.post(
                BASE + "/search", json={"classification": dict(scope, revision=99)}
            )
        ).status_code == 409
        updated = (await client.get(BASE + "/" + v2.id)).json()
        assert updated["record"]["doc_type"] == "annual_report"
        assert updated["record"]["version"] == 2 and len(updated["versions"]) == 2
        assert updated["description_revision"] == cmd["revision"] + 1
        assert updated["history"][0]["operation"] == op
        assert (
            await sql(
                db,
                "SELECT count(*) FROM user_data_material_log "
                "WHERE item_id=:item AND id=:op",
                item=pub.id,
                op=op,
            )
            == 1
        )


@pytest.mark.asyncio
async def test_original_read_requires_live_public_scope_and_proves_one_delivery(
    db, world, monkeypatch, open_world
):
    from app.interfaces.endpoints import governed_editions as routes

    _, actor, _, _ = await problem(db, world, monkeypatch)
    _, v1, _ = await open_world.deliver()
    material, v2, _ = await open_world.deliver(content=CSV + b"9,9\n", revision=2)

    async def live(_):
        return actor

    async with browser(db, actor, library=open_world.lib) as client:
        view = (await client.get(BASE + "/" + v1.id)).json()
        assert {r["edition"]: r["digest"] for r in view["sources"]} == {
            v1.id: v1.sha256,
            v2.id: v2.sha256,
        }
        private = (
            await client.post(BASE + "/search", json={"origin": "upload"})
        ).json()["records"][0]["edition"]
        path = f"{BASE}/{v2.id}/read"
        command = dict(operation=str(uuid4()), field="original", part=0, pin=v2.id)
        for url, body in (
            (f"{BASE}/{private}/read", dict(command, pin=private)),
            (path, dict(command, pin=v1.id)),
            (path, dict(command, field="text")),
        ):
            assert (await client.post(url, json=body)).status_code in (403, 404, 409)
        assert (
            await client.post(path, json=dict(command, action="export"))
        ).status_code == 422
        url = BASE + "/reads/" + str(command["operation"])
        assert (await client.get(url)).status_code == 404
        monkeypatch.setattr(routes, "recheck_admin_access", live)
        reply = await client.post(path, json=command)
        assert reply.status_code == 200, reply.text
        assert "9,9" in reply.json()["content"]
        assert (await client.get(BASE + "/" + v2.id)).json()["read_access"] == "view"
        duplicate = await client.post(path, json=command)
        assert duplicate.status_code == 409 and "9,9" not in duplicate.text
        proof = await client.get(url)
        assert proof.status_code == 200 and "9,9" not in proof.text
        assert proof.json()["edition"] == v2.id and not proof.json().get("content")
        assert (
            await sql(
                db,
                "SELECT count(*) FROM user_data_read WHERE id=:id",
                id=command["operation"],
            )
            == 1
        )

        await sql(
            db,
            "UPDATE user_data_holding SET revoked_versions=ARRAY[2] "
            "WHERE item_id=:item",
            item=material.id,
        )
        closed = dict(command, operation=str(uuid4()))
        denied = await client.post(path, json=closed)
        assert denied.status_code == 404 and "9,9" not in denied.text
        assert (await client.get(BASE + "/" + v2.id)).json()["read_access"] == "receipt"
        assert (await client.get(BASE + "/" + v1.id)).json()["read_access"] == "view"
        assert (
            await client.get(BASE + "/reads/" + closed["operation"])
        ).status_code == 404
        assert (await client.get(url)).json() == proof.json()
        await sql(
            db,
            "UPDATE user_data_holding SET revoked_versions='{}' WHERE item_id=:item",
            item=material.id,
        )

        async def revoke(_):
            await sql(
                db,
                "UPDATE user_data_item SET disabled_at=now() WHERE id=:id",
                id=material.id,
            )
            return actor

        monkeypatch.setattr(routes, "recheck_admin_access", revoke)
        second = dict(command, operation=str(uuid4()))
        reply = await client.post(path, json=second)
        assert reply.status_code in (403, 404, 409) and "9,9" not in reply.text
        assert (
            await client.get(BASE + "/reads/" + str(second["operation"]))
        ).status_code == 404
