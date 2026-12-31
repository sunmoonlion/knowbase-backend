"""The knowledge API checks staff conflicts without customer credentials."""

import os
from datetime import UTC, datetime
from functools import lru_cache

from pydantic import ValidationError

from app.application.dto.standard_check import PATH, SCOPE, Separation, StandardCheck
from app.application.errors.exceptions import (
    BadRequestError,
    ServiceUnavailableError,
    UnauthorizedError,
)
from app.infrastructure.external.downstream_service import DownstreamServiceClient
from core.config import get_settings


@lru_cache(maxsize=1)
def _client() -> DownstreamServiceClient:
    def setting(key: str) -> str:
        return os.getenv("KNOWSERVICE_STANDARD_CONFLICT_SERVICE_" + key, "").strip()

    origin = os.getenv("KNOWSERVICE_INTERNAL_URL", "").strip()
    base = get_settings()
    if (
        not origin.startswith("https://")
        or setting("SCOPE") != SCOPE
        or setting("DISCOVERY_URL") != base.casdoor_discovery_endpoint
        or not setting("BACKCHANNEL_ENDPOINT")
        or (
            base.is_production
            and not setting("BACKCHANNEL_ENDPOINT").startswith("https://")
        )
    ):
        raise ServiceUnavailableError(code="standard_check_unconfigured")
    settings = base.model_copy(
        update=dict(
            downstream_base_url=origin,
            downstream_client_id=setting("CLIENT_ID"),
            downstream_client_secret=setting("CLIENT_SECRET"),
            downstream_scope=SCOPE,
            downstream_allowed_path_prefixes=PATH,
            downstream_verify_ssl=True,
            downstream_http_timeout_seconds=5,
            casdoor_backchannel_endpoint=setting("BACKCHANNEL_ENDPOINT"),
        )
    )
    try:
        settings.require_downstream_identity()
    except ValueError:
        raise ServiceUnavailableError(code="standard_check_unconfigured") from None
    return DownstreamServiceClient(settings)


async def check_staff(request: StandardCheck) -> Separation:
    try:
        response = await _client().request_json(
            "POST",
            PATH,
            operation_id=str(request.trial),
            json_body=request.model_dump(mode="json"),
        )
        verdict = Separation.model_validate(response)
    except (ValidationError, BadRequestError, UnauthorizedError):
        raise ServiceUnavailableError(code="standard_check_unavailable") from None
    if (
        verdict.request != request.digest()
        or not -2 <= (datetime.now(UTC) - verdict.checked_at).total_seconds() <= 15
        or len(verdict.revisions)
        != (len(request.participants) if verdict.eligible else 0)
    ):
        raise ServiceUnavailableError(code="standard_check_mismatch")
    return verdict
