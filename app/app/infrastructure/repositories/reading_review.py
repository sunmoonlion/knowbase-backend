"""Assigned intake cases grant no private data access."""

from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import text

from app.application.errors.exceptions import NotFoundError
from app.domain.processing_order import processing_rules
from app.domain.statement_quality import Check, recorded_checks
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.repositories.origin_review import Assigned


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
               r.processor_version,
               r.rendition_no, r.status, r.detail, a.operation, h.handoff,
               v.media_type,
               (r.status='failed' AND i.current_version=v.version_no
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
                  WHERE newer.version_id=v.id
                  AND newer.kind=r.kind AND (newer.status IN ('ready','pending')
                    OR NOT EXISTS (SELECT FROM reading_attempt proof
                      WHERE proof.rendition_id=newer.id AND proof.version_id=v.id
                        AND proof.kind=r.kind AND proof.rule=newer.processor_version)))
               ) AS retryable
          FROM user_data_rendition r
          JOIN user_data_version v ON v.id=r.version_id
          JOIN user_data_item i ON i.id=v.item_id
          LEFT JOIN reading_attempt a ON a.rendition_id=r.id
          LEFT JOIN knowledge_arrival h ON h.id=a.arrival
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
    checks = recorded_checks(receipt.detail) if public else []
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
    return ReadingReview(
        case=case,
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
        retryable=bool(receipt.retryable)
        and processing_rules(receipt.media_type).get(receipt.kind)
        == receipt.processor_version,
        checks=checks,
        evidence=evidence,
    )
