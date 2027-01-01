"""Clean one conditional version at a time. Never retry an issued DELETE."""

import hashlib
from datetime import datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.user_data import UserObjects
from app.domain.library_intake import Manifest
from app.domain.user_data import UserDataError, conflict
from app.infrastructure.models.library_intake import UploadItem as Row
from app.infrastructure.repositories.library_transfers import expired, root


def temporary_keys(row: Row, base: str) -> dict[str, str]:
    file = Manifest.model_validate(row.manifest)
    keys = {f"{base}/parts/{i}": row.parts.get(str(i), "") for i in range(file.count)}
    if not row.receipt or row.receipt["action"] == "reference":
        keys[f"{base}/original"] = file.sha256
    return keys


async def temporary_absent(
    db: AsyncSession, store: UserObjects, item: UUID, version: int, original: str
) -> bool:
    rows = await db.scalars(
        select(Row).where(
            Row.receipt["material_id"].astext == str(item),
            Row.receipt["version_no"].astext == str(version),
        )
    )
    # Resolve the namespace from this pinned edition even after a prefix change.
    prefix = original.rpartition("/library/")[0].rsplit("/", 2)[0]
    for row in rows:
        if not row.cleaned:
            return False
        base = root(prefix, row)
        if (
            row.receipt
            and row.receipt["action"] != "reference"
            and original != f"{base}/original"
        ):
            raise conflict("object_changed", "Upload storage location changed")
        for key, digest in temporary_keys(row, base).items():
            if await store.identify(key, digest) is not None:
                return False
    return True


async def _inspect(store: UserObjects, key: str, digest: str) -> tuple[str, str | None]:
    # An interrupted part PUT can predate the recording of its hash. Its key
    # belongs only to this closed upload, never to the accepted original.
    if not digest:
        try:
            digest = hashlib.sha256(await store.get(key)).hexdigest()
        except UserDataError as exc:
            if exc.code != "storage_missing":
                raise
    return digest, await store.identify(key, digest)


async def _claim(
    db: AsyncSession, key: UUID, now: datetime, store: UserObjects, prefix: str
) -> tuple[str, str] | bool:
    async with db.begin():
        row = await db.scalar(
            select(Row)
            .where(Row.id == key, ~Row.cleaned)
            .with_for_update(skip_locked=True)
        )
        if not row:
            return False
        if expired(row, now):
            row.state = "expired"
        if row.state not in {"expired", "removed", "saved"}:
            return False
        history = row.cleanup or {}
        base = history.get("base") or root(prefix, row)
        issued = history.get("issued", {}).copy()
        outcomes = {}
        intent = None
        for path, digest in temporary_keys(row, base).items():
            old = issued.get(path)
            try:
                digest, tag = await _inspect(
                    store, path, old["digest"] if old else digest
                )
            except (TimeoutError, UserDataError) as exc:
                outcomes[path] = (
                    exc.code if isinstance(exc, UserDataError) else "timeout"
                )
                continue
            if tag is None:
                outcomes[path] = "absent"
            elif old or history.get("prior"):
                outcomes[path] = (
                    "changed" if old and tag != old["tag"] else "unconfirmed"
                )
            else:
                issued[path] = dict(digest=digest, tag=tag, at=now.isoformat())
                outcomes[path] = "issued"
                intent = (path, tag)
                break
        row.cleanup = dict(
            prior=bool(history.get("prior")),
            base=base,
            issued=issued,
            checked=now.isoformat(),
            outcomes=outcomes,
        )
        row.cleaned = all(status == "absent" for status in outcomes.values())
        return intent or row.cleaned


async def clean(
    db: AsyncSession, now: datetime, store: UserObjects, prefix: str, limit: int = 20
) -> int:
    async with db.begin():
        pending = list(
            await db.scalars(
                select(Row.id)
                .where(
                    ~Row.cleaned,
                    or_(Row.expires_at <= now, Row.state.in_(("removed", "saved"))),
                )
                .order_by(
                    Row.cleanup["checked"].astext.nulls_first(), Row.expires_at, Row.id
                )
                .limit(limit)
            )
        )
    done = 0
    for key in pending:
        while True:
            result = await _claim(db, key, now, store, prefix)
            if isinstance(result, bool):
                done += int(result)
                break
            try:
                await store.erase(*result)
            except (UserDataError, TimeoutError):
                # The durable version intent leaves only observation available.
                continue
    return done
