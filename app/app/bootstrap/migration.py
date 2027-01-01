"""Explicit, one-shot Alembic migration process for the Backend image."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from alembic import command
from app.infrastructure.semantic_foundation import approved_index
from core.config import get_settings


async def install_foundation() -> None:
    engine = create_async_engine(get_settings().migration_url, poolclass=NullPool)
    try:
        async with AsyncSession(engine) as session, session.begin():
            await approved_index(session, install=True)
    finally:
        await engine.dispose()


def _config() -> Config:
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    return config


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the canonical Backend migration chain"
    )
    parser.add_argument(
        "command",
        choices=("upgrade", "current"),
        help="upgrade applies the requested revision; current is read-only",
    )
    parser.add_argument("revision", nargs="?", default="head")
    args = parser.parse_args()
    config = _config()
    if args.command == "upgrade":
        command.upgrade(config, args.revision)
        if args.revision == "head":
            asyncio.run(install_foundation())
    else:
        if args.revision != "head":
            parser.error("current does not accept a revision")
        command.current(config, verbose=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
