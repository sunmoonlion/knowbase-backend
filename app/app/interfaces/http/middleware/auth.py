from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Cookie, Depends, Header, Request
from starlette.concurrency import run_in_threadpool

from app.application.audit_context import get_context, set_actor
from app.application.errors.exceptions import ForbiddenError, UnauthorizedError
from app.application.services.auth_service import AuthService
from app.bootstrap.auth import build_auth_service
from app.domain.security import BrowserSession, Principal
from app.domain.security.staff_policy import QUALIFICATIONS
from app.infrastructure.repositories.data_desk import release_revoked
from app.infrastructure.security import ServiceIdentityVerifier
from app.infrastructure.security.staff import (
    authorize_action,
    live_staff,
    selected_staff,
)
from app.infrastructure.storage.staff_session import store_selection
from core.config import get_settings

_settings = get_settings()
_admin_profile = _settings.browser_profile("admin")
_web_profile = _settings.browser_profile("web")
admin_auth_service = build_auth_service("admin", _settings)
web_auth_service = build_auth_service("web", _settings)
service_identity_verifier = ServiceIdentityVerifier(_settings)


async def _session(
    *,
    service: AuthService,
    request: Request,
    session_id: str | None,
    csrf_token: str | None,
) -> BrowserSession:
    session = await service.get_browser_session(session_id)
    if session is None or session.principal.actor_type != "user":
        raise UnauthorizedError()
    service.validate_csrf(
        session=session,
        method=request.method,
        origin=request.headers.get("origin"),
        csrf_token=csrf_token,
    )
    set_actor(str(session.principal.actor_id))
    request.state.audit_context = get_context()
    return session


def selectable(memberships: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(job for job in memberships if job not in QUALIFICATIONS)


async def get_admin_browser_session(
    request: Request,
    session_id: str | None = Cookie(
        default=None, alias=_admin_profile.session_cookie_name
    ),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> BrowserSession:
    session = await _session(
        service=admin_auth_service,
        request=request,
        session_id=session_id,
        csrf_token=csrf_token,
    )
    if request.url.path == "/api/auth/admin/logout" and request.method == "POST":
        return session
    roles = await live_staff(
        session, _settings, authority=admin_auth_service, session_id=session_id
    )
    await release_revoked(session.principal, roles)
    request.state.qualifications = frozenset(roles).intersection(QUALIFICATIONS)
    roles = selectable(roles)
    request.state.staff_roles = roles
    current = selected_staff(session, roles)
    if session.selected_job and not current.principal.roles:
        # Once observed, revocation must survive reassignment to the same role.
        cleared = await store_selection(session_id, session, None)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            raise ForbiddenError(code="assignment_revoked")
        current = selected_staff(cleared, roles)
    return current


async def recheck_admin_access(request: Request) -> Principal:
    """Revalidate the same login and assignments after I/O."""
    current = await get_admin_browser_session(
        request,
        request.cookies.get(_admin_profile.session_cookie_name),
        request.headers.get("X-CSRF-Token"),
    )
    return await require_knowbase_admin(current, request)


async def get_web_browser_session(
    request: Request,
    session_id: str | None = Cookie(
        default=None, alias=_web_profile.session_cookie_name
    ),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> BrowserSession:
    return await _session(
        service=web_auth_service,
        request=request,
        session_id=session_id,
        csrf_token=csrf_token,
    )


async def recheck_web_access(request: Request) -> Principal:
    session = await get_web_browser_session(
        request,
        request.cookies.get(_web_profile.session_cookie_name),
        request.headers.get("X-CSRF-Token"),
    )
    return session.principal


async def get_admin_current_user(
    session: Annotated[BrowserSession, Depends(get_admin_browser_session)],
) -> Principal:
    return session.principal


async def get_web_current_user(
    session: Annotated[BrowserSession, Depends(get_web_browser_session)],
) -> Principal:
    return session.principal


async def require_knowbase_admin(
    session: Annotated[BrowserSession, Depends(get_admin_browser_session)],
    request: Request,
) -> Principal:
    await run_in_threadpool(authorize_action, request, session.principal)
    return session.principal


async def get_internal_service_principal(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> Principal:
    scheme, _, encoded = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not encoded or " " in encoded:
        raise UnauthorizedError(
            "A Bearer service identity is required", code="service_auth_required"
        )
    principal = await service_identity_verifier.verify(
        encoded, required_scopes=frozenset()
    )
    set_actor(principal.subject)
    request.state.audit_context = get_context()
    return principal


def require_internal_scopes(*required: str) -> Callable[..., Awaitable[Principal]]:
    required_set = frozenset(required)

    async def dependency(
        request: Request,
        authorization: str | None = Header(default=None, alias="Authorization"),
    ) -> Principal:
        scheme, _, encoded = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not encoded or " " in encoded:
            raise UnauthorizedError(
                "A Bearer service identity is required",
                code="service_auth_required",
            )
        principal = await service_identity_verifier.verify(
            encoded, required_scopes=required_set
        )
        set_actor(principal.subject)
        request.state.audit_context = get_context()
        return principal

    return dependency
