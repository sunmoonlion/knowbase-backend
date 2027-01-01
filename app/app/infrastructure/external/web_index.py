"""Elasticsearch access to the pre-provisioned business text index only."""

from __future__ import annotations

import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import httpx

from app.application.ports.knowledge_provider import (
    ProviderError,
    ProviderOutcomeUnknown,
    ProviderProtocolError,
)
from core.config import Settings


@asynccontextmanager
async def web_index(
    settings: Settings, *, writer: bool = False
) -> AsyncIterator[httpx.AsyncClient]:
    key = settings.web_index_write_key if writer else settings.web_index_read_key
    name = settings.web_index_name
    if not key or not name or not settings.web_index_url or not settings.web_index_id:
        raise ProviderError("web index unavailable")
    try:
        async with httpx.AsyncClient(
            base_url=f"{settings.web_index_url}/{name}/",
            headers={"Authorization": f"ApiKey {key}"},
            timeout=10,
            verify=ssl.create_default_context(),
            trust_env=False,
            follow_redirects=False,
        ) as client:
            result = await client.get(
                "_settings", params={"filter_path": "*.settings.index.uuid"}
            )
            identity = result.raise_for_status().json()
            if identity != {
                name: {"settings": {"index": {"uuid": settings.web_index_id}}}
            }:
                raise ProviderProtocolError("web index binding changed")
            yield client
    except (httpx.HTTPError, OSError) as exc:
        raise ProviderError("web index unavailable") from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise ProviderProtocolError("invalid web index response") from exc


async def _snapshot(client: httpx.AsyncClient, reading: UUID) -> dict[str, Any] | None:
    try:
        response = await client.get(f"_doc/{reading}")
        reply = response.json()
    except (ValueError, httpx.HTTPError) as exc:
        raise ProviderProtocolError("web document could not be verified") from exc
    if not isinstance(reply, dict) or reply.get("_id") != str(reading):
        raise ProviderProtocolError("unexpected web document")
    if response.status_code == 404 and reply.get("found") is False:
        return None
    if (
        not response.is_success
        or reply.get("found") is not True
        or not isinstance(reply.get("_source"), dict)
    ):
        raise ProviderProtocolError("missing web document")
    return reply


async def document(client: httpx.AsyncClient, reading: UUID) -> dict[str, Any] | None:
    reply = await _snapshot(client, reading)
    return reply["_source"] if reply else None


async def revision(client: httpx.AsyncClient, reading: UUID, digest: str) -> str | None:
    import hashlib

    reply = await _snapshot(client, reading)
    if reply is None:
        return None
    source = reply["_source"]
    seq, term = reply.get("_seq_no"), reply.get("_primary_term")
    if (
        source.get("digest") != digest
        or source.get("reading") != str(reading)
        or not isinstance(source.get("body"), str)
        or hashlib.sha256(source["body"].encode()).hexdigest() != digest
        or type(seq) is not int
        or seq < 0
        or type(term) is not int
        or term < 1
    ):
        raise ProviderProtocolError("Web index content or revision changed")
    return f"{seq}/{term}"


async def erase(client: httpx.AsyncClient, reading: UUID, tag: str) -> None:
    seq, term = tag.split("/")
    response = await client.delete(
        f"_doc/{reading}",
        params={"if_seq_no": seq, "if_primary_term": term, "refresh": "wait_for"},
    )
    if response.status_code != 200 or response.json().get("result") != "deleted":
        raise ProviderOutcomeUnknown("Check the original web document")


async def create(
    client: httpx.AsyncClient, reading: UUID, fields: dict[str, str]
) -> None:
    try:
        response = await client.put(
            f"_create/{reading}", json=fields, params={"refresh": "wait_for"}
        )
    except httpx.HTTPError as exc:
        raise ProviderOutcomeUnknown("check original web document") from exc
    if response.status_code not in (201, 409):
        raise ProviderOutcomeUnknown("unconfirmed web document")


async def contains(settings: Settings, reading: UUID, digest: str, term: str) -> bool:
    """A negative answer still needs a complete search of the exact document."""
    pattern = "".join("\\" + c if c in "\\*?" else c for c in term)
    async with web_index(settings) as client:
        reply = await client.post(
            "_search",
            params={"allow_partial_search_results": "false"},
            json={
                "_source": False,
                "size": 1,
                "track_total_hits": True,
                "query": {
                    "bool": {
                        "filter": [
                            {"ids": {"values": [str(reading)]}},
                            {"term": {"reading": str(reading)}},
                            {"term": {"digest": digest}},
                        ],
                        "should": [
                            {
                                "wildcard": {
                                    "body.literal": {
                                        "value": f"*{pattern}*",
                                        "case_insensitive": True,
                                        "_name": "literal",
                                    }
                                }
                            }
                        ],
                        "minimum_should_match": 0,
                    }
                },
            },
        )
        data = reply.raise_for_status().json()
        if (
            isinstance(data, dict)
            and data.get("timed_out") is False
            and isinstance(data.get("_shards"), dict)
            and data["_shards"].get("failed") == 0
            and isinstance(hits := data.get("hits"), dict)
            and hits.get("total") == {"value": 1, "relation": "eq"}
            and isinstance(rows := hits.get("hits"), list)
            and len(rows) == 1
            and isinstance(row := rows[0], dict)
            and row.get("_id") == str(reading)
            and row.get("_index") == settings.web_index_name
            and (matches := row.get("matched_queries", [])) in ([], ["literal"])
        ):
            return bool(matches)
        raise ProviderProtocolError("selected web document could not be verified")
