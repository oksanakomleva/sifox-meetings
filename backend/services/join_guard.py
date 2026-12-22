"""Exclusive recorder ownership across scheduler ticks, replicas and deployments."""
from urllib.parse import urlsplit

import asyncpg

from config import config


def room_key(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path.rstrip("/")
    if host == "zoom.us" or host.endswith(".zoom.us"):
        return "zoom:" + path.rsplit("/", 1)[-1]
    return host + path


async def try_own(url: str):
    # Session locks need a dedicated connection; idle long recordings must not
    # exhaust the API pool. A second worker never waits and never opens Chromium.
    conn = await asyncpg.connect(config.DATABASE_URL, timeout=10, command_timeout=10)
    try:
        if await conn.fetchval(
            "SELECT pg_try_advisory_lock(hashtextextended($1, 173))", room_key(url)
        ):
            return conn
    except BaseException:
        conn.terminate()
        raise
    await conn.close(timeout=5)
    return None
