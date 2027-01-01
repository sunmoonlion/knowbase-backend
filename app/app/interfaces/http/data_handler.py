"""Internal data desk shared by the governance and supply APIs."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from hmac import compare_digest
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel

from app.application.audit_context import get_context, set_actor
from app.application.dto.data_desk import (
    Candidate,
    Change,
    Choose,
    Command,
    Context,
    DeskResult,
    Inspect,
)
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    UnauthorizedError,
)
from app.domain.security import BrowserSession, Principal
from app.domain.security.staff_policy import ACTIONS, APP, VERSION
from app.infrastructure.repositories.data_desk import (
    DUTIES,
    SUPERVISOR,
    excluded,
    process,
)
from app.infrastructure.security.staff import selected_staff
from app.infrastructure.storage.redis import get_redis

PRESENCE = APP + ":desk:online:"


class Active(BaseModel):
    binding: str
    label: str


async def operate(
    request: Request,
    command: Command,
    login: BrowserSession,
    roles: tuple[str, ...],
    binding: str,
    select: Callable[[str], Awaitable[BrowserSession]],
    recheck: Callable[[str], Awaitable[BrowserSession]],
) -> DeskResult:
    p = login.principal
    if p.app != APP or p.surface != "admin" or not p.actor_id or not p.session_epoch:
        raise UnauthorizedError()
    set_actor(str(p.actor_id))
    request.state.audit_context = get_context()
    request.state.staff_policy_version = VERSION
    redis = get_redis().client
    if not isinstance(command, Context):
        if command.policy != VERSION or not compare_digest(
            login.csrf_token, command.nonce
        ):
            raise AppException("staff_session_changed", 409)
    if isinstance(command, Choose):
        if command.role not in roles:
            raise ForbiddenError()
        login = await select(command.role)
    current = selected_staff(login, roles).principal
    job = next(iter(current.roles), None)
    result = DeskResult(
        app=APP,
        current=job,
        assigned=roles,
        policy=VERSION,
        operator=p.actor_id,
        at=datetime.now(UTC),
        nonce=login.csrf_token,
    )
    if job in DUTIES:
        record = Active(binding=binding, label=login.staff_name or str(p.actor_id))
        await redis.set(PRESENCE + str(p.actor_id), record.model_dump_json(), ex=90)
    if isinstance(command, (Context, Choose)):
        return result
    if job not in ACTIONS["data_queue"]:
        raise ForbiddenError()
    request.state.human_role = job
    request.state.ai_role = "not_required"

    async def verify(actor: UUID) -> Principal:
        key = binding
        if actor != p.actor_id:
            raw = await redis.get(PRESENCE + str(actor))
            if not raw or job != SUPERVISOR:
                raise ForbiddenError()
            key = Active.model_validate_json(raw).binding
        checked = await recheck(key)
        if checked.principal.actor_id != actor:
            raise ForbiddenError()
        return checked.principal

    if isinstance(command, Change):
        now = await recheck(binding)
        if now.principal.roles != current.roles or now.csrf_token != login.csrf_token:
            raise ForbiddenError()
    answer = await process(result, command, verify)
    if isinstance(command, Inspect) and job == SUPERVISOR:
        candidates = []
        skip = {p.actor_id}
        skip.update(await excluded(command.case_id))
        async for key in redis.scan_iter(match=PRESENCE + "*", count=40):
            value = await redis.get(key)
            if not value:
                continue
            actor = UUID(key.removeprefix(PRESENCE))
            if actor in skip:
                continue
            try:
                checked = await verify(actor)
            except (ForbiddenError, UnauthorizedError):
                continue
            if checked.roles == (answer.items[0].duty,):
                candidates.append(
                    Candidate(
                        actor_id=actor, label=Active.model_validate_json(value).label
                    )
                )
        answer = answer.model_copy(
            update={"candidates": sorted(candidates, key=lambda m: m.label)}
        )
    return answer
