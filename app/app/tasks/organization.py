"""A periodic pass can only submit work with no prior hand-off."""

import asyncio

from app.infrastructure.repositories.organization_delivery import pump
from app.infrastructure.storage.postgres import get_postgres
from app.worker import celery_app


async def _advance() -> int:
    postgres = get_postgres()
    await postgres.init()
    try:
        return await pump(postgres.session_factory)
    finally:
        await postgres.shutdown()


@celery_app.task(name="app.tasks.organization.advance")
def advance() -> int:
    return asyncio.run(_advance())
