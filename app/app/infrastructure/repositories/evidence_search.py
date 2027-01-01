"""Verify granted positions and record only the delivered excerpts."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.knowledge_provider import (
    ProviderChunk,
    ProviderError,
    ProviderProtocolError,
    ProviderTimeoutError,
)
from app.domain.evidence_search import Lookup, Passage, SearchResult, Target, locate
from app.domain.reading_index import unavailable_index
from app.domain.user_data import UserDataError, conflict, not_found
from app.domain.user_readings import pages_digest, text_digest
from app.infrastructure.external.knowledge_provider import create_provider
from app.infrastructure.models.user_data import UserDataRead
from app.infrastructure.repositories import platform_consent, reading_content
from app.infrastructure.repositories.reading_indexes import ready_text, resolve_binding
from core.config import get_settings


async def _authorized(db: AsyncSession, target: Target, at: datetime) -> str:
    g, v = target.grant, target.version
    grant = await platform_consent.check_release(db, UUID(g.id), g.beneficiary, at)
    item = g.item(v.material_id, v.version_no)
    if (
        not item
        or grant.method_only
        or grant.scope != "content"
        or grant.process == "processing"
        or grant.executor_app != g.executor_app
        or grant.input_set_id != g.input_set_id
        or grant.ref != g.ref
        or grant.revision != g.revision
    ):
        raise not_found("grant")
    args = dict(
        g=grant.id,
        k=UUID(v.material_id),
        n=v.version_no,
        b=item.basis,
        r=item.basis_ref,
        s=g.beneficiary,
        with_pages=target.pages is not None,
    )
    if not await db.scalar(
        text("""
        SELECT 1 FROM user_data_run_grant_item
        WHERE grant_id=:g AND item_id=:k AND version_no=:n
         AND basis=:b AND basis_ref=:r AND revoked_at IS NULL
         AND NOT ('text'=ANY(revoked_readings))
         AND (NOT :with_pages OR NOT ('pages'=ANY(revoked_readings))) FOR SHARE
    """),
        args,
    ):
        raise not_found("grant")
    if item.basis in {"display", "reference"} and not await db.scalar(
        text("""
        SELECT 1 FROM user_data_holding
        WHERE item_id=:k AND subject=:s
          AND holding_covers(version_no,revoked_versions,:n)
          AND ended_at IS NULL AND (:b='display' OR basis='reference') FOR SHARE
    """),
        args,
    ):
        raise not_found("holding")
    if item.basis in {"display", "frozen_binding"} and not await db.scalar(
        text("""
        SELECT 1 FROM user_data_use
        WHERE item_id=:k AND use=:r AND version_no=:n AND withdrawn_at IS NULL
          AND (:b='frozen_binding' OR subject=:s) FOR SHARE
    """),
        args,
    ):
        raise not_found("use")
    source, document = await ready_text(db, UUID(v.id), "evidence", lock=True)
    if (
        str(source.reading) != target.text.id
        or source.original != v.sha256
        or source.digest != target.text.sha256
        or source.edition != target.text.rendition_no
    ):
        raise unavailable_index()
    if target.pages and not await db.scalar(
        text("""
        SELECT 1 FROM approved_reading p
        JOIN user_data_rendition r ON p.rendition_id=r.id
        WHERE r.id=:page AND r.version_id=:v AND r.kind='pages' AND r.status='ready'
          AND r.sha256=:digest AND p.current=:current FOR SHARE
    """),
        dict(
            page=UUID(target.pages.id),
            v=source.version,
            digest=target.pages.sha256,
            current=target.pages.current,
        ),
    ):
        raise unavailable_index()
    return document


async def _retrieve(
    request: Lookup, documents: dict[str, Target]
) -> list[ProviderChunk]:
    settings = get_settings()
    dataset = resolve_binding(settings, "default").dataset_id
    provider = create_provider(
        settings, timeout_seconds=settings.retrieval_provider_timeout_seconds
    )
    try:
        result = await provider.retrieve(
            question=request.question,
            dataset_ids=[dataset],
            document_ids=sorted(documents),
            top_k=request.limit,
        )
    finally:
        await provider.close()
    if any(
        c.dataset_id != dataset
        or c.document_id not in documents
        or not c.id
        or not c.content
        for c in result.chunks
    ):
        raise ProviderProtocolError("unexpected evidence source")
    return sorted(result.chunks, key=lambda c: -c.score)[: request.limit]


async def _release(
    db: AsyncSession,
    request: Lookup,
    documents: dict[str, Target],
    chunks: list[ProviderChunk],
    at: datetime,
) -> SearchResult:
    passages: list[Passage] = []
    incomplete = len(documents) < request.requested
    for document, target in documents.items():
        if await _authorized(db, target, at) != document:
            raise unavailable_index()
        matches = [chunk for chunk in chunks if chunk.document_id == document]
        if not matches:
            continue
        body = await reading_content.body(db, UUID(target.text.id))
        pages = (
            await reading_content.pages(db, UUID(target.pages.id))
            if target.pages
            else []
        )
        if (
            not body
            or text_digest(body) != target.text.sha256
            or (target.pages and pages_digest(pages) != target.pages.sha256)
        ):
            raise unavailable_index()
        returned = []
        for chunk in matches:
            hit = locate(
                target, body.body, pages, chunk.content, chunk.score, request.question
            )
            if not hit:
                incomplete = True
                continue
            if hit.source not in returned:
                passages.append(hit)
                returned.append(hit.source)
        if not returned:
            continue
        grant, v = target.grant, target.version
        item = grant.item(v.material_id, v.version_no)
        if not item:
            raise not_found("grant")
        rendition = target.pages or target.text
        db.add(
            UserDataRead(
                at=at,
                owner_subject=item.content_owner,
                app=grant.executor_app,
                item_id=UUID(v.material_id),
                version_no=v.version_no,
                sha256=v.sha256,
                reader=f"function:{request.call_id}",
                operation="rendition",
                grant_id=UUID(grant.id),
                beneficiary=grant.beneficiary,
                reader_role=grant.reader_role,
                reading=dict(
                    kind="passages",
                    rendition=dict(
                        kind=rendition.kind,
                        rendition_no=rendition.rendition_no,
                        sha256=rendition.sha256,
                    ),
                    positions=[
                        loc.model_dump(include={"page", "line", "start", "end"})
                        for loc in returned
                    ],
                ),
            )
        )
    passages.sort(key=lambda p: -p.score)
    return SearchResult(
        coverage="partial" if incomplete else "complete",
        materials_searched=len(documents),
        passages=passages,
    )


async def lookup(
    db: AsyncSession, request: Lookup, now: Callable[[], datetime]
) -> SearchResult:
    documents: dict[str, Target] = {}
    scope = []
    for target in sorted(request.targets, key=lambda t: (t.grant.id, t.version.id)):
        try:
            document = await _authorized(db, target, now())
        except UserDataError as exc:
            if exc.code != "index_unavailable":
                raise
            continue
        if document in documents:
            raise unavailable_index()
        documents[document] = target
        scope.append(
            dict(
                grant=target.grant.id,
                version=target.version.id,
                text=target.text.id,
                pages=target.pages.id if target.pages else None,
                document=document,
            )
        )
    if not documents:
        return SearchResult(coverage="unavailable", materials_searched=0, passages=[])
    created = await db.scalar(
        text("""
        INSERT INTO evidence_lookup(call_id,started_at,requested,scope)
        VALUES (:id,:at,:requested,CAST(:scope AS jsonb))
        ON CONFLICT DO NOTHING RETURNING call_id
    """),
        dict(
            id=request.call_id,
            at=now(),
            requested=request.requested,
            scope=json.dumps(scope),
        ),
    )
    if not created:
        raise conflict("lookup_started", "check the original function call")
    await db.commit()
    try:
        chunks = await _retrieve(request, documents)
        result = await _release(db, request, documents, chunks, now())
    except (ProviderError, UserDataError) as exc:
        await db.rollback()
        state = (
            "unconfirmed" if isinstance(exc, ProviderTimeoutError) else "unavailable"
        )
        if isinstance(exc, UserDataError) and exc.status < 500:
            state = "denied"
        await _finish(db, request.call_id, state, now())
        if isinstance(exc, UserDataError):
            raise
        raise unavailable_index() from exc
    await _finish(db, request.call_id, result.coverage, now())
    return result


async def _finish(db: AsyncSession, key: UUID, state: str, at: datetime) -> None:
    if not await db.scalar(
        text("""
        UPDATE evidence_lookup SET state=:state,finished_at=:at
         WHERE call_id=:key AND state='requested' RETURNING call_id
    """),
        dict(key=key, state=state, at=at),
    ):
        raise conflict("lookup_changed", "check the original function call")
    await db.commit()
