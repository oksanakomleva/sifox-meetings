"""Synthetic audio on the recorder's private output, never into the meeting."""
import asyncio
from pathlib import Path
from urllib.parse import urlsplit

from config import config
from services.manual_meetings import normalize_meeting_url


def configured_room() -> str | None:
    if config.APP_ENV != "staging" or not config.STAGING_E2E_ROOM_URL:
        return None
    try:
        room = normalize_meeting_url(config.STAGING_E2E_ROOM_URL)
    except ValueError:
        return None
    return room if urlsplit(room).hostname == "telemost.yandex.ru" else None


def fixture_path() -> Path:
    return Path(__file__).resolve().parents[1] / "tests" / "e2e" / "test_audio.wav"


async def play_fixture(sink: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "paplay", "--device", sink, str(fixture_path()),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        if await asyncio.wait_for(proc.wait(), timeout=65):
            raise RuntimeError("Не удалось подать тестовый звук на вход рекордера")
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
