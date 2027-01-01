"""A search requires the selected version's own authorized web index."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from intake_support import place_file
from reading_support import claim as claim_reading
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_knowledge_delivery_db import message
from test_library_web_http import WEB
from test_library_web_http import api as api

from app.infrastructure.messaging import index_delivery as service
from app.infrastructure.messaging.delivery_handlers import get_delivery_handlers
from app.infrastructure.messaging.durable_tasks import DurableTasks
from app.infrastructure.repositories import reading_indexes as indexes
from core.config import Settings


async def text_source(api):
    client, _, services = api
    item, version = await place_file(
        services.db,
        services.library,
        "alice",
        "document.txt",
        b"price A\nprice B",
        process=True,
    )
    reading = await deliver_text(services, b"price A\nprice B")
    return (
        f"{WEB}/materials/{item.id}/versions/1/reader",
        dict(
            sha256=version.sha256,
            rendition=dict(
                kind="text", rendition_no=reading.rendition_no, sha256=reading.sha256
            ),
        ),
    )


async def deliver_text(services, content):
    [order] = await services.runs.pending_processing("knowfeed")
    grant = await services.runs.issue_processing("knowfeed", order)
    return await services.runs.write_rendition(
        "knowfeed", grant.id, "text", order.rule, content
    )


async def test_only_a_numbered_search_can_reach_the_text_index(api, db, engine):
    client, _, _ = api
    path, pin = await text_source(api)
    await published(db)
    for bad in (dict(term="price"), dict(term="price", seek=1, search_id=str(uuid4()))):
        response = await client.post(path, json={**pin, **bad})
        assert (
            response.status_code,
            len(engine[1]),
            await sql(db, "SELECT count(*) FROM user_data_read"),
        ) == (422, 0, 0)


async def test_unavailable_search_preserves_direct_read_and_records_no_hits(api, db):
    client, _, _ = api
    path, pin = await text_source(api)
    assert (await client.post(path, json=pin)).status_code == 200
    reply = await client.post(
        path, json={**pin, "term": "price", "search_id": str(uuid4())}
    )
    assert (
        reply.status_code,
        await sql(db, "SELECT count(*) FROM user_data_read"),
    ) == (503, 1)


@pytest.fixture
def engine(api, monkeypatch):
    settings = Settings(
        web_index_url="https://search.test",
        web_index_name="originals",
        web_index_id="one",
        web_index_write_key="worker",
        web_index_read_key="reader",
    )
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(indexes, "get_settings", lambda: settings)
    documents = {}
    requests = []
    state = {"response": "normal"}

    async def handler(request):
        key = request.url.path.split("/")[-1]
        if key == "_settings":
            return httpx.Response(
                200, json={"originals": {"settings": {"index": {"uuid": "one"}}}}
            )
        if key == "_search":
            assert request.headers["Authorization"] == "ApiKey reader"
            assert request.url.params["allow_partial_search_results"] == "false"
            query = json.loads(request.content)
            requests.append(query)
            expr = query["query"]["bool"]
            [key] = expr["filter"][0]["ids"]["values"]
            assert expr["filter"][1:] == [
                {"term": {"reading": key}},
                {"term": {"digest": documents[key]["digest"]}},
            ]
            assert query["_source"] is False
            if state["response"] == "slow":
                started.set()
                await resume.wait()
            if state["response"] == "lost":
                raise httpx.ReadTimeout("lost")
            rows = (
                []
                if state["response"] == "absent"
                else [
                    {
                        "_id": key,
                        "_index": "originals",
                        "matched_queries": ["literal"]
                        if state["response"] != "none"
                        else [],
                    }
                ]
            )
            return httpx.Response(
                200,
                json={
                    "timed_out": False,
                    "_shards": {"failed": 0},
                    "hits": {
                        "total": {"value": len(rows), "relation": "eq"},
                        "hits": rows,
                    },
                },
            )
        assert request.headers["Authorization"] == "ApiKey worker"
        if request.method == "PUT":
            assert key not in documents
            documents[key] = json.loads(request.content)
            return httpx.Response(201)
        return httpx.Response(
            200 if key in documents else 404,
            json={"_id": key, "found": key in documents, "_source": documents.get(key)},
        )

    started = asyncio.Event()
    resume = asyncio.Event()
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(handler), **kw),
    )
    return state, requests, started, resume


async def published(db):
    assert await DurableTasks(db, handlers=get_delivery_handlers()).consume(
        await message(db)
    )
    assert (
        await sql(
            db,
            "SELECT count(indexed_document) FROM knowledge_ingestion_job",
        )
        == 1
    )


async def test_search_recall_returns_only_issued_positions_without_disclosing_the_term(
    api, db, engine
):
    state, requests, _, _ = engine
    client, who, _ = api
    path, pin = await text_source(api)
    await published(db)
    [edition] = (await client.get(path.replace("/reader", "/renditions"))).json()
    assert edition["indexes"] == {"web": "ready", "evidence": "unavailable"}
    key = str(uuid4())
    q = {**pin, "term": "PRICE", "search_id": key, "limit": 1, "offset": 1}
    response = await client.post(path, json=q)
    assert response.status_code == 200, response.text
    page = response.json()
    assert (
        page["read_id"] == key
        and page["total"] == 2
        and page["rows"] == [{"number": 2, "values": ["price B"]}]
    )
    assert (await client.post(path, json={**q, "term": "A"})).status_code == 409
    assert (await client.get(f"{path}/{key}")).json() == page
    who["user"] = "bob"
    assert (await client.get(f"{path}/{key}")).status_code == 404
    assert (await client.post(path, json=q)).status_code == 404
    assert len(requests) == 1
    info = await sql(db, "SELECT reading FROM user_data_read")
    assert info and info["returned"] == [2] and "PRICE" not in str(info)
    who["user"] = "alice"
    state["response"] = "none"
    other = await client.post(
        path,
        json={"sha256": pin["sha256"], "term": r"1?*\2", "search_id": str(uuid4())},
    )
    assert other.status_code == 200 and other.json()["total"] == 0
    assert (
        requests[-1]["query"]["bool"]["should"][0]["wildcard"]["body.literal"]["value"]
        == r"*1\?\*\\2*"
    )
    for outcome in ("absent", "lost"):
        state["response"] = outcome
        assert (
            await client.post(path, json={**q, "search_id": str(uuid4())})
        ).status_code == 503
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 2
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 1
    await sql(db, "UPDATE user_data_holding SET ended_at=now()")
    assert (await client.get(f"{path}/{key}")).status_code == 404
    assert (
        await client.post(path, json={**q, "search_id": str(uuid4())})
    ).status_code == 404
    assert len(requests) == 4


async def test_search_serializes_by_original_id_and_checks_revocation_at_delivery(
    api, db, engine
):
    state, requests, started, resume = engine
    client, _, _ = api
    path, pin = await text_source(api)
    await published(db)
    q = {**pin, "search_id": str(uuid4()), "term": "price"}
    state["response"] = "slow"
    first = asyncio.create_task(client.post(path, json=q))
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert (await client.post(path, json=q)).status_code == 409
        await sql(db, "UPDATE user_data_holding SET ended_at=now()")
    finally:
        resume.set()
        reply = await first
    assert reply.status_code == 404 and "price A" not in reply.text
    assert len(requests) == 1
    assert await sql(db, "SELECT count(*) FROM user_data_read") == 0
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 1


async def test_page_search_requires_coverage_and_returns_sparse_page_numbers(
    api, db, engine
):
    client, _, services = api
    item, v = await place_file(
        db, services.library, "alice", "notes.pdf", b"%PDF-1.4\n%fixture", process=True
    )

    async def write(kind, data):
        grant = await claim_reading(services.runs, item.id, kind)
        rule = "pdf-text-1" if kind == "text" else "pages-pdfplumber-1"
        reading = await services.runs.write_rendition(
            "knowfeed", grant.id, kind, rule, data
        )
        return dict(kind=kind, rendition_no=reading.rendition_no, sha256=reading.sha256)

    await write("text", b"price per box\n\nprice per kg")
    pages = await write(
        "pages",
        b'[{"page":2,"text":""},{"page":6,"text":"price per box"},'
        b'{"page":8,"text":"price per kg"}]',
    )
    await published(db)
    path = f"{WEB}/materials/{item.id}/versions/1/reader"
    q = dict(
        sha256=v.sha256,
        rendition=pages,
        term="price",
        limit=1,
        offset=1,
        search_id=str(uuid4()),
    )
    subset = (await client.post(path, json=q)).json()
    assert subset["scanned"] == 3 and subset["total"] == 2
    assert subset["rows"] == [{"number": 8, "values": ["price per kg"]}]
    assert (await client.get(f"{path}/{q['search_id']}")).json() == subset
