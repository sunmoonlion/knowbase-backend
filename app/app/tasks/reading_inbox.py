"""Only the worker has the credentials to check first-visit receipts."""

import asyncio

from app.infrastructure.messaging.reading_inbox import check_waiting
from app.infrastructure.storage.postgres import get_postgres
from app.worker import celery_app


async def _check() -> int:
    postgres = get_postgres()
    await postgres.init()
    try:
        async with postgres.session_factory() as db:
            return await check_waiting(db)
    finally:
        await postgres.shutdown()


@celery_app.task(name="app.tasks.reading_inbox.check")
def check() -> int:
    return asyncio.run(_check())
