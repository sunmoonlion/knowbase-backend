"""Read the current issued documents for one already authorized purpose."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ServiceUnavailableError
from app.domain import meaning_work as m
from app.domain.semantic_catalog import fingerprint

HEADERS = """
 SELECT a.operation,v.batch,v.code,v.context,v.version,v.term,v.revision,
        v.kind,v.document->>'name' AS name,v.digest,a.action,a.created_at
"""
TABLES = """
 FROM semantic_action a JOIN semantic_revision v ON v.version=a.version
"""


async def released(db: AsyncSession, context: str) -> list[m.Snapshot]:
    # Choose the head before checking its disposition. Retiring, blocking or
    # damaging a later revision cannot make an older one eligible again.
    rows = await db.execute(
        text(
            """
           WITH newest AS (
             SELECT DISTINCT ON (v.term) p.event,p.manifest,p.digest
             FROM semantic_publication p JOIN semantic_action a ON a.operation=p.event
             JOIN semantic_revision v USING(version)
             WHERE p.context=:ctx ORDER BY v.term,v.revision DESC,p.sequence DESC)
        """
            + HEADERS
            + ",v.document,n.manifest,n.digest AS lock,i.digest AS intake"
            + TABLES
            + """
          JOIN newest n ON n.event=a.operation
          JOIN semantic_intake i USING(batch,code)
          WHERE a.action='publish' ORDER BY v.kind,v.term
        """
        ),
        dict(ctx=context),
    )
    result: list[m.Snapshot] = []
    for row in rows.mappings():
        data = dict(row)
        manifest, lock, intake = (
            data.pop("manifest"),
            data.pop("lock"),
            data.pop("intake"),
        )
        doc = m.Snapshot.model_validate(data)
        if (
            doc.context != context
            or fingerprint(manifest) != lock
            or manifest.get("action") != "publish"
            or manifest.get("version") != str(doc.version)
            or manifest.get("digest") != doc.digest
            or manifest.get("context") != context
            or manifest.get("source") != intake
            or manifest.get("policy") != "meaning-1"
            or fingerprint(
                [str(doc.term), doc.revision, intake, context, data["document"]]
            )
            != doc.digest
        ):
            raise ServiceUnavailableError(code="catalog_unavailable")
        result.append(doc)
    return result
