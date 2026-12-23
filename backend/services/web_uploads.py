"""Uploading a ready recording from the web interface, open to every user.

Reuses the resumable chunk storage of the browser extension (uploads.py) and adds
what a user-supplied file needs: type and size checks, a quota check that includes
the new file, and cleanup of uploads abandoned by closing the tab.
"""
import asyncio
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from config import config
from database import models
from services import fsio, uploads

# An upload with no new data for this long was abandoned: every chunk is small
# enough to arrive much faster even on a slow connection.
_IDLE_MINUTES = 30
# Keep room on the shared volume for live recordings.
_FREE_SPACE_RESERVE = 500 * 1024 * 1024
_BAD_CONTENT = "Файл не похож на аудио или видео. Поддерживаются mp4, m4a, mp3, wav, webm, ogg."
# Makes "check the limits, then create" atomic within the single app process.
_start_lock = asyncio.Lock()


def detect_media_suffix(head: bytes) -> str | None:
    """Recognize a supported container by content; the file name is not proof."""
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm"
    if head.startswith(b"OggS"):
        return ".ogg"
    if head[:4] in (b"RIFF", b"RF64", b"BW64") and head[8:12] == b"WAVE":
        return ".wav"
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide"):
        return ".mp4"
    audio = head.lstrip(b"\0")  # some encoders pad the beginning of an mp3
    # MPEG Layer III sync word; the layer bits also rule out UTF-16 text (FF FE).
    if audio.startswith(b"ID3") or (len(audio) > 1 and audio[0] == 0xFF and audio[1] & 0xE6 == 0xE2):
        return ".mp3"
    return None


async def _ensure_disk_space(size_bytes: int) -> None:
    audio_dir = Path(config.AUDIO_DIR)
    try:
        await fsio.mkdir_p(audio_dir)
        free = (await fsio.run_io(shutil.disk_usage, audio_dir)).free
    except (asyncio.TimeoutError, OSError) as exc:
        raise HTTPException(503, "Хранилище временно недоступно. Повторите загрузку позже.") from exc
    if free < size_bytes + _FREE_SPACE_RESERVE:
        raise HTTPException(507, "На сервере не хватает места для записи. Сообщите администратору.")


async def _discard(meeting_id: str, user_id: int) -> bool:
    """Drop an unfinished upload entirely: it never became a meeting."""
    if not await models.delete_unfinished_upload(meeting_id, user_id):
        return False
    await fsio.unlink_quiet(Path(config.AUDIO_DIR) / f"{meeting_id}.webm.part")
    uploads._chunk_locks.pop(meeting_id, None)
    return True


def _meeting_start(started_at: datetime | None) -> str | None:
    """Check the date chosen by the user; None means "now"."""
    if started_at is None:
        return None
    if started_at.year < 2000:
        raise HTTPException(400, "Проверьте дату встречи.")
    now = datetime.now(timezone.utc)
    # The user's clock may be slightly ahead of the server's.
    if started_at > now + timedelta(minutes=5):
        raise HTTPException(400, "Дата встречи не может быть в будущем.")
    return min(started_at, now).isoformat()


async def start(
    user_id: int, *, filename: str, size_bytes: int, title: str | None,
    started_at: datetime | None = None,
) -> dict[str, Any]:
    name = Path(filename)
    if name.suffix.lower() not in uploads.ALLOWED_AUDIO_SUFFIX:
        raise HTTPException(400, "Неподдерживаемый формат файла. Подойдут mp4, m4a, mp3, wav, webm, ogg.")
    if size_bytes > uploads.MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Файл слишком большой (максимум 500 МБ). Загрузите извлечённый звук.")
    if size_bytes < 1000:
        raise HTTPException(400, "Файл пустой")
    meeting_start = _meeting_start(started_at)
    async with _start_lock:
        for meeting_id in await models.get_idle_upload_ids(
            user_id, uploads.MANUAL_UPLOAD_URL, _IDLE_MINUTES,
        ):
            await _discard(meeting_id, user_id)
        await uploads._ensure_user_upload_capacity(user_id, size_bytes)
        await _ensure_disk_space(size_bytes)
        return await uploads.start_chunked_upload(
            title=(title or "").strip() or name.stem,
            recorder_user_id=user_id,
            started_at=meeting_start,
            source_url=uploads.MANUAL_UPLOAD_URL,
        )


async def append(meeting_id: str, user_id: int, *, offset: int, chunk: bytes) -> int:
    # Tell the user about a wrong file after the first chunk, not after 500 MB.
    if offset == 0 and chunk and not detect_media_suffix(chunk[:4096]):
        await uploads._owned_upload(meeting_id, user_id)
        await _discard(meeting_id, user_id)
        raise HTTPException(400, _BAD_CONTENT)
    new_offset = await uploads.append_upload_chunk(
        meeting_id, recorder_user_id=user_id, offset=offset, chunk=chunk,
    )
    if not await models.touch_upload(meeting_id):
        # Cancelled while this chunk was being written: don't leave a stray file.
        await fsio.unlink_quiet(Path(config.AUDIO_DIR) / f"{meeting_id}.webm.part")
        raise HTTPException(404, "Upload not found")
    return new_offset


async def finish(meeting_id: str, user_id: int, *, total_bytes: int) -> None:
    await uploads.finish_chunked_upload(
        meeting_id, recorder_user_id=user_id, total_bytes=total_bytes,
        detect_suffix=detect_media_suffix,
    )


async def cancel(meeting_id: str, user_id: int) -> None:
    await uploads._owned_upload(meeting_id, user_id)
    await _discard(meeting_id, user_id)


async def recent(user_id: int) -> list[dict[str, Any]]:
    """Processing state for the uploader, without internal error details."""
    messages = {
        "error": "Не удалось обработать запись. Проверьте, что файл открывается и в нём есть звук, "
                 "и загрузите его ещё раз. Если ошибка повторится, сообщите администратору.",
        "no_show": "В записи не удалось распознать речь.",
    }
    return [
        {
            "id": str(row["id"]),
            "title": row["title"],
            "processing": row["status"] in ("transcribing", "analyzing"),
            "error": messages.get(row["status"]),
        }
        for row in await models.get_recent_uploads(user_id, uploads.MANUAL_UPLOAD_URL)
    ]
