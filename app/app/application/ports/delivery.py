"""本次事务允许的投递操作，由创建会话的一方提供。"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.application.dto.outbox import OutboxEvent


class Transaction(Protocol):
    @property
    def info(self) -> Mapping[str, object]: ...


@dataclass(frozen=True)
class Delivery[S]:
    enqueue: Callable[[S, OutboxEvent], Awaitable[UUID]]
    check_lease: Callable[[S], Awaitable[None]]


def delivery_for[S: Transaction](session: S) -> Delivery[S]:
    port = session.info.get("task_delivery")
    if not isinstance(port, Delivery):
        raise RuntimeError("Missing transaction delivery port")
    return port
