"""The assigned reviewer sees the submitted copy and never the private file."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import text

from app.application.dto import contributions as m
from app.application.errors.exceptions import NotFoundError
from app.application.services.user_library_service import UserLibraryService
from app.domain.semantic_catalog import fingerprint
from app.domain.user_library import ContentVersion
from app.infrastructure.models.user_data import UserDataRead, UserDataVersion
from app.infrastructure.repositories import contribution_record as log
from app.infrastructure.repositories.intake_case import Assigned
from app.infrastructure.repositories.share_scope import Context
from app.infrastructure.repositories.user_library import content_version


async def _review(
    a: Assigned, case: UUID, revision: int, op: UUID | None = None
) -> tuple[log.Current, m.ReviewCopy]:
    application = await a.db.scalar(
        text("""
      SELECT application FROM contribution_step WHERE case_id=:case AND action='submit'
    """),
        dict(case=case),
    )
    if not application:
        raise NotFoundError()
    # Take the same application lock before either the assignment or the material.
    await log.serialize(a.db, op, application)
    submission = await a.source(case, revision, log.KIND)
    row = await log.current(a.db, application)
    if (
        row.author == a.operator.subject
        or row.operation != submission
        or row.state != "pending"
        or row.case_id != case
    ):
        raise NotFoundError()
    view = await log.snapshot(Context(a.db, row.author, lambda: datetime.now(UTC)), row)
    others = await a.db.scalars(
        text("""
        SELECT operation FROM current_contribution WHERE edition=:version
        AND action='approve' ORDER BY application
    """),
        dict(version=row.edition),
    )
    ids = [str(i) for i in others]
    proof = fingerprint([str(case), revision, view.preview, ids])
    return row, m.ReviewCopy(
        application=row.application,
        submission=row.revision,
        version=row.version,
        case=case,
        revision=revision,
        received=row.at,
        duplicates=len(ids),
        previous=view.previous,
        disclosure=view.disclosure,
        digest=view.digest,
        permission=view.permission,
        evidence=view.evidence,
        missing=view.missing,
        sha256=view.sha256,
        preview=proof,
        advice=view.advice,
    )


async def review(a: Assigned, case: UUID, revision: int) -> m.ReviewCopy:
    async with a.db.begin():
        _, view = await _review(a, case, revision)
        return view


async def resolution(
    a: Assigned, op: UUID, request: tuple[UUID, m.Review] | None = None
) -> m.Reviewed:
    async with a.db.begin():
        digest = fingerprint(request[1].model_dump(mode="json")) if request else None
        if await a.recorded(op):
            await a.require_receipt(op)
            saved = (
                await a.db.execute(
                    text("""
                SELECT s.case_id AS "case",s.operation,s.application,
                       s.revision-1 AS submission,
                       c.digest,s.feedback,s.at,s.signature
                  FROM contribution_step s JOIN contribution_copy c ON s.copy_id=c.id
                  WHERE s.operation=:op AND s.feedback IS NOT NULL
            """),
                    dict(op=op),
                )
            ).one_or_none()
            if not saved:
                raise NotFoundError()
            if request and (request[0] != saved.case or digest != saved.signature):
                raise log.changed()
            return m.Reviewed(
                case=saved.case,
                operation=op,
                application=saved.application,
                submission=saved.submission,
                digest=saved.digest,
                at=saved.at,
                **saved.feedback,
            )
        if not request or not digest:
            raise NotFoundError()
        if await a.db.scalar(
            text("SELECT 1 FROM contribution_step WHERE operation=:id"), dict(id=op)
        ):
            raise log.changed()
        case, cmd = request
        row, view = await _review(a, case, cmd.revision, op)
        if (
            cmd.preview != view.preview
            or cmd.submission != row.revision
            or cmd.action == "approve"
            and view.missing
        ):
            raise log.changed()
        await a.finish(case, cmd.revision, op, cmd.reason)
        feedback = m.Opinion.model_validate(
            cmd.model_dump(include=set(m.Opinion.model_fields))
        )
        at = await log.append(
            a.db,
            application=row.application,
            revision=row.revision + 1,
            operation=op,
            copy_id=row.copy_id,
            signature=digest,
            action=cmd.action,
            case=case,
            feedback=feedback,
        )
        return m.Reviewed(
            case=case,
            operation=op,
            application=row.application,
            submission=row.revision,
            digest=row.digest,
            at=at,
            **feedback.model_dump(),
        )


# Only the latest submission to this officer. A later private draft after a
# return must not replace any of the fields of the submitted copy.
async def archive(a: Assigned, q: m.ArchiveQuery) -> m.Archive:
    role = a.actor_scope()
    async with a.db.begin():
        rows = (
            (
                await a.db.execute(
                    text(f"""
          WITH last AS (
            SELECT DISTINCT ON (application) application,case_id
              FROM contribution_step WHERE action='submit'
             ORDER BY application,revision DESC
          ), mine AS (
            SELECT f.*,c.received_at AS received,v.version_no AS version,
                   CASE WHEN x.action='save' THEN d.at ELSE x.at END AS at,
                   CASE WHEN d.feedback IS NOT NULL THEN d.operation END AS operation,
                   CASE WHEN x.action IN ('approve','cancel')
                     THEN x.operation END AS event
              FROM data_case c JOIN last l ON l.case_id=c.id
              JOIN ({log.FILING}) f ON f.submitted=c.source_id
              JOIN contribution_step d ON d.case_id=c.id AND d.action<>'submit'
              JOIN contribution_copy p ON p.id=d.copy_id
              JOIN user_data_version v ON v.id=p.edition
              JOIN current_contribution x ON x.application=l.application
              JOIN auth_user u ON u.id=c.assignee
              WHERE c.assignee=:actor AND c.duty=:duty AND c.closed_at IS NOT NULL
                AND c.assigned_epoch=:epoch AND u.session_epoch=:epoch
                AND u.active AND u.surface='admin' AND u.issuer=:issuer
                AND u.subject=:subject AND u.organization='sunmoon-staff'
                AND p.author<>:subject AND NOT EXISTS(
                  SELECT FROM data_case_exclusion e
                  WHERE e.case_id=c.id AND e.actor=:actor)
                AND (CASE WHEN x.action='save' THEN d.action ELSE x.action END)
                      =ANY(:actions)
          ) SELECT application,title,signature,media,received,version,at,operation,event
              FROM mine WHERE CAST(:after AS uuid) IS NULL
                OR at<(SELECT at FROM mine WHERE application=:after)
                OR (at=(SELECT at FROM mine WHERE application=:after)
                    AND application>:after)
              ORDER BY at DESC,application LIMIT :limit
        """),
                    dict(
                        **role,
                        after=q.after,
                        limit=q.limit + 1,
                        actions=[k for k, v in log.STATES.items() if v == q.state],
                    ),
                )
            )
            .mappings()
            .all()
        )
        items = [m.Closed.model_validate(r) for r in rows[: q.limit]]
        return m.Archive(
            items=items, after=items[-1].application if len(rows) > q.limit else None
        )


async def _attachment(
    a: Assigned, case: UUID, revision: int, preview: str
) -> tuple[log.Current, ContentVersion]:
    row, view = await _review(a, case, revision)
    item = view.disclosure.attachment
    if not item or view.missing:
        raise NotFoundError()
    if view.preview != preview:
        raise log.changed()
    record = await a.db.get(UserDataVersion, row.edition, populate_existing=True)
    if (
        not record
        or record.sha256 != item.sha256
        or record.size_bytes != item.size
        or record.media_type != item.media
    ):
        raise log.changed()
    return row, content_version(record)


async def attachment(
    a: Assigned, case: UUID, revision: int, preview: str, lib: UserLibraryService
) -> tuple[bytes, UUID]:
    # Only the complete file explicitly attached by the applicant. Never issue
    # a storage link or carry a database lock through object storage I/O.
    async with a.db.begin():
        row, version = await _attachment(a, case, revision, preview)
    data = await lib.verified_blob(version)
    receipt = uuid4()
    async with a.db.begin():
        latest, current = await _attachment(a, case, revision, preview)
        if row.operation != latest.operation or version != current:
            raise log.changed()
        a.db.add(
            UserDataRead(
                id=receipt,
                app="knowbase",
                at=lib.now(),
                owner_subject=row.author,
                item_id=row.material,
                version_no=row.version,
                sha256=row.sha256,
                operation="content",
                reader_role="operator",
                reader=f"staff:{a.operator.actor_id}",
                reading={
                    "kind": "contribution",
                    "application": str(row.application),
                    "submission": row.revision,
                    "case": str(case),
                    "revision": revision,
                },
            )
        )
    return data, receipt
