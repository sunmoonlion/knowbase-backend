"""The library serves real citations and no sample work."""

import httpx
import pytest

from app.main import app
from scripts.pair_fixture import app as pair


@pytest.mark.asyncio
@pytest.mark.parametrize("server", [app, pair], ids=["application", "browser-fixture"])
async def test_no_sample_work(server):
    key = "00000000-0000-5000-8000-000000000001"
    retired = (
        ("GET", f"runs/{key}"),
        ("GET", f"runs/{key}/events"),
        ("POST", f"runs/{key}/actions"),
        ("GET", f"reference/sources/{key}"),
        ("GET", f"retrieved-sources/{key}"),
    )
    transport = httpx.ASGITransport(app=server)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver/api/web/v1/"
    ) as client:
        statuses = {
            path: (await client.request(method, path)).status_code
            for method, path in retired
        }
        assert statuses == dict.fromkeys(statuses, 404)
        assert (
            await client.get("http://testserver/api/auth/web/me")
        ).status_code == 401
        if server is app:
            assert (await client.get(f"citations/{key}/source")).status_code == 401
