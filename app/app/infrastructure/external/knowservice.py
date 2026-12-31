"""Configure one purpose-specific service identity per trusted route."""

import os
from functools import lru_cache

from app.application.errors.exceptions import ServiceUnavailableError
from app.infrastructure.external.downstream_service import DownstreamServiceClient
from core.config import get_settings


@lru_cache(maxsize=2)
def service_client(prefix: str, scope: str, path: str) -> DownstreamServiceClient:
    def setting(key: str) -> str:
        return os.getenv(prefix + key, "").strip()

    origin = os.getenv("KNOWSERVICE_INTERNAL_URL", "").strip()
    base = get_settings()
    if (
        not origin.startswith("https://")
        or setting("SCOPE") != scope
        or setting("DISCOVERY_URL") != base.casdoor_discovery_endpoint
        or not setting("BACKCHANNEL_ENDPOINT")
        or (
            base.is_production
            and not setting("BACKCHANNEL_ENDPOINT").startswith("https://")
        )
    ):
        raise ServiceUnavailableError(code="service_relation_unconfigured")
    settings = base.model_copy(
        update=dict(
            downstream_base_url=origin,
            downstream_client_id=setting("CLIENT_ID"),
            downstream_client_secret=setting("CLIENT_SECRET"),
            downstream_scope=scope,
            downstream_allowed_path_prefixes=path,
            downstream_verify_ssl=True,
            downstream_http_timeout_seconds=5,
            casdoor_backchannel_endpoint=setting("BACKCHANNEL_ENDPOINT"),
        )
    )
    try:
        settings.require_downstream_identity()
    except ValueError:
        raise ServiceUnavailableError(code="service_relation_unconfigured") from None
    return DownstreamServiceClient(settings)
