"""Only a KnowBase worker can hand off a confirmed request. Recovery uses GET."""

from uuid import UUID, uuid4

from pydantic import ValidationError

from app.application.errors.exceptions import ServiceUnavailableError
from app.domain.organization_delivery import ORDERS, Offer, Order, Quote, Result
from app.infrastructure.external.downstream_service import DownstreamServiceClient
from app.infrastructure.external.relation_client import service_client


def orders() -> DownstreamServiceClient:
    return service_client(
        "KNOWBENCH_LIBRARY_ORGANIZE_SERVICE_",
        "knowbench:library-organize",
        ORDERS + "/orders",
    )


async def quote(request: Quote) -> Offer:
    client = service_client(
        "KNOWBENCH_LIBRARY_QUOTE_SERVICE_", "knowbench:library-quote", ORDERS + "/quote"
    )
    raw = await client.request_json(
        "POST",
        ORDERS + "/quote",
        operation_id=str(uuid4()),
        json_body=request.model_dump(mode="json"),
    )
    try:
        return Offer.model_validate(raw)
    except ValidationError:
        raise ServiceUnavailableError(code="quote_unavailable") from None


async def send(order: Order) -> Result:
    data = await orders().request_json(
        "POST",
        ORDERS + "/orders",
        operation_id=str(order.operation_id),
        json_body=order.model_dump(mode="json"),
    )
    return Result.model_validate(data)


async def lookup(operation: UUID) -> Result:
    data = await orders().request_json(
        "GET", f"{ORDERS}/orders/{operation}", operation_id=str(operation)
    )
    return Result.model_validate(data)
