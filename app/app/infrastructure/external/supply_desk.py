"""Forward an exchanged token without browser headers or roles."""

import hashlib
import ssl
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from app.application.dto.data_desk import Command, DeskResult, Inspect
from app.application.errors.exceptions import AppException, ServiceUnavailableError
from app.domain.security import Principal
from core.config import get_settings


def _matches(command: Command, result: DeskResult) -> bool:
    if result.app != "knowfeed" or any(
        item.kind not in ("job", "return") for item in result.items
    ):
        return False
    if not isinstance(command, Inspect):
        return result.source_review is None
    if len(result.items) != 1 or result.policy != command.policy:
        return False
    row = result.items[0]
    if row.id != command.case_id or row.revision != command.revision:
        return False
    expected = row.kind == "return" and row.action == "detail"
    if not expected:
        return result.source_review is None
    return (
        result.source_review is not None
        and result.source_id is not None
        and row.assigned
        and row.duty == result.current == "knowfeed.collect_ops"
        and row.duty in result.assigned
    )


async def supply_request(
    command: Command | None, login: Principal, sid: str, token: str
) -> DeskResult | None:
    url = get_settings().supply_desk_url
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.path not in ("", "/")
        or parsed.fragment
        or parsed.query
    ):
        raise ServiceUnavailableError(code="supply_desk_unavailable")
    key = hashlib.sha256(("supply-desk\0" + sid).encode()).hexdigest()
    digest = hashlib.sha256((login.issuer + "\0" + login.subject).encode()).hexdigest()
    try:
        async with httpx.AsyncClient(
            verify=ssl.create_default_context(),
            follow_redirects=False,
            trust_env=False,
            timeout=10,
        ) as client:
            answer = await client.request(
                "POST" if command else "DELETE",
                url.rstrip("/") + "/api/internal/v1/data-desk",
                headers={
                    "Authorization": "Bearer " + token,
                    "X-Desk-Login": key,
                    "X-Desk-Owner": digest,
                },
                json=command.model_dump(mode="json") if command else None,
            )
        if command is None and answer.status_code == 204:
            return None
        if answer.status_code in (401, 403, 404, 409, 422):
            raise AppException("supply_request_rejected", answer.status_code)
        if answer.status_code == 200 and command is not None:
            result = DeskResult.model_validate_json(answer.content)
            if _matches(command, result):
                return result
    except (httpx.HTTPError, OSError, ValidationError):
        pass
    raise ServiceUnavailableError(code="supply_desk_unavailable")
