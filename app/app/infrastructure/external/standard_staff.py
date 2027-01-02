"""The knowledge API checks staff conflicts without customer credentials."""

from pydantic import ValidationError

from app.application.dto.standard_check import PATH, SCOPE, Separation, StandardCheck
from app.application.errors.exceptions import (
    BadRequestError,
    ForbiddenError,
    ServiceUnavailableError,
    UnauthorizedError,
)
from app.infrastructure.external.relation_client import service_client


async def check_staff(request: StandardCheck) -> Separation:
    try:
        client = service_client("KNOWSERVICE_STANDARD_CONFLICT_SERVICE_", SCOPE, PATH)
        response = await client.request_json(
            "POST",
            PATH,
            operation_id=str(request.reference),
            json_body=request.model_dump(mode="json"),
        )
        verdict = Separation.model_validate(response)
    except (ValidationError, BadRequestError, UnauthorizedError):
        raise ServiceUnavailableError(code="standard_check_unavailable") from None
    if not verdict.current_for(request):
        raise ServiceUnavailableError(code="standard_check_mismatch")
    return verdict


def require_separation(check: StandardCheck | None, proof: Separation) -> None:
    """Recheck the evidence after acquiring the local write lock."""
    if not check or not proof.eligible or not proof.current_for(check):
        raise ForbiddenError()
