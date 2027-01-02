"""Isolate the single account-verification dependency of both review flows."""

from datetime import UTC, datetime, timedelta

import pytest

from app.application.dto.standard_check import PATH, StandardCheck
from app.application.errors.exceptions import ServiceUnavailableError
from app.infrastructure.external import standard_staff


@pytest.fixture
def registry(monkeypatch):
    return registry_service(monkeypatch)


def registry_service(monkeypatch):
    replies = []

    class Service:
        calls = replies
        eligible = True
        mismatch = False
        delay = 0
        available = True

        async def request_json(self, method, path, *, operation_id, json_body):
            assert method == "POST" and path == PATH
            check = StandardCheck.model_validate(json_body)
            assert operation_id == str(check.reference)
            replies.append(check)
            if not self.available:
                raise ServiceUnavailableError()
            return dict(
                eligible=self.eligible,
                request="0" * 64 if self.mismatch else check.digest(),
                revisions=list(range(1, len(check.participants) + 1))
                if self.eligible
                else [],
                checked_at=datetime.now(UTC) - timedelta(seconds=self.delay),
            )

    service = Service()
    monkeypatch.setattr(standard_staff, "service_client", lambda *args: service)
    return service
