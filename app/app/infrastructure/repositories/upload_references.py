"""Short-lived, owner-checked pointers, never a content or display grant."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from pydantic import BaseModel
from redis.exceptions import RedisError

from app.domain.user_data import UserDataError, not_found
from app.domain.user_resolution import Resolution
from app.infrastructure.storage import redis

_LIFETIME = timedelta(minutes=15)
_PREFIX = "library:upload:"


class UploadPage(BaseModel):
    task: UUID
    resolution: UUID
    revision: int
    expires: datetime
    positions: dict[str, int]


async def issue(current: Resolution, task: UUID) -> dict[int, str]:
    positions = {uuid4().hex: i for i in current.uploads()}
    if not positions:
        return {}
    page = UploadPage(
        task=task,
        resolution=UUID(current.id),
        revision=current.revision,
        expires=datetime.now(UTC) + _LIFETIME,
        positions=positions,
    )
    key = uuid4().hex
    try:
        saved = await redis.get_redis().client.set(
            _PREFIX + key, page.model_dump_json(), ex=_LIFETIME, nx=True
        )
    except RedisError as exc:
        raise UserDataError(
            503, "upload_link_unavailable", "reopen the request"
        ) from exc
    if not saved:
        raise UserDataError(503, "upload_link_unavailable", "reopen the request")
    return {index: key + slot for slot, index in positions.items()}


async def locate(ref: str) -> tuple[UploadPage, int]:
    try:
        raw = await redis.get_redis().client.get(_PREFIX + ref[:32])
    except RedisError as exc:
        raise UserDataError(
            503, "upload_link_unavailable", "check the link again"
        ) from exc
    if raw is None:
        raise not_found("upload_link")
    page = UploadPage.model_validate_json(raw)
    index = page.positions.get(ref[32:])
    if index is None or page.expires <= datetime.now(UTC):
        raise not_found("upload_link")
    return page, index
