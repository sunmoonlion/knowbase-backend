"""Only the requested evidence field leaves storage. No signed URLs or worker calls."""

import base64
import json
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from app.application.dto import private_evidence as m
from app.application.dto.governed_editions import Open
from app.application.errors.exceptions import AppException, NotFoundError
from app.application.services.user_library_service import UserLibraryService
from app.domain.library_reader import ReadWindow, reading_page
from app.domain.user_data import UserDataError
from app.domain.user_library import ContentVersion
from app.infrastructure.external.first_page import read_first_page
from app.infrastructure.repositories.intake_case import Assigned

_BLOCK = 2048
_ROWS = 12


@dataclass(frozen=True)
class Piece:
    content: str
    filename: str | None
    size: int
    more: bool


def _piece(
    cmd: m.Inspect | Open, body: bytes, more: bool = False, suffix: str = "txt"
) -> Piece:
    if not body:
        raise NotFoundError()
    if cmd.action == "export":
        value = base64.b64encode(body).decode("ascii")
        return Piece(value, f"evidence-{cmd.operation}.{suffix}", len(body), False)
    return Piece(body.decode("utf-8"), None, len(body), more)


def _original(version: ContentVersion, cmd: m.Inspect | Open, body: bytes) -> Piece:
    if cmd.action == "export":
        # Do not auto-open untrusted originals, including HTML and spreadsheets.
        return _piece(cmd, body, suffix="bin")
    if version.media_type.startswith("text/"):
        content = body.decode("utf-8", "replace")
        start = cmd.part * _BLOCK
        return _piece(
            cmd, content[start : start + _BLOCK].encode(), len(content) > start + _BLOCK
        )
    if version.media_type.startswith("application/vnd.openxmlformats"):
        if cmd.part * _ROWS > 100_000:
            raise NotFoundError()
        page = reading_page(
            version,
            body,
            ReadWindow(sha256=version.sha256, offset=cmd.part * _ROWS, limit=_ROWS),
        )
        display = "\n".join("\t".join(s or "" for s in r.values) for r in page.rows)
        return _piece(cmd, display.encode(), page.offset + len(page.rows) < page.total)
    if cmd.part:
        raise NotFoundError()
    first = read_first_page(version.media_type, body)
    if not first:
        raise AppException("preview_unavailable", 409)
    return _piece(cmd, first.encode())


_SQL = {
    "text": """
   SELECT CASE WHEN :all THEN t.body ELSE substring(t.body FROM :start FOR :size) END,
          char_length(t.body)>=:start+:size
    FROM user_data_text t JOIN user_data_rendition r ON t.rendition_id=r.id
   WHERE r.id=:ref AND r.version_id=:version AND r.kind='text' AND r.status='ready'
 """,
    "pages": """
   SELECT string_agg(p.text,chr(10) ORDER BY p.page),bool_or(p.pos<p.n)
    FROM (SELECT p.*,row_number() OVER(ORDER BY page) pos,count(*) OVER() n
          FROM user_data_page p JOIN user_data_rendition r ON p.rendition_id=r.id
          WHERE r.id=:ref AND r.version_id=:version AND r.kind='pages'
            AND r.status='ready') p
    WHERE :all OR p.pos=:start
 """,
    "table": """
    SELECT jsonb_agg(to_jsonb(line)-'pos'-'n' ORDER BY pos)::text,max(pos)<max(n)
     FROM (SELECT f.ordinal,f.page,f.row_no,f.sheet,f.cell,f.label,
                 f.value,f.unit,f.currency,f.period_end,
                 row_number() OVER(ORDER BY f.ordinal) pos, count(*) OVER() n
           FROM user_data_fact_raw f JOIN user_data_rendition r ON r.id=f.rendition_id
           WHERE r.id=:ref AND r.version_id=:version AND r.kind='table'
             AND r.status='ready' AND f.item_id=:material AND f.version_no=:edition
     ) line
    WHERE :all OR (pos>=:start AND pos<:start+:size)
 """,
}


async def piece(
    a: Assigned,
    lib: UserLibraryService,
    material: UUID,
    number: int,
    ref: UUID,
    cmd: m.Inspect | Open,
) -> Piece:
    version = await lib.repo.version(str(material), number)
    if not version:
        raise NotFoundError()
    if cmd.field in ("original", "source") and str(ref) != version.id:
        raise NotFoundError()
    if cmd.field == "source":
        if cmd.part:
            raise NotFoundError()
        data = json.dumps(
            {
                "media_type": version.media_type,
                "size": version.size_bytes,
                "sha256": version.sha256,
                "disclosed_on": version.disclosed_on,
            },
            default=str,
        )
        return _piece(cmd, data.encode(), suffix="json")
    if cmd.field == "original":
        try:
            body = await lib.verified_blob(version)
            return await run_in_threadpool(_original, version, cmd, body)
        except UserDataError as exc:
            raise AppException(exc.code, exc.status) from None

    size = {"text": _BLOCK, "pages": 1, "table": _ROWS}[cmd.field]
    async with a.db.begin():
        row = (
            await a.db.execute(
                text(_SQL[cmd.field]),
                dict(
                    ref=ref,
                    version=version.id,
                    material=material,
                    edition=version.version_no,
                    all=cmd.action == "export",
                    start=cmd.part * size + 1,
                    size=size,
                ),
            )
        ).one_or_none()
    if row is None or row[0] is None:
        raise NotFoundError()
    return _piece(
        cmd, row[0].encode(), bool(row[1]), "json" if cmd.field == "table" else "txt"
    )
