"""Review the exact saved copy and recompute the consequences of cancelling it."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import contributions as m
from app.application.errors.exceptions import AppException, NotFoundError
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.messaging.durable_tasks import enqueue_task
from app.infrastructure.repositories.share_scope import Asset, Context, own

STATES: dict[str, m.State] = {
    "save": "draft",
    "submit": "pending",
    "return": "correction",
    "reject": "rejected",
    "approve": "approved",
    "withdraw": "withdrawn",
    "cancel": "withdrawn",
}
DUTY = "knowbase.contribution"
KIND = "contribution_review"
NOTIFY = "knowledge.contribution.v1"

# This projection is shared by the pending queue and the officer's case history.
FILING = """
  SELECT s.operation AS submitted,s.application,p.disclosure->>'title' AS title,
         p.disclosure->>'signature' AS signature,
         p.disclosure#>>'{attachment,media}' AS media
    FROM contribution_step s JOIN contribution_copy p ON p.id=s.copy_id
    WHERE s.action='submit'
"""


class Current(BaseModel):
    application: UUID
    operation: UUID
    author: str
    revision: int
    action: str
    case_id: UUID | None
    copy_id: UUID
    material: UUID
    version: int
    edition: UUID
    sha256: str
    holding: UUID
    source_pin: str
    permission: m.Permission
    evidence: str
    disclosure: m.Disclosure
    digest: str
    at: datetime

    @property
    def state(self) -> m.State:
        return STATES[self.action]


def changed() -> AppException:
    return AppException("contribution_changed", 409, "Review the original application.")


async def serialize(
    db: AsyncSession, operation: UUID | None, application: UUID
) -> None:
    for scope, key in ((4911, operation), (4913, application)):
        if key is None:
            continue
        await db.execute(
            text(
                "SELECT pg_advisory_xact_lock(CAST(:scope AS integer),hashtext(:key))"
            ),
            dict(scope=scope, key=str(key)),
        )


async def current(db: AsyncSession, key: UUID, author: str | None = None) -> Current:
    result = (
        (
            await db.execute(
                text("""
        SELECT c.*,v.item_id AS material,v.version_no AS version,v.sha256
          FROM current_contribution c JOIN user_data_version v ON c.edition=v.id
          WHERE c.application=:key
    """),
                dict(key=key),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not result or author is not None and result["author"] != author:
        raise NotFoundError()
    row = Current.model_validate(result)
    if fingerprint(row.disclosure.model_dump(mode="json")) != row.digest:
        raise changed()
    return row


async def source_pin(db: AsyncSession, asset: Asset, holding: UUID) -> str:
    v = asset.version
    license_step = await db.scalar(
        text("""
        SELECT id FROM user_data_material_log WHERE item_id=:item AND what='license'
          ORDER BY at DESC,id DESC LIMIT 1
    """),
        dict(item=v.item_id),
    )
    return fingerprint(
        [str(v.id), v.sha256, str(holding), asset.item.license, str(license_step)]
    )


async def snapshot(a: Context, row: Current) -> m.Detail:
    missing: list[m.Reason] = []
    if row.permission == "unknown":
        missing.append("permission")
    if not row.evidence:
        missing.append("evidence")
    if not row.disclosure.source:
        missing.append("source")
    if not row.disclosure.body and not row.disclosure.attachment:
        missing.append("body")
    if row.state in ("draft", "correction", "pending"):
        try:
            asset, _ = await own(a, row.material, row.version, row.holding)
        except NotFoundError:
            missing.append("unavailable")
        else:
            if await source_pin(a.db, asset, row.holding) != row.source_pin:
                missing.append("changed")
    history = await a.db.execute(
        text("""
      SELECT s.revision-1 AS submission,v.version_no AS version,s.feedback,s.at
        FROM contribution_step s JOIN contribution_copy p ON p.id=s.copy_id
        JOIN user_data_version v ON v.id=p.edition
        WHERE s.application=:app AND s.feedback IS NOT NULL AND s.revision<=:revision
        ORDER BY s.revision DESC
    """),
        dict(app=row.application, revision=row.revision),
    )
    advice = [
        m.Advice(submission=r.submission, version=r.version, at=r.at, **r.feedback)
        for r in history
    ]
    last = (
        (
            await a.db.execute(
                text("""
        SELECT v.version_no AS version,v.sha256,p.disclosure
        FROM contribution_step s JOIN contribution_copy p ON p.id=s.copy_id
        JOIN user_data_version v ON v.id=p.edition
        WHERE s.application=:app AND s.action='submit' AND s.copy_id<>:copy
          AND s.revision<:revision ORDER BY s.revision DESC LIMIT 1
    """),
                dict(app=row.application, copy=row.copy_id, revision=row.revision),
            )
        )
        .mappings()
        .one_or_none()
    )
    remaining = None
    others = []
    if row.state == "approved":
        others = (
            await a.db.execute(
                text("""
          SELECT operation,digest,disclosure FROM current_contribution
          WHERE edition=:version AND application<>:app AND action='approve'
          ORDER BY application
        """),
                dict(version=row.edition, app=row.application),
            )
        ).all()
        fields = row.disclosure
        remaining = m.Remaining(
            sources=len(others),
            body=bool(
                fields.body and any(x.disclosure["body"] == fields.body for x in others)
            ),
            signature=bool(
                fields.signature
                and any(x.disclosure["signature"] == fields.signature for x in others)
            ),
            attachment=bool(
                fields.attachment and any(x.disclosure["attachment"] for x in others)
            ),
        )
    stamp = fingerprint(
        [
            str(row.operation),
            row.revision,
            row.source_pin,
            row.digest,
            row.permission,
            row.evidence,
            missing,
            [(str(x.operation), x.digest) for x in others],
        ]
    )
    return m.Detail(
        application=row.application,
        revision=row.revision,
        state=row.state,
        at=row.at,
        material=row.material,
        version=row.version,
        sha256=row.sha256,
        digest=row.digest,
        disclosure=row.disclosure,
        permission=row.permission,
        evidence=row.evidence,
        preview=stamp,
        missing=missing,
        advice=advice,
        remaining=remaining,
        previous=m.Previous.model_validate(last) if last else None,
        event=row.operation if row.action in ("approve", "cancel") else None,
    )


async def append(
    db: AsyncSession,
    *,
    application: UUID,
    revision: int,
    operation: UUID,
    copy_id: UUID,
    signature: str,
    action: str,
    case: UUID | None,
    feedback: m.Opinion | None = None,
) -> datetime:
    stamp = (
        await db.execute(
            text("""
      INSERT INTO contribution_step(operation,application,revision,copy_id,signature,
          action,case_id,feedback)
        VALUES(:op,:app,:revision,:copy,:signature,:action,:case,
               CAST(:feedback AS jsonb))
        RETURNING at
    """),
            dict(
                op=operation,
                app=application,
                revision=revision,
                copy=copy_id,
                signature=signature,
                action=action,
                case=case,
                feedback=feedback.model_dump_json() if feedback else None,
            ),
        )
    ).scalar_one()
    if action in ("return", "reject", "approve"):
        await db.execute(
            text("""
          INSERT INTO contribution_notice(operation,decided_at) VALUES(:operation,:at)
        """),
            dict(operation=operation, at=stamp),
        )
        await enqueue_task(
            db,
            topic=NOTIFY,
            key=str(application),
            payload={"event": str(operation)},
            deduplication_key=f"{NOTIFY}:{operation}",
        )
    if action in ("approve", "cancel"):
        await db.execute(
            text("""
          INSERT INTO contribution_event(operation,basis,sequence)
          VALUES(:operation,:basis,:sequence)
        """),
            dict(
                operation=operation,
                basis=application,
                sequence=1 if action == "approve" else 2,
            ),
        )
    return stamp
