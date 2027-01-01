"""Test operators use the same durable identity as the live desk."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.domain.security import Principal
from app.domain.security.staff_policy import VERSION
from app.infrastructure.repositories import auth_user


async def operator(db, monkeypatch, name, role):
    monkeypatch.setattr(
        auth_user, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )
    issuer = "https://identity.example.test"
    account = await auth_user.SqlUserDirectory().upsert(
        issuer=issuer,
        subject=name,
        organization="sunmoon-staff",
        surface="admin",
        username=name,
        email=None,
        display_name=name,
        roles=[role],
        scopes=[],
    )
    return Principal(
        issuer=issuer,
        subject=name,
        actor_type="user",
        surface="admin",
        audience="knowbase-admin",
        actor_id=account["id"],
        app="knowbase",
        session_epoch=account["session_epoch"],
        roles=(role,),
        authenticated_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        policy_version=VERSION,
    )
