"""Controlled dual-surface fixture for fast frontend contract feedback.

This process is deliberately not imported by the production bootstrap.  It
keeps local Playwright tests deterministic; the Architecture v2 container/KIND
gate still has to pair both frontends with the real Backend bootstrap.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import Cookie, FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse

from app.domain.security import Principal
from app.domain.security.staff_policy import APP, VERSION

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_origin = os.environ.get("PAIR_ORIGIN", "http://127.0.0.1:3009")
_csrf = "csrf-token-value-that-is-long-enough-1234"


def _error(status: int, code: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={
            "error": {
                "code": code,
                "message": code,
                "operation_id": "pair-fixture-operation",
            }
        },
    )


def _principal(surface: str, *, unassigned: bool = False) -> Principal:
    now = datetime.now(UTC)
    roles = (
        ()
        if unassigned
        else ((f"{APP}.operations",) if surface == "admin" else ("member",))
    )
    return Principal(
        actor_type="user",
        subject=f"pair-{surface}-subject",
        issuer="https://identity.example.test",
        app="knowbase",
        surface=surface,  # type: ignore[arg-type]
        audience=f"tpl-{surface}-pair",
        actor_id=UUID("b42cf3bb-d63e-5df5-a884-9c34286f2608"),
        display_name="Paired E2E User",
        email=f"{surface}@example.test",
        roles=roles,
        scopes=frozenset(),
        authenticated_at=now,
        expires_at=now + timedelta(hours=1),
        policy_version=f"tpl-{surface}-v2",
    )


def _session_payload(principal: Principal) -> dict[str, object]:
    return {
        "contract_version": 1,
        "authenticated": True,
        "user": {
            "actor_id": str(principal.actor_id),
            "app": principal.app,
            "surface": principal.surface,
            "display_name": principal.display_name,
            "email": principal.email,
            "roles": list(principal.roles),
            "scopes": sorted(principal.scopes),
            "expires_at": principal.expires_at.isoformat(),
        },
        "csrf_token": _csrf,
    }


def _csrf_allowed(request: Request, token: str | None) -> bool:
    return request.headers.get("origin") == _origin and token == _csrf


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "surface": "unified-backend"}


@app.get("/api/auth/admin/me", response_model=None)
async def admin_me(
    session_id: str | None = Cookie(default=None, alias="sunmoonai_knowbase_admin_sid"),
) -> Response | dict[str, object]:
    if session_id not in {"e2e-session", "no-job-session"}:
        return _error(401, "auth_required")
    return _session_payload(
        _principal("admin", unassigned=session_id == "no-job-session")
    )


@app.get("/api/auth/admin/data-desk/entry", response_model=None)
async def desk_identity(request: Request):
    sid = request.cookies.get(f"sunmoonai_{APP}_admin_sid")
    if sid not in {"no-job-session", "e2e-session"}:
        return _error(401, "auth_required")
    user = _principal("admin")
    assert user.actor_id is not None
    return {
        "actor": str(user.actor_id),
        "areas": ["governance", "supply"] if sid == "e2e-session" else [],
        "name": user.display_name,
        "csrf": _csrf,
    }


@app.post("/api/auth/admin/data-desk/{domain}", response_model=None)
async def desk_context(domain: str, request: Request):
    sid = request.cookies.get(f"sunmoonai_{APP}_admin_sid")
    if sid not in {"no-job-session", "e2e-session"}:
        return _error(401, "auth_required")
    if not _csrf_allowed(request, request.headers.get("X-CSRF-Token")):
        return _error(403, "invalid_csrf")
    if domain != "governance" or await request.json() != {"action": "context"}:
        return _error(503, "unavailable")
    job = f"{APP}.operations" if sid == "e2e-session" else None
    from app.application.dto.data_desk import DeskResult

    user = _principal("admin")
    assert user.actor_id is not None
    return DeskResult(
        app="knowbase",
        policy=VERSION,
        assigned=(job,) if job else (),
        current=job,
        nonce=_csrf,
        operator=user.actor_id,
        at=datetime.now(UTC),
    )


@app.get("/api/auth/admin/staff", response_model=None)
async def admin_staff(request: Request):
    sid = request.cookies.get(f"sunmoonai_{APP}_admin_sid")
    if sid not in {"no-job-session", "e2e-session"}:
        return _error(401, "auth_required")
    job = f"{APP}.operations" if sid == "e2e-session" else None
    return {
        "assigned": [job] if job else [],
        "current": job,
        "version": VERSION,
        "csrf_token": _csrf,
    }


@app.get("/api/auth/web/me", response_model=None)
async def web_me(
    session_id: str | None = Cookie(default=None, alias="sunmoonai_knowbase_web_sid"),
) -> Response | dict[str, object]:
    if session_id != "e2e-session":
        return _error(401, "auth_required")
    return _session_payload(_principal("web"))


@app.post("/api/auth/{surface}/logout", status_code=204)
async def logout(
    surface: str,
    request: Request,
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> Response:
    if surface not in {"admin", "web"} or not _csrf_allowed(request, csrf_token):
        return _error(403, "forbidden")
    response = Response(status_code=204)
    response.delete_cookie(f"sunmoonai_knowbase_{surface}_sid", path="/")
    return response


@app.get("/api/web/v1/personal-card", response_model=None)
async def personal_card(
    response: Response,
    session_id: str | None = Cookie(default=None, alias="sunmoonai_knowbase_web_sid"),
):
    if session_id != "e2e-session":
        return _error(401, "auth_required")
    response.headers["Cache-Control"] = "private, no-store"
    person = _principal("web")
    return dict(
        actor_id=person.actor_id,
        display_name=person.display_name,
        revision=0,
        mail_revision=3,
        reminder=1,
    )
