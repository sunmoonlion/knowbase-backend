"""Discard closed and expired transfer objects without depending on an open browser."""

import asyncio
from datetime import UTC, datetime

from app.infrastructure.repositories.staging_cleanup import clean
from app.infrastructure.storage.postgres import get_postgres
from app.infrastructure.storage.user_objects import S3UserObjects
from app.worker import celery_app
from core.config import get_settings


async def _clean() -> int:
    settings = get_settings()
    postgres = get_postgres()
    await postgres.init()
    try:
        async with postgres.session_factory() as db:
            return await clean(
                db,
                datetime.now(UTC),
                S3UserObjects(settings),
                settings.user_data_prefix,
            )
    finally:
        await postgres.shutdown()


@celery_app.task(name="app.tasks.library_transfers.cleanup")
def cleanup() -> int:
    return asyncio.run(_clean())
