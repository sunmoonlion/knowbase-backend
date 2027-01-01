"""个人表格始终限定到收到的持有依据、内容版和加工修订。"""

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from intake_support import place_file
from reading_support import choose, claim, historical_revision
from test_durable_delivery_db import db as db
from test_library_web_http import WEB
from test_library_web_http import api as api

from app.application.errors.exceptions import NotFoundError
from app.domain.processing_order import FACTS_VERSION
from app.domain.statement_mapping import Mapped
from app.domain.statement_quality import assessment
from app.domain.user_facts import RawFact, StandardFact, batch_digest
from app.domain.user_library import Rendition
from app.infrastructure.repositories.reading_references import resolve
from app.infrastructure.repositories.statement_tables import save_rows


async def sample(s, db):
    item, v = await place_file(
        db,
        s.library,
        "alice",
        "multi.pdf",
        b"%PDF-1.7\nexample",
        process=False,
        license_="sale",
        attest=True,
    )
    await s.library.consent_processing(
        "alice", item.id, 1, await choose(s.library, "alice", item.id, 1, "table")
    )
    grant = await claim(s.runs, item.id, "table")
    first = date(2024, 12, 31)
    second = date(2025, 12, 31)
    raw = [
        RawFact(
            "原值",
            Decimal(2),
            "万元",
            period_end=first,
            sheet="清单",
            cell="A4",
            row_no=4,
        ),
        RawFact("原值", Decimal(3), "万元", period_end=first, page=6, row_no=12),
        RawFact("当年", Decimal(5), "万元", period_end=second, page=7),
        RawFact("未披露", None, "元"),
    ]
    standard = [
        StandardFact(
            "IS.REVENUE", Decimal(50000), d, "year", "consolidated", indices, "rows-v1"
        )
        for d, indices in ((first, (0, 1)), (second, (2,)))
    ]
    # Persist a historical multi-row mapping directly. Today's extraction API
    # cannot submit or reconstruct another revision's derived values.
    now = s.runs.now()
    table = Rendition(
        s.runs.new_id(),
        v.id,
        "table",
        1,
        "knowfeed",
        FACTS_VERSION,
        "ready",
        now,
        sha256=batch_digest(raw, standard),
        detail=assessment(raw, standard),
        ready_at=now,
    )
    async with db() as session, session.begin():
        saved, created, selected = await s.runs.runs._record_result(
            session, grant.id, table
        )
        assert created and selected and saved.rendition_no == table.rendition_no
        await save_rows(
            session, saved, UUID(item.id), v.version_no, None, raw, Mapped(standard, {})
        )
    return item, v, table, grant


async def test_personal_table_scope_and_lineage(api, db):
    client, state, s = api
    item, v, table, grant = await sample(s, db)
    base = f"{WEB}/materials/{item.id}"
    path = base + "/versions/1/facts"
    async with client:
        pin = (await client.get(base)).json()["holding_id"]
        q = {
            "sha256": v.sha256,
            "rendition_no": table.rendition_no,
            "table_sha256": table.sha256,
            "limit": 1,
            "order": "value",
        }

        async def read(holding=pin, **opts):
            return await client.post(
                path, params={"holding_id": holding}, json=q | opts
            )

        r = await read()
        assert r.status_code == 200
        page = r.json()
        assert page["quality_passed"] is None and table.detail["quality_passed"] is None
        assert page["total"] == 2 and page["next_cursor"]
        assert page["holding_id"] == pin and page["processor_version"] == FACTS_VERSION
        first = page["rows"][0]
        assert (
            Decimal(first["value"]) == 50000
            and first["unit"] == "元"
            and first["rule"] == "rows-v1"
        )
        cursor = page["next_cursor"]
        other = (await read(cursor=cursor)).json()
        assert first["id"] != other["rows"][0]["id"] and other["next_cursor"] is None
        assert (await read(cursor=cursor, field="营业")).status_code == 409
        picked = (await read(period_to="2024-12-31", field="IS.REVENUE")).json()
        assert picked["total"] == 1
        ref = picked["rows"][0]["id"]
        trace = (await read(layer="raw", source_of=ref, limit=20)).json()
        assert [
            (a["number"], Decimal(a["value"]), a["unit"]) for a in trace["rows"]
        ] == [(1, 2, "万元"), (2, 3, "万元")]
        assert trace["rows"][0]["cell"] == "A4" and trace["rows"][1]["page"] == 6
        assert (await read(layer="raw", field="未披露")).json()["rows"][0][
            "value"
        ] is None
        assert (await read(source_of=ref)).status_code == 422
        assert (await read(layer="raw", source_of=str(uuid4()))).status_code == 404
        assert (await read(table_sha256="0" * 64)).status_code == 409
        assert (await read(holding=str(uuid4()))).status_code == 404
        assert (await client.post(path, json=q)).status_code == 422
        state["user"] = "bob"
        assert (await read()).status_code == 404


