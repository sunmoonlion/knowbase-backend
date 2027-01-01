"""The two desks use one verified login but never share the effective role."""

from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, Header, Request, Response

from app.application.audit_context import get_context, set_actor
from app.application.dto.data_desk import Command, DeskResult
from app.application.errors.exceptions import ForbiddenError, UnauthorizedError
from app.domain.security import BrowserSession
from app.infrastructure.external.supply_desk import supply_request
from app.infrastructure.repositories.data_desk import release_revoked
from app.infrastructure.security.staff import SUPPLY_JOBS, live_staff, selected_staff
from app.infrastructure.storage.staff_session import store_selection
from app.interfaces.http.data_handler import operate
from app.interfaces.http.middleware.auth import admin_auth_service as auth
from app.interfaces.http.middleware.auth import get_admin_browser_session, selectable
from core.config import get_settings

router = APIRouter(prefix="/auth/admin/data-desk", tags=["Unified data administration"])
SID = Annotated[str | None, Cookie(alias=auth.profile.session_cookie_name)]


async def entry(
    request: Request,
    response: Response,
    sid: SID = None,
    csrf: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> BrowserSession:
    response.headers["Cache-Control"] = "private, no-store"
    login = await auth.get_browser_session(sid)
    if not login or not login.staff_name or login.staff_org != "sunmoon-staff":
        raise UnauthorizedError()
    auth.validate_csrf(
        session=login,
        method=request.method,
        origin=request.headers.get("origin"),
        csrf_token=csrf,
    )
    if not login.principal.actor_id:
        raise UnauthorizedError()
    memberships = await live_staff(
        login, get_settings(), authority=auth, session_id=sid, desk=True
    )
    local = tuple(role for role in memberships if role not in SUPPLY_JOBS)
    await release_revoked(login.principal, local)
    local = selectable(local)
    if login.selected_job and login.selected_job not in local:
        login = await store_selection(sid, login, None)
    request.state.desk_areas = (["governance"] if local else []) + (
        ["supply"] if SUPPLY_JOBS.intersection(memberships) else []
    )
    set_actor(str(login.principal.actor_id))
    request.state.audit_context = get_context()
    return login


@router.get("/entry")
async def desk_entry(
    request: Request, login: Annotated[BrowserSession, Depends(entry)]
):
    return {
        "actor": login.principal.actor_id,
        "areas": request.state.desk_areas,
        "name": login.staff_name,
        "csrf": login.csrf_token,
    }


@router.post("/supply")
async def supply_desk(
    request: Request,
    command: Command,
    login: Annotated[BrowserSession, Depends(entry)],
    sid: SID = None,
) -> DeskResult:
    if not sid:
        raise UnauthorizedError()
    if "supply" not in request.state.desk_areas:
        raise ForbiddenError()
    result = await supply_request(
        command, login.principal, sid, await auth.supply_desk_token(sid)
    )
    current = await auth.get_browser_session(sid)
    if (
        not result
        or not current
        or current.principal.actor_id != login.principal.actor_id
    ):
        raise UnauthorizedError()
    return result


@router.post("/governance")
async def governance_desk(
    request: Request,
    response: Response,
    command: Command,
    login: Annotated[BrowserSession, Depends(get_admin_browser_session)],
    sid: SID = None,
) -> DeskResult:
    response.headers["Cache-Control"] = "private, no-store"
    if not sid:
        raise UnauthorizedError()

    async def select(role: str):
        return await store_selection(sid, login, role)

    async def recheck(binding: str):
        current = await auth.get_browser_session(binding)
        if not current:
            raise UnauthorizedError()
        roles = await live_staff(
            current, get_settings(), authority=auth, session_id=binding
        )
        return selected_staff(current, selectable(roles))

    return await operate(
        request, command, login, request.state.staff_roles, sid, select, recheck
    )
