"""Assigned intake cases grant no private data access."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import NotFoundError
from app.domain.processing_order import Problem, processing_rules
from app.domain.semantic_catalog import fingerprint
from app.domain.statement_quality import Check, delivery_review, recorded_checks
from app.domain.user_data import UserDataError
from app.domain.user_facts import batch_digest
from app.domain.user_library import PUBLIC_OWNER, processing_use
from app.infrastructure.models.user_data import ApprovedReading
from app.infrastructure.repositories import reading_content
from app.infrastructure.repositories.origin_review import Assigned
from app.infrastructure.repositories.standard_fields import (
    Item,
    Table,
    Version,
    stored_rows,
    stored_values,
)
from app.infrastructure.repositories.standard_recalculation import valid_source
from app.infrastructure.repositories.statement_tables import for_item
from app.infrastructure.repositories.user_library import item_description


class Evidence(BaseModel):
    code: str
    value: str
    currency: str
    rule: str
    row: int
    label: str
    raw: str | None
    unit: str
    source_currency: str
    page: int | None
    line: int | None


class Candidate(BaseModel):
    operation: UUID
    rendition: int
    rule: str
    verified: bool
    checks: list[Check]
    evidence: list[Evidence]


class ReturnRecord(BaseModel):
    operation: UUID
    problem: Problem
    field: str
    location: str
    reason: str
    reply: UUID | None
    answer: str | None


Target = Literal["upload", "knowfeed"]


class ReadingReview(BaseModel):
    case: UUID
    revision: int
    origin: str
    version: int
    kind: str
    rule: str
    rendition: int
    operation: UUID | None
    handoff: UUID | None
    public: bool
    failed: bool
    retryable: bool
    batch: UUID | None
    upload_item: UUID | None
    return_to: Target | None
    returned: ReturnRecord | None
    demands: list[UUID]
    candidate: Candidate | None
    snapshot: str
    fields: list[str]
    checks: list[Check]
    evidence: list[Evidence]


async def reading_review(
    assignment: Assigned, case: UUID, revision: int
) -> ReadingReview:
    key = await assignment.source(case, revision, "reading_quality")
    db = assignment.db
    receipt = (
        await db.execute(
            text("""
        SELECT i.owner_subject, i.content_origin, v.version_no, r.kind,
               v.id AS version_id, i.id AS item_id, v.sha256 AS original,
               r.processor_version,
               r.rendition_no, r.status, r.detail, a.operation, h.handoff,
               v.media_type,
               f.batch,f.item AS upload_item,
               (i.current_version=v.version_no AND a.grant_id IS NOT NULL
                AND a.version_id=v.id AND a.kind=r.kind AND a.rule=r.processor_version
                AND a.withdrawn_at IS NULL AND r.processor='knowfeed'
                AND (g.revoked_at IS NULL OR g.revoke_reason='released')
                AND ((i.content_origin='upload' AND a.arrival IS NULL)
                  OR (i.content_origin IN ('disclosure','collected')
                    AND h.owner=i.owner_subject AND h.version_id=v.id
                    AND h.sha256=v.sha256 AND h.decision<>'review'))
                AND ((i.content_origin='disclosure' AND a.basis IS NULL)
                  OR (u.subject=i.owner_subject AND u.version_no=v.version_no
                   AND u.item_id=v.item_id AND u.withdrawn_at IS NULL
                   AND u.use=:purpose||v.id::text))
                AND NOT EXISTS (SELECT FROM reading_attempt newer
                  WHERE newer.version_id=v.id
                  AND newer.kind=r.kind AND newer.sequence>a.sequence)
                AND NOT EXISTS (SELECT FROM user_data_rendition newer
                  WHERE newer.version_id=v.id AND newer.id<>r.id
                  AND newer.kind=r.kind AND (newer.status IN ('ready','pending')
                    OR NOT EXISTS (SELECT FROM reading_attempt proof
                      WHERE proof.rendition_id=newer.id AND proof.version_id=v.id
                        AND proof.kind=r.kind AND proof.rule=newer.processor_version)))
               ) AS current_order
          FROM user_data_rendition r
          JOIN user_data_version v ON v.id=r.version_id
          JOIN user_data_item i ON i.id=v.item_id
          LEFT JOIN reading_attempt a ON a.rendition_id=r.id
          LEFT JOIN knowledge_arrival h ON h.id=a.arrival
          LEFT JOIN LATERAL (
            SELECT (array_agg(batch))[1] AS batch,(array_agg(item))[1] AS item
              FROM library_upload
             WHERE subject=i.owner_subject AND state='saved'
               AND receipt->>'action' IN ('new','append')
               AND receipt->>'material_id'=i.id::text
               AND receipt->>'version_no'=v.version_no::text
               AND manifest->>'sha256'=v.sha256
            HAVING count(*)=1
          ) f ON i.content_origin='upload'
          LEFT JOIN user_data_use u ON u.id=a.basis
          LEFT JOIN user_data_run_grant g ON g.id=a.grant_id
         WHERE r.id=:r AND i.deleted_at IS NULL AND i.disabled_at IS NULL
           AND i.purged_at IS NULL
         FOR SHARE OF i
    """),
            dict(r=key, purpose="processing:"),
        )
    ).one_or_none()
    if not receipt:
        raise NotFoundError()
    public = (
        receipt.content_origin == "disclosure" and receipt.owner_subject == PUBLIC_OWNER
    )
    checks, evidence = await _evidence(db, key, receipt.detail, public)
    fields = sorted(
        {code for c in checks if c.passed is not True for code in [*c.rows, *c.missing]}
    ) or [receipt.kind]
    demands, impact = await _impact(
        db, receipt.item_id, receipt.version_id, receipt.version_no
    )
    candidate, digest = (
        await _candidate(
            db, receipt.version_id, receipt.kind, receipt.rendition_no, public
        )
        if receipt.operation
        else (None, None)
    )
    record = (
        (
            await db.execute(
                text("""
       SELECT b.operation,b.problem,b.field,b.location,e.reason,
              b.reply,s.reason AS answer
         FROM reading_return b JOIN data_case_event e ON e.operation=b.operation
         LEFT JOIN data_case_event s ON s.operation=b.reply
        WHERE b.source=:source AND e.case_id=:case
    """),
                dict(source=receipt.operation, case=case),
            )
        )
        .mappings()
        .one_or_none()
    )
    returned = ReturnRecord.model_validate(record) if record else None
    eligible = bool(receipt.current_order) and (
        processing_rules(receipt.media_type).get(receipt.kind)
        == receipt.processor_version
    )
    target: Target | None = None
    if eligible and not returned and not candidate:
        if receipt.batch:
            target = "upload"
        elif receipt.handoff:
            target = "knowfeed"
    snapshot = fingerprint(
        [
            str(case),
            revision,
            str(receipt.operation),
            receipt.original,
            str(receipt.batch),
            str(receipt.upload_item),
            str(receipt.handoff),
            returned.model_dump(mode="json") if returned else None,
            receipt.rendition_no,
            receipt.processor_version,
            receipt.status,
            receipt.detail,
            [row.model_dump(mode="json") for row in evidence],
            fields,
            impact,
            digest,
            candidate.model_dump(mode="json") if candidate else None,
        ]
    )
    return ReadingReview(
        case=case,
        fields=fields,
        demands=demands,
        candidate=candidate,
        snapshot=snapshot,
        revision=revision,
        origin=receipt.content_origin,
        version=receipt.version_no,
        kind=receipt.kind,
        rule=receipt.processor_version,
        rendition=receipt.rendition_no,
        operation=receipt.operation,
        handoff=receipt.handoff,
        public=public,
        failed=receipt.status == "failed",
        batch=receipt.batch,
        upload_item=receipt.upload_item,
        returned=returned,
        return_to=target,
        retryable=eligible
        and receipt.status == "failed"
        and (returned is None or returned.reply is not None),
        checks=checks,
        evidence=evidence,
    )


async def _evidence(
    db: AsyncSession, key: UUID, detail: dict[str, object], public: bool
) -> tuple[list[Check], list[Evidence]]:
    checks = recorded_checks(detail) if public else []
    evidence: list[Evidence] = []
    if checks:
        indices = {
            n - 1 for check in checks for group in check.rows.values() for n in group
        }
        rows = await db.execute(
            text("""
            SELECT s.code,s.value::text,s.currency,s.rule,r.ordinal+1 AS row,
                   r.label,r.value::text AS raw,r.unit,r.currency AS source_currency,
                   r.page,r.row_no AS line
              FROM user_data_fact s
              JOIN user_data_fact_raw r ON r.rendition_id=s.rendition_id
                 AND s.derived_from @> to_jsonb(r.ordinal)
             WHERE s.rendition_id=:r AND r.ordinal=ANY(CAST(:indices AS integer[]))
             ORDER BY r.ordinal,s.code
        """),
            dict(r=key, indices=sorted(indices)),
        )
        evidence = [Evidence.model_validate(r) for r in rows.mappings()]
    return checks, evidence


async def _impact(
    db: AsyncSession, item: UUID, version: UUID, number: int
) -> tuple[list[UUID], str]:
    # Show only original demand IDs. Keep the beneficiary and confirmation item private.
    refs = await db.scalars(
        text("""
        SELECT ref FROM user_data_holding WHERE item_id=:item AND version_no=:number
         AND basis='reference' AND ended_at IS NULL AND ref LIKE 'demand:%'
        UNION
        SELECT evidence#>>'{provenance,item_ref}' FROM knowledge_arrival
          WHERE version_id=:version AND decision<>'review'
          AND evidence#>>'{provenance,item_ref}' LIKE 'demand:%'
        ORDER BY 1
    """),
        dict(item=item, version=version, number=number),
    )
    retained = list(refs)
    demands = set()
    for ref in retained:
        key, _, part = ref.removeprefix("demand:").partition(":")
        if part:
            try:
                demands.add(UUID(key))
            except ValueError:
                continue
    return sorted(demands), fingerprint(retained)


async def _candidate(
    db: AsyncSession, vid: UUID, kind: str, prior: int, public: bool
) -> tuple[Candidate | None, str | None]:
    row = (
        await db.execute(
            select(Item, Version, Table, ApprovedReading.operation)
            .select_from(Version)
            .join(Item, Item.id == Version.item_id)
            .join(Table, Table.version_id == Version.id)
            .join(ApprovedReading, ApprovedReading.rendition_id == Table.id)
            .where(
                Version.id == vid,
                Item.current_version == Version.version_no,
                Table.kind == kind,
                Table.status == "ready",
                Table.rendition_no > prior,
                ApprovedReading.current,
            )
            .with_for_update(read=True)
        )
    ).one_or_none()
    if not row:
        return None, None
    item, version, result, operation = row
    if public:
        live = await valid_source(db, version, item, result)
    else:
        live = await db.scalar(
            text("""
            SELECT 1 FROM reading_attempt a
            JOIN user_data_use u ON u.id=a.basis AND u.item_id=:item
              AND u.subject=:owner AND u.version_no=:number
              AND u.use=:purpose AND u.withdrawn_at IS NULL
            JOIN user_data_run_grant g ON g.id=a.grant_id
            WHERE a.operation=:operation AND a.rendition_id=:result
                AND a.version_id=:version
                AND a.kind=:kind AND a.rule=:rule AND a.withdrawn_at IS NULL
                AND (g.revoked_at IS NULL OR g.revoke_reason='released')
            FOR SHARE OF a,u,g
        """),
            dict(
                item=item.id,
                owner=item.owner_subject,
                number=version.version_no,
                purpose=processing_use(str(vid)),
                operation=operation,
                result=result.id,
                version=vid,
                kind=kind,
                rule=result.processor_version,
            ),
        )
    if not live:
        return None, None
    digest = await _verified(db, item, version, result)
    checks, evidence = await _evidence(db, result.id, result.detail, public)
    return Candidate(
        operation=operation,
        rendition=result.rendition_no,
        rule=result.processor_version,
        verified=digest is not None,
        checks=checks,
        evidence=evidence,
    ), digest


async def _verified(
    db: AsyncSession, item: Item, version: Version, result: Table
) -> str | None:
    if result.kind != "table":
        reason, _ = await reading_content.review(db, item, version, result)
        return result.sha256 if reason is None else None
    if not result.sha256:
        return None
    raw, issues = await stored_rows(db, result, item, version)
    values = await stored_values(db, result, item, version)
    reason, _ = delivery_review(result.detail, raw, values, issues, None)
    if reason:
        return None
    # Balance checks alone cannot detect a changed income field. Reapply the
    # applicable rules and pin every observation, including private evidence.
    policy = await for_item(db, item)
    try:
        mapped = policy.map(raw, item_description(item))
    except UserDataError:
        return None
    if (
        mapped.issues != issues
        or len(values) != len(mapped.facts)
        or set(values) != set(mapped.facts)
    ):
        return None
    return fingerprint([result.sha256, result.detail, batch_digest(raw, mapped.facts)])
