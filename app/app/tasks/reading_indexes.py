"""Only the KnowBase worker may catch up missing indexes."""

import asyncio

from app.infrastructure.repositories.reading_indexes import collect_missing
from app.infrastructure.storage.postgres import get_postgres
from app.worker import celery_app
from core.config import get_settings


async def _collect() -> int:
    postgres = get_postgres()
    await postgres.init()
    try:
        async with postgres.session_factory() as db, db.begin():
            return await collect_missing(db, get_settings())
    finally:
        await postgres.shutdown()


@celery_app.task(name="app.tasks.reading_indexes.collect")
def collect() -> int:
    return asyncio.run(_collect())
