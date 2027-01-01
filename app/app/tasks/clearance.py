"""Advance due deletion records without a browser or an operator's session."""

import asyncio
from datetime import UTC, datetime

from app.infrastructure.repositories.clearance import expire
from app.infrastructure.repositories.clearance_steps import advance
from app.infrastructure.storage.postgres import get_postgres
from app.infrastructure.storage.user_objects import S3UserObjects
from app.worker import celery_app
from core.config import get_settings


async def _advance() -> int:
    postgres = get_postgres()
    await postgres.init()
    try:
        at = datetime.now(UTC)
        sessions = postgres.session_factory
        for _ in range(32):
            async with sessions() as db, db.begin():
                if not await expire(db, at):
                    break
        return await advance(sessions, S3UserObjects(get_settings()), at)
    finally:
        await postgres.shutdown()


@celery_app.task(name="app.tasks.clearance.advance")
def run() -> int:
    return asyncio.run(_advance())
