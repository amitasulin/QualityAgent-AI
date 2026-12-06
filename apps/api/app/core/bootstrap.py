"""Recreate the schema and demo data on an empty database.

Render's free Postgres expires after 30 days. Because the project must keep
running without a paid plan, a fresh free database can appear at any time.
When BOOTSTRAP_DEMO_DATA is enabled, the API detects an empty database and
loads the schema plus the demo dataset once, in the background.
"""
import logging
from pathlib import Path

from sqlalchemy import text

from app.core.database import engine

logger = logging.getLogger("qualityagent.bootstrap")

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

SCRIPTS = (
    "init.sql",
    "2026-11-14_attachments.sql",
    "2026-11-26_two_factor.sql",
    "2026-11-26_token_version.sql",
    "2026-11-28_last_login.sql",
)


async def _run_script(sql: str) -> None:
    async with engine.connect() as conn:
        raw = await conn.get_raw_connection()
        # asyncpg's simple query protocol accepts a whole script at once, so
        # dollar-quoted function bodies survive without naive splitting.
        await raw.driver_connection.execute(sql)


async def bootstrap_if_needed() -> None:
    try:
        async with engine.connect() as conn:
            exists = await conn.scalar(
                text("SELECT to_regclass('public.organizations') IS NOT NULL")
            )
        if exists:
            return

        logger.info("Empty database detected: loading schema and demo data")
        for name in SCRIPTS:
            await _run_script((DATA_DIR / name).read_text(encoding="utf-8-sig"))
            logger.info("Applied %s", name)
        logger.info("Demo database is ready")
    except Exception:  # noqa: BLE001 - a failed bootstrap must not kill the API
        logger.exception("Database bootstrap failed")