async def test_table_revision_and_credential_cannot_be_substituted(
    api, monkeypatch, db
):
    client, state, s = api
    item, v, table, grant = await sample(s, db)
    lib = s.library
    old = await lib.purchase("alice", item.id, "bob", "one")
    live = await lib.purchase("alice", item.id, "bob", "two")
    changed = await historical_revision(
        db, v, "table", RawFact("更正", Decimal(23), "元")
    )
    state["user"] = "bob"
    path = f"{WEB}/materials/{item.id}"

    async def read(h, pin, **extra):
        return await client.post(
            path + "/versions/1/facts",
            params={"holding_id": h.id},
            json={
                "sha256": v.sha256,
                "rendition_no": pin.rendition_no,
                "table_sha256": pin.sha256,
                "layer": "raw",
                "order": "value",
                "descending": True,
            }
            | extra,
        )

    get = lib.repo.personal_table

    async def withdraw(entry, query):
        result = await get(entry, query)
        await lib.revoke_purchase("alice", item.id, "bob", "one")
        return result

    async with client:
        with monkeypatch.context() as ctx:
            ctx.setattr(lib.repo, "personal_table", withdraw)
            assert (await read(old, table)).status_code == 404
        assert (await read(old, changed)).status_code == 404
        assert (await read(live, changed, table_sha256=table.sha256)).status_code == 409
        assert (
            await read(live, table, period_from="2025-01-01", period_to="2024-01-01")
        ).status_code == 422
        recent = await read(live, changed, field="更正")
        assert recent.json()["rows"][0]["label"] == "更正"
        earlier = await read(live, table)
        assert earlier.headers["Cache-Control"] == "private, no-store"
        assert [r["number"] for r in earlier.json()["rows"]] == [3, 2, 1, 4]
        events = (await client.get(WEB + "/my-reads")).json()["items"]
        assert len(events) == 2
        assert {e["reading"]["rendition"]["sha256"] for e in events} == {
            table.sha256,
            changed.sha256,
        }
        assert all(
            e["reading"]["holding"] == live.id and "更正" not in str(e["reading"])
            for e in events
        )
        state["user"] = "alice"
        assert all(
            e["reading"] is None
            for e in (await client.get(path + "/reads?version_no=1")).json()["items"]
        )


async def test_fact_offer_is_pinned_to_returned_row_and_grant(api, db):
    client, state, s = api
    item, version, table, _ = await sample(s, db)
    first = await s.library.purchase("alice", item.id, "bob", "one")
    await s.library.purchase("alice", item.id, "bob", "two")
    state["user"] = "bob"
    route = WEB + "/reading-references"

    async def view(**opts):
        response = await client.post(
            f"{WEB}/materials/{item.id}/versions/1/facts",
            params={"holding_id": first.id},
            json=dict(
                sha256=version.sha256,
                rendition_no=table.rendition_no,
                table_sha256=table.sha256,
                order="period",
                descending=True,
            )
            | opts,
        )
        assert response.status_code == 200
        return response.json()

    async with client:
        page = await view()
        row, equal = page["rows"]
        assert row["value"] == equal["value"] and row["number"] == 2
        raw = await view(layer="raw", source_of=equal["id"])
        refs = []
        for data, selected in [(page, row), (raw, raw["rows"][0])]:
            request = dict(
                operation=str(uuid4()),
                purpose="work",
                read_id=data["read_id"],
                number=selected["number"],
                row_id=selected["id"],
            )
            result = await client.post(route, json=request)
            assert result.status_code == 200, result.text
            assert (await client.post(route, json=request)).json() == result.json()
            assert (
                await client.post(route, json=request | {"row_id": equal["id"]})
            ).status_code == 409
            refs.append(UUID(result.json()["reference"]))
            for invalid in (
                dict(row_id=equal["id"]),
                dict(row_id=None),
                dict(start=0, end=1),
                dict(number=999),
            ):
                operation = str(uuid4())
                attempted = request | invalid | {"operation": operation}
                assert (await client.post(route, json=attempted)).status_code == 422
                assert (await client.get(route + "/" + operation)).status_code == 404
        await historical_revision(
            db, version, "table", RawFact("更正", Decimal(23), "元")
        )
        async with db() as session:
            for ref, layer, selected in zip(
                refs, ["standard", "raw"], [row, raw["rows"][0]], strict=True
            ):
                answer = await resolve(session, "bob", ref)
                assert answer.kind == "facts" and answer.sheet is None
                assert answer.number == selected["number"] and answer.version_no == 1
                assert answer.model_dump(mode="json")["rendition"] == {
                    "kind": "table",
                    "rendition_no": table.rendition_no,
                    "sha256": table.sha256,
                    "layer": layer,
                    "row_id": selected["id"],
                }
                assert first.id not in answer.model_dump_json()
        await s.library.revoke_purchase("alice", item.id, "bob", "one")
        for ref in refs:
            async with db() as session:
                with pytest.raises(NotFoundError):
                    await resolve(session, "bob", ref)
