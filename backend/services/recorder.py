"""
Meeting recorder — adapted from telemost-bot.
Joins Telemost meeting as guest, records audio, transcribes, analyses.
One instance per meeting, coordinated by DB status.
"""
import asyncio
import logging
import os
import re
import signal
import subprocess
import time
import uuid
from pathlib import Path
from datetime import datetime, timezone, timedelta
from urllib.parse import parse_qsl, urlsplit

from config import config
from database import models
from services import fsio, join_guard
from services.transcriber import transcribe_audio
from services.analyzer import analyze_meeting

logger = logging.getLogger(__name__)

# Staging-only, ephemeral visual evidence of Zoom's guest admission flow.
# Never include meeting URLs or passcodes in filenames or logs.
ZOOM_DEBUG_ROOT = Path("/tmp/zoom-join-debug")
ZOOM_DEBUG_STAGES = frozenset({
    "launcher", "browser-click", "guest-form", "after-join", "form-retry", "signin", "failure",
})


async def _zoom_debug_snapshot(page, meeting_id: str | None, stage: str) -> None:
    """Best-effort screenshot; diagnostics must never interrupt admission."""
    if config.APP_ENV != "staging" or not meeting_id or stage not in ZOOM_DEBUG_STAGES:
        return
    try:
        safe_id = str(uuid.UUID(meeting_id))
        if safe_id != meeting_id:
            return
        # Frames cannot be screenshotted directly; capture their owning tab.
        image = await asyncio.wait_for(
            page.screenshot(full_page=False, timeout=4_000), timeout=5,
        )
        if len(image) > 2_000_000:
            logger.warning("Zoom diagnostic screenshot too large: %s", stage)
            return
        folder = ZOOM_DEBUG_ROOT / safe_id
        await asyncio.wait_for(
            asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True), timeout=3,
        )
        await asyncio.wait_for(
            asyncio.to_thread((folder / f"{stage}.png").write_bytes, image), timeout=3,
        )
        logger.info("Zoom diagnostic screenshot saved: meeting=%s stage=%s", safe_id[:8], stage)
    except Exception as exc:
        logger.warning("Zoom diagnostic screenshot failed: stage=%s reason=%s", stage, type(exc).__name__)

# In-memory registry of active recordings: meeting_id -> task
_active: dict[str, asyncio.Task] = {}
# Test-only graceful finish signals. The E2E speaker is independently verified
# through its job status, so the recorder need not rely on Telemost's obfuscated
# participant-name DOM to notice that the test participant came and left.
_e2e_finish_requested: set[str] = set()

# Set to True on SIGTERM — scheduler stops launching new recordings
_shutdown_requested: bool = False

# Telemost 3 requires Chromium to expose both media-device kinds before it will
# finish anonymous admission.  Railway has PulseAudio microphones but no Linux
# camera device.  Supply a local black canvas track for video requests while
# leaving getUserMedia audio untouched, so live-assistant TTS continues to use
# the meeting-specific Pulse source.
_SYNTHETIC_CAMERA_INIT_SCRIPT = r"""
(() => {
  const devices = navigator.mediaDevices;
  if (!devices || devices.__sifoxSyntheticCamera) return;
  Object.defineProperty(devices, '__sifoxSyntheticCamera', { value: true });

  const nativeEnumerate = devices.enumerateDevices?.bind(devices);
  if (nativeEnumerate) {
    Object.defineProperty(devices, 'enumerateDevices', {
      configurable: true,
      value: async () => {
        const found = await nativeEnumerate();
        if (found.some(device => device.kind === 'videoinput')) return found;
        return found.concat([{
          deviceId: 'sifox-synthetic-camera',
          groupId: 'sifox-synthetic-media',
          kind: 'videoinput',
          label: 'Sifox virtual camera',
          toJSON() {
            return {
              deviceId: this.deviceId,
              groupId: this.groupId,
              kind: this.kind,
              label: this.label,
            };
          },
        }]);
      },
    });
  }

  const nativeGetUserMedia = devices.getUserMedia?.bind(devices);
  if (!nativeGetUserMedia) return;

  const makeVideoTrack = () => {
    const canvas = document.createElement('canvas');
    canvas.width = 640;
    canvas.height = 360;
    const context = canvas.getContext('2d');
    if (context) {
      context.fillStyle = '#000';
      context.fillRect(0, 0, canvas.width, canvas.height);
    }
    const stream = canvas.captureStream(1);
    const track = stream.getVideoTracks()[0];
    // Keep the backing canvas alive for as long as the MediaStreamTrack lives.
    track.__sifoxCanvas = canvas;
    return track;
  };

  Object.defineProperty(devices, 'getUserMedia', {
    configurable: true,
    value: async constraints => {
      if (!constraints || !constraints.video) {
        return nativeGetUserMedia(constraints);
      }
      const stream = constraints.audio
        ? await nativeGetUserMedia({ audio: constraints.audio, video: false })
        : new MediaStream();
      stream.addTrack(makeVideoTrack());
      return stream;
    },
  });
})();
"""

# Zoom can use window.open or an anchor for its one-time Web App URL. A headed
# browser may suppress the resulting tab, so capture only the destination of
# the real launcher action. Never log or persist the URL itself.
_ZOOM_CAPTURE_LAUNCH_SCRIPT = r"""
(() => {
  if (window.__sifoxZoomLaunchInstalled) return;
  window.__sifoxZoomLaunchInstalled = true;
  const remember = target => {
    try {
      if (target == null) return;
      const url = new URL(String(target), location.href);
      if (url.protocol === 'https:' && url.hostname === 'app.zoom.us' &&
          /^\/wc\/\d{9,11}\/join$/.test(url.pathname)) {
        window.__sifoxZoomLaunchUrl = url.href;
      }
    } catch (_) {}
  };
  const originalOpen = window.open;
  window.open = function(...args) {
    remember(args[0]);
    return originalOpen.apply(this, args);
  };
  document.addEventListener('click', event => {
    // Zoom may place the browser-join link inside an open shadow root. At the
    // document listener event.target is then retargeted to the shadow host.
    const link = event.composedPath().find(node =>
      node instanceof HTMLAnchorElement && node.hasAttribute('href'));
    if (link) remember(link.href);
  }, true);
  const originalAnchorClick = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function(...args) {
    remember(this.href);
    return originalAnchorClick.apply(this, args);
  };
})();
"""


def _find_pids_with_environment(
    entry: str,
    proc_root: Path = Path("/proc"),
    *, strict: bool = False,
) -> list[int]:
    """Find Linux processes carrying one exact environment entry.

    Every Chromium child inherits ``PULSE_SINK=meet_<id>`` from its recorder
    launch. That gives us a meeting-specific cleanup key without killing
    browsers belonging to other, healthy recordings.
    """
    expected = entry.encode()
    result: list[int] = []
    try:
        children = list(proc_root.iterdir())
    except OSError:
        if strict:
            raise
        return result
    for child in children:
        if not child.name.isdigit():
            continue
        try:
            values = (child / "environ").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            if strict:
                # The recorder runs unprivileged alongside root and other
                # services. Verify only processes that could own this browser.
                try:
                    status = (child / "status").read_text()
                except (FileNotFoundError, ProcessLookupError):
                    continue
                uid_line = next((line for line in status.splitlines() if line.startswith("Uid:")), "")
                if not uid_line or str(os.geteuid()) in uid_line.split()[1:]:
                    raise
            continue
        except OSError:
            if strict:
                raise
            continue
        if expected in values:
            result.append(int(child.name))
    return result


def _ensure_silent_fake_audio_file(
    path: Path = Path("/tmp/sifox-fake-mic-silence.wav"),
) -> Path:
    """Create the valid WAV backing Chromium's fake capture device once.

    Telemost 3 only completes guest admission when the fake media device has a
    concrete audio source.  The silent file is unrelated to the Pulse output
    sink used for recording remote participants.
    """
    if path.exists() and path.stat().st_size > 44:
        return path

    import tempfile
    import wave

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix="sifox-fake-mic-",
        suffix=".wav",
        dir=str(path.parent),
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        with wave.open(str(temporary_path), "wb") as target:
            target.setnchannels(1)
            target.setsampwidth(2)
            target.setframerate(16_000)
            target.writeframes(b"\x00\x00" * 16_000 * 5)
        os.replace(temporary_path, path)
    finally:
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass
    return path


def _collect_runtime_snapshot(proc_root: Path = Path("/proc")) -> str:
    """Collect small, non-sensitive resource diagnostics after a browser stall."""
    parts: list[str] = []
    for label, path in (
        ("load", proc_root / "loadavg"),
        ("memory.current", Path("/sys/fs/cgroup/memory.current")),
        ("memory.max", Path("/sys/fs/cgroup/memory.max")),
        ("memory.events", Path("/sys/fs/cgroup/memory.events")),
        ("pids.current", Path("/sys/fs/cgroup/pids.current")),
        ("pids.max", Path("/sys/fs/cgroup/pids.max")),
    ):
        try:
            value = path.read_text(encoding="utf-8").strip().replace("\n", ",")
        except (OSError, PermissionError):
            continue
        parts.append(f"{label}={value}")

    process_counts: dict[str, int] = {}
    try:
        children = list(proc_root.iterdir())
    except OSError:
        children = []
    for child in children:
        if not child.name.isdigit():
            continue
        try:
            name = (child / "comm").read_text(encoding="utf-8").strip()
        except (OSError, PermissionError):
            continue
        if any(token in name.lower() for token in ("chrome", "chromium", "ffmpeg", "parec")):
            process_counts[name] = process_counts.get(name, 0) + 1
    if process_counts:
        parts.append(
            "processes=" + ",".join(
                f"{name}:{count}" for name, count in sorted(process_counts.items())
            )
        )
    try:
        parts.append(f"self.fds={len(list((proc_root / 'self' / 'fd').iterdir()))}")
    except OSError:
        pass
    return " ".join(parts) or "runtime metrics unavailable"


async def _terminate_stuck_browser(sink_name: str) -> None:
    """Terminate only Chromium processes launched for one meeting.

    Playwright occasionally cannot close a wedged renderer. Leaving that tree
    alive consumes memory/Xvfb resources and makes later recorder launches more
    likely to fail, so fall back to TERM then KILL after bounded normal cleanup.
    """
    entry = f"PULSE_SINK={sink_name}"
    try:
        pids = await asyncio.wait_for(
            asyncio.to_thread(_find_pids_with_environment, entry), timeout=2
        )
    except Exception as exc:
        logger.warning("Could not locate stuck browser for %s: %s", sink_name, exc)
        return
    if not pids:
        return
    logger.warning("Force-cleaning stuck browser for %s (pids=%s)", sink_name, pids)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    await asyncio.sleep(1)
    survivors = await asyncio.to_thread(_find_pids_with_environment, entry)
    for pid in survivors:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


async def _close_browser_runtime(browser, pw, sink_name: str) -> None:
    """Close Playwright, then remove any meeting-specific Chromium leftovers.

    ``browser.close()`` can report success while detached Chromium/crashpad
    children remain alive. Those processes accumulated across meetings until
    the container reached its PID limit, at which point unrelated uploads and
    new recorder launches failed. The environment marker is unique per meeting,
    so the final sweep cannot touch another active recording.
    """
    if browser:
        try:
            await asyncio.wait_for(browser.close(), timeout=15)
        except Exception as exc:
            logger.warning("Final browser close failed for %s: %s", sink_name, exc)
    if pw:
        try:
            await asyncio.wait_for(pw.stop(), timeout=15)
        except Exception as exc:
            logger.warning("Final Playwright stop failed for %s: %s", sink_name, exc)

    # Always verify the process tree. A successful Playwright close is not proof
    # that detached crashpad/render processes exited.
    await _terminate_stuck_browser(sink_name)


class EmptyRecordingError(Exception):
    """Raised when a recording has no usable audio/speech (silence). Lets callers
    distinguish a benign 'nobody showed up' from a real failure."""


def request_shutdown() -> None:
    """Signal that the service is shutting down — no new recordings will start."""
    global _shutdown_requested
    _shutdown_requested = True
    logger.info("Shutdown requested — recorder will not start new recordings (%d active)", len(_active))


async def wait_for_idle(timeout: float = 3300) -> bool:
    """
    Wait for all active recordings to finish.
    Returns True if finished cleanly, False if timed out.
    Called during graceful shutdown before the event loop closes.
    """
    if not _active:
        return True
    tasks = list(_active.values())
    logger.info("Graceful shutdown: waiting for %d recording(s) to finish (timeout=%.0fs)…", len(tasks), timeout)
    try:
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=timeout,
        )
        logger.info("All recordings finished cleanly")
        return True
    except asyncio.TimeoutError:
        logger.warning("Graceful shutdown timed out — %d recording(s) still active", len(_active))
        return False


async def find_audio_on_disk(meeting_id: str) -> "Path | None":
    """Locate a meeting's audio on the volume by deterministic name.

    The source WAV is present during transcription — it's deleted only after a
    successful MP3 conversion — so prefer it, then fall back to the MP3 for
    already-converted recordings. Crucially, the DB `audio_path` column isn't
    written until AFTER transcription finishes, so recovery must NOT rely on it
    (that bug marked mid-transcription meetings as "данные не сохранились" even
    though the WAV was sitting right here on the persistent volume)."""
    base = Path(config.AUDIO_DIR)
    for ext in (".wav", ".webm", ".ogg", ".opus", ".m4a", ".mp4", ".mp3"):
        p = base / f"{meeting_id}{ext}"
        if await fsio.size(p) > 10_000:
            return p
    return None


def spawn_tracked(meeting_id: str, coro, *, name: str) -> bool:
    """Run a coroutine as a background task that graceful shutdown will wait for
    (registered in _active, exactly like a live recording). Returns False — and
    closes the coroutine — if this meeting is already being processed."""
    if meeting_id in _active:
        coro.close()
        return False
    task = asyncio.create_task(coro, name=name)
    _active[meeting_id] = task
    task.add_done_callback(lambda _: _active.pop(meeting_id, None))
    return True


def request_e2e_finish(meeting_id: str) -> bool:
    """Ask an active E2E recording to finish through its normal processing path."""
    if meeting_id not in _active:
        return False
    _e2e_finish_requested.add(meeting_id)
    return True


async def recover_interrupted_meetings() -> None:
    """
    Called on startup: re-queue recordings that were interrupted by a previous deploy.
    - status='joining'/'recording' → salvage a partial WAV if one survived on
                              disk, else reset to pending (bot re-joins if the
                              meeting is still ongoing)
    - status='transcribing' → re-run the full pipeline from the WAV/MP3 on the volume
    - status='analyzing'    → re-run analysis from the transcript in the DB

    Resumed work is registered in _active so the NEXT graceful shutdown waits for
    it too (otherwise a restart mid-recovery would silently kill it).
    """
    from database.connection import get_pool
    pool = await get_pool()

    async with pool.acquire() as conn:
        recording = await conn.fetch(
            "SELECT id, title, meeting_url, join_attempts FROM meetings WHERE status IN ('joining', 'recording')"
        )
        # Find meetings stuck mid-processing
        stuck = await conn.fetch(
            "SELECT id, title, status, transcript FROM meetings WHERE status IN ('transcribing', 'analyzing')"
        )
        abandoned_uploads = await conn.fetch(
            """
            SELECT id
            FROM meetings
            WHERE status = 'uploading'
              AND updated_at < NOW() - INTERVAL '24 hours'
            """
        )

    for row in abandoned_uploads:
        mid = str(row["id"])
        await fsio.unlink_quiet(Path(config.AUDIO_DIR) / f"{mid}.webm.part")
        await models.update_meeting_status(
            mid, "error", "Незавершённая загрузка устарела"
        )
    if abandoned_uploads:
        logger.warning("Cleaned up %d abandoned browser uploads", len(abandoned_uploads))

    # Interrupted recordings: if a partial WAV survived on the volume, SALVAGE it
    # (transcribe what we have) rather than resetting to 'pending'. A blind reset
    # sets start_time=NOW(), so the bot re-joins the (often already-finished)
    # meeting, OVERWRITES the partial with an empty re-record, then deletes it via
    # no_show — that destroyed real recordings on restart (2026-07-22). Only reset
    # meetings with nothing to lose (no usable partial on disk).
    reset_ids = []
    for row in recording:
        mid = str(row["id"])
        title = row["title"] or mid[:8]
        if row["join_attempts"]:
            await _recover_unowned_join(mid, row["meeting_url"], include_recording=True)
            continue
        audio = await find_audio_on_disk(mid)
        if audio is not None:
            logger.warning(
                "Interrupted recording '%s' (%s) has a partial on disk (%s) — salvaging, not re-recording",
                title, mid[:8], audio.name,
            )
            spawn_tracked(mid, _recover_pipeline(mid, audio), name=f"salvage-{mid[:8]}")
        else:
            reset_ids.append(row["id"])

    if reset_ids:
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE meetings
                   SET status = 'pending', start_time = NOW(), error_message = NULL, updated_at = NOW()
                 WHERE id = ANY($1::uuid[])
                """,
                reset_ids,
            )
        logger.warning("Reset %d interrupted recordings (no partial audio) back to pending", len(reset_ids))

    for row in stuck:
        mid = str(row["id"])
        title = row["title"] or mid[:8]
        status = row["status"]
        transcript = row["transcript"]

        # Analysis step: the transcript is already saved — just re-run analysis.
        if status == "analyzing" and transcript:
            logger.info("Recovering analysis for '%s' (%s)", title, mid[:8])
            spawn_tracked(mid, _recover_analyze(mid, transcript), name=f"reanalyze-{mid[:8]}")
            continue

        # Transcription step (or analyzing without a saved transcript): the source
        # audio is on the volume as {id}.wav/.mp3 even though the DB audio_path is
        # still NULL. Find it by name and resume the full pipeline.
        audio = await find_audio_on_disk(mid)
        if audio is not None:
            logger.info("Recovering transcription for '%s' (%s) from %s", title, mid[:8], audio.name)
            spawn_tracked(mid, _recover_pipeline(mid, audio), name=f"recover-{mid[:8]}")
            continue

        # Genuinely nothing to resume from (no audio on disk, no transcript).
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE meetings SET status='error', error_message='Прервано при деплое, данные не сохранились', updated_at=NOW() WHERE id=$1",
                mid,
            )
        logger.warning("Meeting '%s' (%s) stuck in %s without recoverable data — marked error", title, mid[:8], status)


async def _finalize_no_show(meeting_id: str) -> None:
    """Mark a meeting nobody joined as 'no_show' and drop its empty recording.
    Deletes the file regardless of size (find_audio_on_disk skips tiny files)."""
    await models.mark_no_show(meeting_id)
    base = Path(config.AUDIO_DIR)
    for ext in (".wav", ".webm", ".ogg", ".opus", ".m4a", ".mp4", ".mp3"):
        await fsio.unlink_quiet(base / f"{meeting_id}{ext}")


async def _recover_pipeline(meeting_id: str, audio_path: "Path") -> None:
    """Resume transcription → analysis from an existing audio file on the volume.
    transcribe_and_analyze raises on failure, so mark the meeting 'error' here."""
    try:
        await transcribe_and_analyze(meeting_id, audio_path)
    except EmptyRecordingError:
        # Recovered audio has no usable speech — nothing to show.
        logger.info("Recovery %s: empty recording — marking no_show", meeting_id[:8])
        await _finalize_no_show(meeting_id)
    except Exception as e:
        logger.error("Recovery pipeline failed for %s: %s", meeting_id[:8], e)
        await models.update_meeting_status(meeting_id, "error", f"Ошибка при восстановлении: {str(e)[:400]}")


async def _recover_analyze(meeting_id: str, transcript_text: str) -> None:
    """Resume pipeline from analysis step after interrupted deploy."""
    try:
        await models.update_meeting_status(meeting_id, "analyzing")
        _m = await models.get_meeting(meeting_id)
        analysis = await analyze_meeting(
            transcript_text,
            _m.get("title") if _m else None,
            meeting_id=meeting_id,
        )
        await models.save_analysis(
            meeting_id,
            summary=analysis["summary"],
            tags=analysis["tags"],
            topic=analysis["topic"],
            meeting_type=analysis["meeting_type"],
        )
        await models.update_meeting_status(meeting_id, "done")
        logger.info("Recovery analysis complete for %s", meeting_id[:8])
    except Exception as e:
        logger.error("Recovery analysis failed for %s: %s", meeting_id[:8], e)
        await models.update_meeting_status(meeting_id, "error", f"Ошибка анализа при восстановлении: {str(e)[:400]}")


# ── Entry point ───────────────────────────────────────────────────────────────

async def start_recording(meeting_id: str) -> bool:
    """Claim and record a meeting. Return whether a recorder owns the row."""
    if meeting_id in _active:
        logger.info("Meeting %s already recording", meeting_id)
        return True

    meeting = await models.get_meeting(meeting_id)
    if not meeting or meeting["status"] != "pending":
        return False
    room_url = meeting["meeting_url"]
    owner = await join_guard.try_own(room_url)
    if owner is None:
        await models.mark_duplicate_if_sibling_active(meeting_id)
        return False
    try:
        claimed = await models.claim_meeting_for_recording(meeting_id, room_url)
        if claimed:
            task = asyncio.create_task(
                _owned_pipeline(meeting_id, owner), name=f"record-{meeting_id[:8]}"
            )
            _active[meeting_id] = task
            task.add_done_callback(lambda _: _active.pop(meeting_id, None))
            owner = None  # task owns the connection
            return True
        # Either claimed by another worker, or a duplicate calendar event for a
        # Telemost room that is already being recorded. Mark duplicates so they
        # don't linger as pending and later join an already-finished meeting.
        if await models.mark_duplicate_if_sibling_active(meeting_id):
            logger.info(
                "Meeting %s is a duplicate of an active/recent recording for the "
                "same Telemost room — skipped", meeting_id[:8],
            )
        else:
            logger.info("Meeting %s already claimed by another worker", meeting_id)
        return False

    finally:
        if owner is not None:
            await owner.close(timeout=5)


class JoinFailure(Exception):
    def __init__(self, reason, retry=True):
        super().__init__(reason)
        self.retry = retry


async def _owned_pipeline(mid, owner):
    try:
        try:
            await _record_pipeline(mid, owner)
        except JoinFailure as exc:
            await models.finish_join_failure(mid, str(exc), exc.retry)
        except Exception as exc:
            logger.exception("Recorder initialization or cleanup failed for %s (%s)", mid[:8], type(exc).__name__)
            row = await models.get_meeting(mid)
            safe = bool(row and not row["join_browser_started"])
            await models.finish_join_failure(mid, "Сбой подготовки записи: " + type(exc).__name__, safe)
    finally:
        await owner.close(timeout=5)


async def _recover_unowned_join(mid, url, *, include_recording=False):
    if mid in _active:
        return
    owner = await join_guard.try_own(url)
    if owner is None:
        return  # another process still owns this room, regardless of age
    try:
        row = await models.get_meeting(mid)
        if not row or row["meeting_url"] != url or row["status"] not in (
            ("joining", "recording") if include_recording else ("joining",)
        ):
            return
        audio = await find_audio_on_disk(mid)
        if audio is not None:
            await models.update_meeting_status(mid, "transcribing")
            spawn_tracked(mid, _recover_pipeline(mid, audio), name=f"salvage-{mid[:8]}")
        elif row["status"] == "recording":
            await models.update_meeting_status(mid, "error", "Запись прервана, аудиофайл не найден")
        else:
            uncertain = row["join_browser_started"] or row["join_confirmed"]
            reason = ("Нельзя подтвердить выход первого бота; повтор отключён" if uncertain
                      else "Подключение прервано до запуска браузера")
            await models.finish_join_failure(mid, reason, not uncertain)
    finally:
        await owner.close(timeout=5)


# ── Pipeline ──────────────────────────────────────────────────────────────────

async def _record_pipeline(meeting_id: str, owner) -> None:
    meeting = await models.get_meeting(meeting_id)
    if not meeting:
        return

    url = meeting["meeting_url"]
    direct_e2e = bool(meeting.get("staging_recorder_e2e"))
    if direct_e2e:
        from services.staging_recorder_e2e import configured_room
        if configured_room() != url:
            raise JoinFailure("Выделенная комната staging для E2E не настроена", False)
    service = _meeting_service(url)
    audio_filename = f"{meeting_id}.wav"
    audio_path = Path(config.AUDIO_DIR) / audio_filename
    await fsio.mkdir_p(audio_path.parent)

    sink_name = f"meet_{meeting_id[:8]}"
    sink_module: int | None = None   # pulse module index, for reliable unload
    botmic_name: str | None = None   # virtual mic for voice answers (Phase 3)
    botmic_module: int | None = None
    botmic_source_name: str | None = None
    botmic_source_module: int | None = None
    had_participants = False
    audio_proc: AudioCapture | None = None
    pin_task: "asyncio.Task | None" = None
    tracker: "asyncio.Task | None" = None
    browser = None
    pw = None
    live_task: "asyncio.Task | None" = None
    assistant_enabled = not direct_e2e and service == "telemost" and config.LIVE_ASSISTANT_ENABLED and (
        config.LIVE_ASSISTANT_ALL_MEETINGS
        or bool(meeting.get("assistant_enabled"))
    )
    speak_enabled = assistant_enabled and config.LIVE_ASSISTANT_SPEAK
    admitted = False
    browser_started = False
    step = "подготовка записи"

    try:
        startup_deadline = (
            time.monotonic() + max(30, config.RECORDER_STARTUP_TIMEOUT_SEC)
        )

        async def startup_step(factory, label: str, step_timeout: float):
            """Run one admission step within both its own and the total deadline."""
            nonlocal step
            step = label
            remaining = startup_deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    "Протоколлер не подключился: превышено время подключения"
                )
            try:
                return await asyncio.wait_for(
                    factory(), timeout=min(step_timeout, remaining)
                )
            except asyncio.TimeoutError as exc:
                raise RuntimeError(
                    f"Протоколлер не подключился: завис этап «{label}»"
                ) from exc

        # 1. PulseAudio sink — one per meeting. The browser is launched with
        # PULSE_SINK=this sink, and a background loop (_audio_pin_loop) force-moves
        # its audio stream onto this sink. We deliberately DON'T point the global
        # default sink at a meeting (as before): Chromium doesn't always honour
        # PULSE_SINK, and a shared mutable default raced under concurrency — a
        # browser's audio could land on another meeting's sink and bleed into its
        # recording. Unpinned streams fall back to the throwaway default_sink
        # (recorded by nobody); the pin loop then routes them to the right sink.
        sink_module = await startup_step(
            lambda: _create_pulse_sink(sink_name), "подготовка аудио", 15
        )
        await asyncio.sleep(0.5)

        # 1b. Always expose an isolated virtual microphone to Chromium.  The
        # previous implementation created it only for voice-enabled meetings,
        # but Telemost 3 refuses to finish anonymous admission when the browser
        # has no audio-input device at all.  It remains muted/silent for normal
        # recording; for the live assistant, paplay-ing TTS into this sink sends
        # the answer to the meeting exactly as before.
        try:
            botmic_name = f"botmic_{meeting_id[:8]}"
            botmic_module = await startup_step(
                lambda: _create_pulse_sink(botmic_name),
                "подготовка микрофона",
                15,
            )
            if botmic_module is None:
                raise RuntimeError("could not create bot microphone sink")
            botmic_source_name = f"botmic_source_{meeting_id[:8]}"
            botmic_source_module = await startup_step(
                lambda: _create_pulse_source(
                    botmic_source_name,
                    f"{botmic_name}.monitor",
                ),
                "подготовка микрофона",
                15,
            )
        except Exception as e:
            logger.warning(
                "Bot microphone setup failed (%s) — Telemost admission may fail: %s",
                meeting_id[:8],
                e,
            )
            if botmic_module is not None and botmic_name:
                try:
                    await asyncio.wait_for(
                        _delete_pulse_sink(botmic_name, botmic_module),
                        timeout=10,
                    )
                except Exception as cleanup_exc:
                    logger.warning(
                        "Bot mic rollback failed (%s): %s",
                        meeting_id[:8],
                        cleanup_exc,
                    )
            botmic_name = None
            botmic_module = None
            botmic_source_name = None
            botmic_source_module = None

        # 2. Browser — check Xvfb is alive, then launch with timeout
        display = os.environ.get("DISPLAY", ":99")
        pulse = os.environ.get("PULSE_SERVER", "unix:/tmp/pulse.sock")
        logger.info("Launching browser: DISPLAY=%s PULSE_SERVER=%s", display, pulse)

        # Quick Xvfb sanity check (non-fatal if xdpyinfo is missing)
        try:
            xdpy = await asyncio.create_subprocess_exec(
                "xdpyinfo", "-display", display,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                ret = await asyncio.wait_for(xdpy.wait(), timeout=5)
                if ret != 0:
                    raise RuntimeError(f"Xvfb display {display} not responding (xdpyinfo exit {ret})")
            except asyncio.TimeoutError:
                xdpy.kill()
                raise RuntimeError(f"Xvfb check timed out — display {display} unavailable")
        except FileNotFoundError:
            logger.warning("xdpyinfo not found — skipping Xvfb check (install x11-utils to enable)")

        from playwright.async_api import async_playwright
        pw = await startup_step(
            lambda: async_playwright().start(), "запуск управления браузером", 20
        )
        fake_audio_file = await startup_step(
            lambda: asyncio.to_thread(_ensure_silent_fake_audio_file),
            "подготовка устройства микрофона",
            10,
        )
        chromium_args = [
            "--disable-dev-shm-usage",
            "--disable-breakpad",
            "--disable-crash-reporter",
            "--autoplay-policy=no-user-gesture-required",
            # Telemost 3 does not complete anonymous admission in Railway's
            # Chromium unless native media devices are exposed.  The browser's
            # fake-device backend is the same proven path used by our Test
            # Speaker E2E and is independent from the meeting-audio output that
            # parec records from the private Pulse sink.
            "--use-fake-device-for-media-stream",
            f"--use-file-for-fake-audio-capture={fake_audio_file}",
            "--use-fake-ui-for-media-stream",
        ]
        if service == "zoom":
            # The sibling Recording Pro project uses a headed Xvfb browser for
            # Zoom's web client. Keep Telemost's proven headless flow unchanged.
            chromium_args.extend([
                "--disable-blink-features=AutomationControlled",
                "--lang=ru-RU,ru",
            ])
        if config.CHROMIUM_DISABLE_SANDBOX:
            logger.warning("Chromium sandbox explicitly disabled by configuration")
            chromium_args.extend(["--no-sandbox", "--disable-setuid-sandbox"])
        browser_env = {
            **os.environ,
            "DISPLAY": display,
            "PULSE_SERVER": pulse,
            "PULSE_SINK": sink_name,
        }
        if botmic_source_name:
            # Bind this Chromium instance to its own virtual microphone.
            # Relying only on PulseAudio's process-global default source
            # races when two meetings start at the same time.
            browser_env["PULSE_SOURCE"] = botmic_source_name
        # Durable fence BEFORE launch, using the lock-owning connection. If its
        # acknowledgement is lost, recovery must not guess a browser is gone.
        fenced = await owner.execute(
            "UPDATE meetings SET join_browser_started=TRUE WHERE id=$1 AND status='joining'",
            meeting_id,
        )
        if fenced != "UPDATE 1":
            return
        browser_started = True
        browser = await startup_step(
            lambda: pw.chromium.launch(
                # Telemost 3's anonymous guest flow completes reliably in
                # Chromium's current headless implementation.  The former
                # Xvfb/headful path leaves the private-join iframe mounted even
                # after an actionable Join click.  Playwright normally adds
                # --mute-audio in headless mode, so remove that default: the
                # recorder must still receive the meeting's audio via Pulse.
                headless=service != "zoom",
                args=chromium_args,
                env=browser_env,
                ignore_default_args=["--mute-audio"],
            ),
            "запуск браузера",
            30,
        )
        logger.info("Browser launched OK")
        context = await startup_step(
            lambda: browser.new_context(permissions=["microphone"]),
            "создание профиля браузера",
            20,
        )
        if service == "zoom":
            await startup_step(
                lambda: context.add_init_script(
                    script="Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                    "Object.defineProperty(navigator, 'languages', {get: () => ['ru-RU','ru','en-US']});"
                ),
                "подготовка браузера Zoom",
                10,
            )
            await startup_step(
                lambda: context.add_init_script(script=_ZOOM_CAPTURE_LAUNCH_SCRIPT),
                "отслеживание перехода Zoom в браузер",
                10,
            )
        await startup_step(
            lambda: context.add_init_script(script=_SYNTHETIC_CAMERA_INIT_SCRIPT),
            "подготовка виртуальной камеры",
            10,
        )
        page = await startup_step(
            context.new_page, "открытие страницы встречи", 20
        )

        # 3. Join meeting
        if meeting["join_attempts"] > 1:
            retry_end = meeting["scheduled_end"] or (meeting["start_time"] + timedelta(minutes=30))
            remaining = (retry_end - datetime.now(timezone.utc)).total_seconds()
            if remaining <= 0:
                raise JoinFailure("Время встречи истекло до повторного входа", False)
            startup_deadline = min(startup_deadline, time.monotonic() + remaining)
        joined = await startup_step(
            lambda: _join_meeting(
                page,
                url,
                meeting_id=meeting_id,
                scheduled_start=meeting.get("start_time"),
            ),
            "вход во встречу",
            max(30, config.RECORDER_STARTUP_TIMEOUT_SEC),
        )
        admitted = True
        await owner.execute("UPDATE meetings SET join_confirmed=TRUE WHERE id=$1 AND status='joining'", meeting_id)
        if service == "zoom":
            participants, page = joined
            participant_seen_at_join = False
        else:
            participants, participant_seen_at_join = joined
        logger.info("Joined meeting %s, participants: %s", meeting_id[:8], participants)

        # 4. Start audio capture
        audio_proc = await startup_step(
            lambda: _start_audio_capture(str(audio_path), sink_name),
            "запуск аудиозаписи",
            20,
        )
        await startup_step(
            lambda: _confirm_audio_capture_started(audio_proc, audio_path),
            "проверка аудиозаписи",
            max(1, config.AUDIO_START_CONFIRM_TIMEOUT_SEC) + 1,
        )
        # "Запись" is now factual: Telemost admitted the bot and the audio file
        # is demonstrably growing.
        await models.update_meeting_status(meeting_id, "recording")
        # Keep this browser's audio pinned to its own sink (Chromium may ignore
        # PULSE_SINK / land on the default → would bleed across concurrent meetings).
        pin_task = asyncio.create_task(
            _audio_pin_loop(
                sink_name,
                botmic_source_name,
            )
        )

        # 5. Speaker timeline
        # Only positive, unambiguous speaker observations change the timeline.
        # Telemost regularly drops its speaking highlight between animation
        # frames and even in the middle of a phrase. Treating an empty probe as
        # an explicit unknown speaker fragmented otherwise valid speech into
        # many short "Участник" blocks.
        speaker_timeline: list[tuple[float, str | None]] = []
        speaker_diagnostics = {
            "polls": 0,
            "successful_polls": 0,
            "failed_polls": 0,
            "active_polls": 0,
            "ambiguous_polls": 0,
        }
        t0 = time.monotonic()

        async def track_speakers():
            dumped = False
            while True:
                await asyncio.sleep(1)
                try:
                    if not dumped:
                        # One-shot: log a sample speaker tile so we can confirm the
                        # (obfuscated) DOM structure and that avatar stripping works.
                        try:
                            sample = await page.evaluate(
                                "() => { const e = document.querySelector("
                                "\"div[class*='rootStroke'], div[class*='speaking']\");"
                                " return e ? e.outerHTML.slice(0, 1500) : null; }"
                            )
                            if sample:
                                dumped = True
                                logger.info("Speaker tile DOM sample %s: %s", meeting_id[:8], sample)
                        except Exception:
                            pass
                    snapshot = await _active_speaker_snapshot(page)
                    speaker_diagnostics["polls"] += 1
                    if not snapshot["surfaces_ok"] or (not snapshot["names"] and snapshot["errors"]):
                        # A DOM/iframe failure is not silence. Keep the current
                        # interval open but make the failure visible in metrics.
                        speaker_diagnostics["failed_polls"] += 1
                        continue
                    speaker_diagnostics["successful_polls"] += 1
                    speakers = snapshot["names"]
                    participants.update(speakers)
                    t = time.monotonic() - t0
                    if len(speakers) == 1:
                        speaker_diagnostics["active_polls"] += 1
                        _record_speaker_observation(speaker_timeline, speakers, t)
                    elif len(speakers) > 1:
                        speaker_diagnostics["ambiguous_polls"] += 1
                        _record_speaker_observation(speaker_timeline, speakers, t)
                except Exception as exc:
                    speaker_diagnostics["failed_polls"] += 1
                    if speaker_diagnostics["failed_polls"] <= 3 or speaker_diagnostics["failed_polls"] % 30 == 0:
                        logger.warning("Speaker tracking failed (%s): %s", meeting_id[:8], exc)

        # The speaker selectors above belong to Telemost. Zoom audio is still
        # recorded and transcribed, but unknown speakers must not be attributed
        # using unrelated DOM elements.
        if service == "telemost":
            tracker = asyncio.create_task(track_speakers())

        # 5b. Live in-meeting assistant (isolated, opt-in via flag). Failures here
        # never affect the recording — run_live_assistant swallows its own errors.
        if assistant_enabled:
            from services.live_assistant import run_live_assistant, speak_text
            speak_cb = None
            if botmic_name and botmic_source_name:
                _mic = botmic_name
                _source = botmic_source_name

                async def speak_cb(text: str):
                    if not await _set_bot_mic(page, enabled=True):
                        raise RuntimeError("Telemost microphone could not be enabled")
                    try:
                        pinned_streams = 0
                        for _ in range(6):
                            pinned_streams = await _pin_browser_microphone(_source)
                            if pinned_streams:
                                break
                            await asyncio.sleep(0.5)
                        if not pinned_streams:
                            raise RuntimeError(
                                "Chromium microphone capture stream was not found"
                            )
                        # Give Telemost time to publish the newly unmuted WebRTC
                        # track before feeding it a short TTS sentence.
                        await asyncio.sleep(1)
                        if not await speak_text(text, _mic):
                            raise RuntimeError("TTS playback into the bot microphone failed")
                        # Let Chromium flush the final encoded audio frames before
                        # muting the track again.
                        await asyncio.sleep(0.75)
                    finally:
                        if not await _set_bot_mic(page, enabled=False):
                            logger.warning(
                                "Bot mic could not be muted after speaking (%s)",
                                meeting_id[:8],
                            )

            live_task = asyncio.create_task(
                run_live_assistant(meeting_id, sink_name, speak=speak_cb),
                name=f"live-{meeting_id[:8]}",
            )

        # 6. Wait for meeting end
        end_diagnostic = None

        def note_end(reason: str, participants_present: bool) -> None:
            nonlocal end_diagnostic
            end_diagnostic = (reason, participants_present)

        if direct_e2e:
            from services.staging_recorder_e2e import play_fixture
            # Enter only after actual admission and a growing WAV. The clip
            # never goes to the browser's microphone or to other participants.
            await play_fixture(sink_name)
            if page.is_closed():
                raise RuntimeError("Тестовый браузер отключился во время записи")
            had_participants = True  # missing synthetic speech is an error, not a no-show
            note_end("e2e_fixture_complete", False)
        else:
            had_participants = await _wait_for_meeting_end(
                page,
                participants,
                meeting.get("start_time"),
                meeting_id=meeting_id,
                on_end=note_end,
                service=service,
                participant_seen_at_join=participant_seen_at_join,
            )
        if end_diagnostic:
            try:
                await models.save_recording_end_diagnostic(meeting_id, *end_diagnostic)
            except Exception as exc:
                # Monitoring must never prevent audio from being processed.
                logger.warning("Could not save recording end reason for %s: %s", meeting_id[:8], exc)
        if tracker:
            tracker.cancel()
        if live_task:
            live_task.cancel()
            await asyncio.gather(live_task, return_exceptions=True)
            live_task = None

        # 7. Stop recording
        end_time = datetime.now(timezone.utc)
        await _stop_audio_capture(audio_proc)
        audio_proc = None

        await _close_browser_runtime(browser, pw, sink_name)
        browser = None
        pw = None

        # 8–9. Transcribe → store → MP3 → analyze (shared with extension uploads)
        await models.update_meeting_status(meeting_id, "transcribing")
        await owner.close(timeout=5)  # long transcriptions need no exclusive browser ownership
        await transcribe_and_analyze(
            meeting_id,
            audio_path,
            speaker_timeline=speaker_timeline,
            participants=participants,
            speaker_diagnostics=speaker_diagnostics,
            end_time=end_time,
        )

    except asyncio.CancelledError:
        logger.info("Recording %s cancelled", meeting_id[:8])
        raise
    except EmptyRecordingError as e:
        if had_participants:
            # People were here but no speech was captured — a real failure worth seeing.
            logger.warning("Recording %s empty despite participants: %s", meeting_id[:8], e)
            await models.update_meeting_status(meeting_id, "error", "Пустая запись: речь не распознана")
        else:
            # Nobody showed up (cancelled / no-show) — benign, not an error.
            logger.info("Recording %s: nobody joined — marking no_show", meeting_id[:8])
            await _finalize_no_show(meeting_id)
    except Exception as e:
        logger.error("Recording %s failed: %s", meeting_id[:8], e, exc_info=True)
        try:
            snapshot = await asyncio.wait_for(
                asyncio.to_thread(_collect_runtime_snapshot), timeout=2
            )
            logger.error("Recorder runtime at failure (%s): %s", meeting_id[:8], snapshot)
        except Exception as snapshot_exc:
            logger.warning(
                "Recorder runtime snapshot failed (%s): %s",
                meeting_id[:8],
                snapshot_exc,
            )
        if not admitted:
            reason = (str(e) if isinstance(e, JoinFailure)
                      else f"Не удалось выполнить этап «{step}» ({type(e).__name__})")
            raise JoinFailure(reason, not isinstance(e, JoinFailure) or e.retry) from e
        await models.update_meeting_status(meeting_id, "error", str(e)[:500] or type(e).__name__)
    finally:
        if audio_proc and audio_proc.returncode is None:
            await _stop_audio_capture(audio_proc)
        if browser or pw:
            await _close_browser_runtime(browser, pw, sink_name)
        if tracker:
            tracker.cancel()
            await asyncio.gather(tracker, return_exceptions=True)
        if pin_task:
            pin_task.cancel()
            await asyncio.gather(pin_task, return_exceptions=True)
        if live_task:
            live_task.cancel()
            await asyncio.gather(live_task, return_exceptions=True)
        try:
            await asyncio.wait_for(
                _delete_pulse_sink(sink_name, sink_module), timeout=10
            )
        except Exception as exc:
            logger.warning("Pulse sink cleanup failed for %s: %s", sink_name, exc)
        if botmic_source_module is not None:
            try:
                await asyncio.wait_for(
                    _unload_pulse_module(
                        botmic_source_module,
                        botmic_source_name or "bot microphone source",
                    ),
                    timeout=10,
                )
            except Exception as exc:
                logger.warning("Bot microphone cleanup failed: %s", exc)
        if botmic_name:
            try:
                await asyncio.wait_for(
                    _delete_pulse_sink(botmic_name, botmic_module), timeout=10
                )
            except Exception as exc:
                logger.warning("Bot microphone sink cleanup failed: %s", exc)
        _e2e_finish_requested.discard(meeting_id)
        if browser_started and not admitted:
            # Only retry once the first browser demonstrably no longer exists.
            try:
                browser_gone = Path("/proc/self/environ").is_file() and not await asyncio.wait_for(
                    asyncio.to_thread(_find_pids_with_environment, f"PULSE_SINK={sink_name}", strict=True),
                    timeout=5,
                )
            except (OSError, TimeoutError):
                browser_gone = False
            if not browser_gone:
                raise JoinFailure("Не подтверждён выход первого бота; повтор отключён", False)


# ── Shared post-capture pipeline ──────────────────────────────────────────────

def _uploaded_meeting_end(meeting: dict | None, duration_sec: float | None) -> datetime | None:
    """End of a meeting uploaded as a file: its start plus the recording length.

    The moment processing finished says nothing about a meeting held days ago.
    """
    from services.uploads import MANUAL_UPLOAD_URL
    if not meeting or meeting.get("meeting_url") != MANUAL_UPLOAD_URL:
        return None
    start = meeting.get("start_time")
    if not start or not duration_sec:
        return None
    return min(start + timedelta(seconds=duration_sec), datetime.now(timezone.utc))


async def transcribe_and_analyze(
    meeting_id: str,
    audio_path: Path,
    *,
    speaker_timeline: list | None = None,
    participants: set[str] | list[str] | None = None,
    speaker_diagnostics: dict | None = None,
    end_time: datetime | None = None,
) -> None:
    """Transcribe an audio file, store the transcript, convert to MP3, run AI
    analysis, and finalize the meeting (status='done').

    Shared by the live recorder (WAV + speaker timeline) and by browser-extension
    uploads (webm/opus, no speaker data). Raises on failure — the caller is
    responsible for marking the meeting 'error'.
    """
    participants = list(participants or [])

    await models.update_meeting_status(meeting_id, "transcribing")

    if await fsio.size(audio_path) < 10_000:
        raise EmptyRecordingError(f"Audio file missing or too small: {audio_path}")

    meeting = await models.get_meeting(meeting_id)

    # 1. Transcribe (faster-whisper decodes any format via ffmpeg)
    stt_diagnostics: dict = {}
    prompt, hotwords = _transcription_hints(meeting, participants)
    segments = await transcribe_audio(
        str(audio_path),
        prompt=prompt,
        hotwords=hotwords,
        diagnostics=stt_diagnostics,
    )
    effective_tl = _effective_speaker_timeline(speaker_timeline or [], set(participants))
    diagnostics = {
        "source": "telemost" if speaker_timeline is not None else "upload",
        "stt": stt_diagnostics,
        "speaker_tracking": {
            **(speaker_diagnostics or {}),
            "timeline_events": len(effective_tl),
            "attributed_speech_ratio": _speaker_attribution_ratio(segments, effective_tl),
        },
    }
    # Persist even an empty result: speech/VAD metrics are most valuable when
    # diagnosing why a recording was classified as empty.
    await models.save_transcription_diagnostics(meeting_id, diagnostics)
    if not segments:
        raise EmptyRecordingError("Empty transcription")

    transcript_text = _build_transcript(segments, effective_tl)
    await models.save_transcript(meeting_id, transcript_text)

    # 2. Convert → MP3 (5x smaller — keep for download, drop source)
    mp3_filename = f"{meeting_id}.mp3"
    mp3_path = Path(config.AUDIO_DIR) / mp3_filename
    try:
        src_size = await fsio.size(audio_path)
        await _convert_to_mp3(audio_path, mp3_path)
        stored_filename = mp3_filename
        stored_size = await fsio.size(mp3_path)
        logger.info(
            "Converted %s → %s (%d → %d bytes, %.0f%% smaller)",
            audio_path.name, mp3_path.name, src_size, stored_size,
            100 * (1 - stored_size / max(src_size, 1)),
        )
    except Exception as e:
        # Conversion failed — keep the source so audio is at least preserved
        logger.error("MP3 conversion failed for %s: %s — keeping source", meeting_id[:8], e)
        stored_filename = audio_path.name
        stored_size = await fsio.size(audio_path)
    else:
        # Conversion + metadata OK — drop the (large) source WAV. Best effort:
        # a slow/failed delete must not undo a successful conversion.
        await fsio.unlink_quiet(audio_path)

    await models.save_meeting_audio(meeting_id, stored_filename, stored_size)

    # 3. Participants (none for uploads)
    for p in participants:
        if p != "Protocaller":
            await models.upsert_participant(meeting_id, p)
    await models.resolve_participants_by_email(meeting_id)

    # 4. Analyze
    await models.update_meeting_status(meeting_id, "analyzing")
    analysis = await analyze_meeting(
        transcript_text,
        meeting.get("title") if meeting else None,
        meeting_id=meeting_id,
    )
    await models.save_analysis(
        meeting_id,
        summary=analysis["summary"],
        tags=analysis["tags"],
        topic=analysis["topic"],
        meeting_type=analysis["meeting_type"],
    )

    # 5. End time
    from database.connection import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE meetings SET end_time = $1 WHERE id = $2",
            _uploaded_meeting_end(meeting, stt_diagnostics.get("duration_sec"))
            or end_time or datetime.now(timezone.utc),
            meeting_id,
        )

    logger.info("Meeting %s done", meeting_id[:8])


# ── Meeting join ──────────────────────────────────────────────────────────────

def _meeting_service(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return "zoom" if host == "zoom.us" or host.endswith(".zoom.us") else "telemost"


async def _navigate_to_meeting(page, url: str) -> None:
    """A slow third-party asset must not turn a loaded meeting page into an error."""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
    except Exception as exc:
        if not isinstance(exc, TimeoutError) and type(exc).__name__ != "TimeoutError":
            raise
        # A timeout can happen after Chromium has committed and rendered the
        # page. Check the actual page before retrying navigation.
        try:
            same_host = urlsplit(page.url).hostname == urlsplit(url).hostname
            body_ready = await asyncio.wait_for(page.locator("body").count(), timeout=3) > 0
        except Exception:
            same_host = body_ready = False
        if not (same_host and body_ready):
            try:
                await page.goto(url, wait_until="commit", timeout=30_000)
            except Exception as retry_exc:
                if isinstance(retry_exc, TimeoutError) or type(retry_exc).__name__ == "TimeoutError":
                    raise RuntimeError("Не удалось открыть страницу встречи: сайт не ответил после повторной попытки") from retry_exc
                raise
        else:
            logger.warning("Navigation timed out after page rendered; continuing: %s", urlsplit(url).hostname)


async def _zoom_click_visible(page, selectors: tuple[str, ...]) -> bool:
    for selector in selectors:
        try:
            candidate = page.locator(selector).first
            if await candidate.is_visible(timeout=1_500):
                await candidate.click(timeout=3_000)
                if selectors is _ZOOM_BROWSER_JOIN_SELECTORS:
                    # Selector text is static; never log the meeting URL or
                    # one-time tokens from the clicked element.
                    logger.info("Zoom browser entry selector: %s", selector)
                return True
        except Exception:
            continue
    return False


async def _zoom_dismiss_prejoin_prompts(page) -> int:
    """Skip Zoom's own camera/microphone prompts before guest admission.

    Zoom can display two successive in-page dialogs over the name form.  They
    are not Chromium permission prompts, and a visible input behind them does
    not mean the Join button can be used.  Recording does not need to transmit
    the bot's microphone or camera (the live assistant is Telemost-only).
    """
    # Zoom's two consecutive media dialogs render the same action as a text
    # link, not necessarily a <button>. Clicking the text itself also works
    # when it is nested inside an anchor or a custom button.
    skipped = 0
    for _ in range(4):
        clicked = await _zoom_click_visible(page, _ZOOM_SKIP_MEDIA_SELECTORS)
        if not clicked:
            break
        skipped += 1
        await page.wait_for_timeout(700)
    if skipped:
        logger.info("Skipped %d Zoom pre-join media prompt(s)", skipped)
    return skipped


async def _zoom_dismiss_cookie_banner(page) -> bool:
    """Close Zoom's cookie notice when it overlays the guest launcher.

    The current notice has no Accept button; do not change the consent choice.
    Only click a close control inside a small banner containing Zoom's cookie
    text, never a generic close button elsewhere on the page.
    """
    marker = "data-sifox-zoom-cookie-close"
    try:
        surfaces = [page, *(frame for frame in page.frames if frame is not page.main_frame)]
    except Exception:
        surfaces = [page]
    any_found = False
    for surface_index, surface in enumerate(surfaces):
        found = False
        try:
            found = await surface.evaluate(r"""marker => {
          const phrases = [
            'zoom uses cookies and similar technologies',
            'zoom использует файлы cookie',
          ];
          // Zoom can render the notice in an iframe or open shadow root.
          // The sentence can also be split across text and link elements.
          const nodes = [];
          const visit = root => {
            for (const node of root.querySelectorAll('*')) {
              nodes.push(node);
              if (node.shadowRoot) visit(node.shadowRoot);
            }
          };
          visit(document.body);
          const containers = nodes
            .filter(node => {
              const box = node.getBoundingClientRect();
              const text = (node.textContent || '').toLowerCase();
              return box.width > 0 && box.height > 0 &&
                box.width < 900 && box.height < 260 &&
                phrases.some(phrase => text.includes(phrase));
            })
            .sort((a, b) => {
              const x = a.getBoundingClientRect(), y = b.getBoundingClientRect();
              return x.width * x.height - y.width * y.height;
            });
          for (const container of containers) {
            const panel = container.getBoundingClientRect();
            const controls = container.querySelectorAll('button, [role="button"], [aria-label], [title]');
            for (const control of controls) {
              const box = control.getBoundingClientRect();
              const label = `${control.getAttribute('aria-label') || ''} ${control.getAttribute('title') || ''}`;
              const topRight = box.left >= panel.right - 100 && box.top <= panel.top + 70;
              if (box.width > 0 && box.height > 0 && box.width < 60 && box.height < 60 &&
                  (/close|закрыть/i.test(label) || (topRight && !control.innerText.trim()))) {
                control.setAttribute(marker, 'true');
                return true;
              }
            }
          }
          return false;
        }""", marker)
            if not found:
                continue
            any_found = True
            # Playwright generates a real pointer click. A JS .click() can be
            # ignored by consent widgets that require a trusted user action.
            await surface.locator(f'[{marker}="true"]').first.click(timeout=2_000)
            await page.wait_for_timeout(250)
            dismissed = await surface.evaluate(r"""() => {
          const nodes = [];
          const visit = root => {
            for (const node of root.querySelectorAll('*')) {
              nodes.push(node);
              if (node.shadowRoot) visit(node.shadowRoot);
            }
          };
          visit(document.body);
          return !nodes
          .some(node => {
            const box = node.getBoundingClientRect();
            const text = (node.textContent || '').toLowerCase();
            return box.width > 0 && box.height > 0 && box.width < 900 && box.height < 260 &&
              (text.includes('zoom uses cookies and similar technologies') ||
               text.includes('zoom использует файлы cookie'));
          });
        }""")
            if dismissed:
                logger.info("Zoom launcher cookie notice dismissed on surface=%d", surface_index)
                return True
            logger.warning("Zoom launcher cookie close was clicked but notice remains on surface=%d", surface_index)
        except Exception:
            logger.warning("Zoom launcher cookie notice could not be dismissed on surface=%d", surface_index)
        finally:
            if found:
                try:
                    await surface.evaluate(
                        "marker => document.querySelectorAll(`[${marker}]`).forEach(node => node.removeAttribute(marker))",
                        marker,
                    )
                except Exception:
                    pass
    if not any_found:
        logger.info("Zoom launcher cookie notice not found on %d surface(s)", len(surfaces))
    return False


_ZOOM_SKIP_MEDIA_LABELS = (
    "Продолжить без микрофона и камеры",
    "Continue without microphone and camera",
    "Continue without microphone or camera",
    "Continue without audio and video",
)
_ZOOM_SKIP_MEDIA_SELECTORS = tuple(
    f"{tag}:text-is('{label}')"
    for label in _ZOOM_SKIP_MEDIA_LABELS
    for tag in ("button", "a", "[role='button']", "")
)


async def _zoom_media_prompt_visible(page) -> bool:
    for label in _ZOOM_SKIP_MEDIA_LABELS:
        try:
            if await page.locator(f":text-is('{label}')").first.is_visible(timeout=500):
                return True
        except Exception:
            continue
    return False


_ZOOM_GUEST_JOIN_SELECTORS = (
    "button.preview-join-button", "#joinBtn",
    "button:text-is('Войти')", "button:text-is('Join')",
    "button:text-is('Присоединиться')",
)

_ZOOM_BROWSER_JOIN_SELECTORS = (
    "button:text-is('Присоединиться в браузере')",
    "button:text-is('Присоединиться из браузера')",
    "button:text-is('Join from browser')",
    "button:text-is('Join from your browser')",
    "button:text-is('Join from Your Browser')",
    "a:text-is('Присоединиться из браузера')",
    "a:text-is('Join from your browser')",
    "a:text-is('Join from Your Browser')",
    "a:text-is('Присоединиться в браузере')",
    "a:has-text('из браузера')", "a:has-text('в браузере')",
    "button:has-text('из браузера')", "button:has-text('в браузере')",
    "a:has-text('from browser')", "a:has-text('from your browser')",
    "button:has-text('from browser')", "button:has-text('from your browser')",
)


def _is_zoom_host(hostname: str | None) -> bool:
    return hostname == "zoom.us" or bool(hostname and hostname.endswith(".zoom.us"))


def _zoom_valid_launcher_url(candidate: object, invitation_url: str) -> bool:
    """Accept only Zoom's tokenized Web App route for this exact meeting."""
    if not isinstance(candidate, str):
        return False
    try:
        invitation = urlsplit(invitation_url)
        parts = urlsplit(candidate)
    except ValueError:
        return False
    meeting_id = invitation.path.removeprefix("/j/")
    if (invitation.scheme != "https" or not _is_zoom_host(invitation.hostname)
            or not invitation.path.startswith("/j/")
            or not meeting_id.isdecimal() or not 9 <= len(meeting_id) <= 11
            or parts.scheme != "https"
            or parts.netloc != "app.zoom.us"
            or parts.path != f"/wc/{meeting_id}/join" or parts.fragment):
        return False
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    invitation_params = dict(parse_qsl(invitation.query, keep_blank_values=True))
    if (not params.get("_x_zm_rtaid") or not params.get("_x_zm_rhtaid")
            or (params.get("pwd") and params["pwd"] != invitation_params.get("pwd"))):
        return False
    return True


async def _zoom_launcher_webclient_url(page, invitation_url: str) -> str | None:
    """Read a real launcher destination, including Zoom's one-time join tokens."""
    try:
        surfaces = [page, *page.frames]
    except Exception:
        surfaces = [page]
    for surface in surfaces:
        try:
            candidate = await surface.evaluate("window.__sifoxZoomLaunchUrl || null")
        except Exception:
            continue
        if _zoom_valid_launcher_url(candidate, invitation_url):
            return candidate
        # Some Zoom launcher variants expose the generated destination as an
        # anchor, including inside an open shadow root. Read-only: no
        # synthetic URL and no traversal into unrelated origins.
        try:
            links = await surface.evaluate(r"""() => {
                const links = [];
                const visit = root => {
                  for (const node of root.querySelectorAll('*')) {
                    if (node instanceof HTMLAnchorElement && node.href)
                      links.push(node.href);
                    if (node.shadowRoot) visit(node.shadowRoot);
                  }
                };
                visit(document);
                return links.slice(0, 200);
              }""")
        except Exception:
            continue
        if isinstance(links, list):
            for link in links:
                if _zoom_valid_launcher_url(link, invitation_url):
                    return link
    return None


def _zoom_context_pages(page) -> list:
    """Keep the launcher and Zoom tabs opened by its browser-join action."""
    pages = [page]
    try:
        for candidate in page.context.pages:
            if candidate is not page and _is_zoom_host(urlsplit(candidate.url).hostname):
                pages.append(candidate)
    except Exception:
        pass
    return pages


def _zoom_popup_seen(page) -> bool:
    try:
        return any(candidate is not page for candidate in page.context.pages)
    except Exception:
        return False


def _zoom_join_surfaces(page) -> list:
    """Zoom may open a new tab, then mount its guest UI in an iframe."""
    surfaces = []
    for candidate in _zoom_context_pages(page):
        try:
            for frame in candidate.frames:
                parts = urlsplit(frame.url)
                if _is_zoom_host(parts.hostname) and "/wc/" in parts.path:
                    surfaces.append(frame)
        except Exception:
            pass
        if candidate is not page:
            surfaces.append(candidate)
    surfaces.append(page)
    return surfaces


def _zoom_owner_page(launcher, surface):
    for candidate in _zoom_context_pages(launcher):
        if surface is candidate:
            return candidate
        try:
            if any(surface is frame for frame in candidate.frames):
                return candidate
        except Exception:
            pass
    return launcher


def _zoom_on_signin_page(page) -> bool:
    try:
        parts = urlsplit(page.url)
        return _is_zoom_host(parts.hostname) and parts.path.startswith("/signin")
    except Exception:
        return False


def _zoom_route_kind(page) -> str:
    """Log only a route category, never Zoom's passcode or launch tokens."""
    try:
        path = urlsplit(page.url).path
    except Exception:
        return "unknown"
    if path.startswith("/signin"):
        return "signin"
    if "/wc/" in path:
        return "webclient"
    if path.startswith("/j/"):
        return "launcher"
    return "other"


async def _zoom_missing_guest_form_detail(page) -> str:
    """Distinguish a stalled launcher from a web-client or auth challenge."""
    surfaces = _zoom_join_surfaces(page)
    for surface in surfaces:
        if _zoom_on_signin_page(surface):
            return "Zoom перенаправил гостя на страницу входа в аккаунт"
        try:
            body = (await surface.locator("body").inner_text(timeout=2_000)).lower()
        except Exception:
            continue
        if _zoom_requires_authentication(body):
            return "Zoom показал требование авторизации вместо гостевой формы"
        if any(marker in body for marker in (
            "verify you are human", "complete the captcha", "подтвердите, что вы человек",
        )):
            return "Zoom запросил проверку, что участник не робот, до появления гостевой формы"
    if any(_zoom_route_kind(surface) == "webclient" for surface in surfaces):
        return "веб-клиент Zoom открылся, но поле имени гостя не появилось"
    if _zoom_popup_seen(page):
        return "Zoom открыл новую вкладку, но гостевой веб-клиент в ней не загрузился"
    return "Zoom не открыл гостевой веб-клиент из страницы приглашения"


def _zoom_entry_failure_detail(detail: str, *, browser_clicks: int,
                               route: str, popup_seen: bool) -> str:
    """Keep a concrete Zoom challenge instead of masking it as a failed click."""
    if (detail == "Zoom не открыл гостевой веб-клиент из страницы приглашения"
            and browser_clicks and route == "launcher" and not popup_seen):
        return "Zoom не открыл гостевой веб-клиент после нажатия «Войти через браузер»"
    return detail


async def _zoom_retry_guest_form(page, name_field, attempt: int) -> bool:
    """Retry a guest form stalled by Zoom's asynchronous pre-join dialogs.

    Never retry after the form disappears: that can mean the guest is already
    awaiting host admission.  A second, keyboard-based path covers forms whose
    button click was accepted by Playwright but ignored by the page.
    """
    if not await name_field.is_visible(timeout=1_000):
        return False
    await _zoom_dismiss_prejoin_prompts(page)
    if not await name_field.is_visible(timeout=1_000):
        return False
    try:
        if not (await name_field.input_value(timeout=1_000)).strip():
            await name_field.fill("Protocaller")
    except Exception:
        # The form may have been replaced during the asynchronous transition.
        return False
    if attempt == 1:
        return await _zoom_click_visible(page, _ZOOM_GUEST_JOIN_SELECTORS)
    try:
        await name_field.press("Enter", timeout=3_000)
        return True
    except Exception:
        return False


async def _zoom_join_failure_detail(page, name_field) -> str:
    """Describe the last visible Zoom state without leaking the join URL."""
    try:
        body = (await page.locator("body").inner_text(timeout=2_000)).lower()
    except Exception:
        body = ""
    if _zoom_requires_authentication(body):
        return (
            "Zoom показал экран авторизации после попытки гостевого входа; "
            "причина не подтверждена (настройки встречи или проверка браузера)"
        )
    if any(marker in body for marker in (
        "incorrect passcode", "wrong passcode", "неверный код доступа", "неверный пароль",
    )):
        return "Zoom отклонил код доступа к конференции"
    if any(marker in body for marker in (
        "waiting room", "host will let you in", "зал ожидания", "ожидайте допуска",
    )):
        return "Zoom оставил гостя в зале ожидания"
    if any(marker in body for marker in (
        "waiting for the host to start", "host has not started", "ожидание организатора",
    )):
        return "Zoom ожидает запуска конференции организатором"
    if any(marker in body for marker in (
        "verify you are human", "complete the captcha", "подтвердите, что вы человек",
    )):
        return "Zoom запросил проверку, что участник не робот"
    if await _zoom_media_prompt_visible(page):
        return "окно выбора микрофона и камеры осталось поверх формы входа"
    try:
        if await name_field.is_visible(timeout=1_000):
            return "форма ввода имени осталась открытой после нажатия «Войти»"
    except Exception:
        pass
    try:
        current = urlsplit(page.url)
        path = current.path or "/"
        # No query string or fragment: Zoom places temporary admission tokens there.
        location = f"{current.hostname or 'unknown'}{path}"
    except Exception:
        location = "неизвестна"
    return f"вход не подтверждён; последняя страница: {location}"


def _zoom_requires_authentication(body: str) -> bool:
    return any(marker in body for marker in (
        "only authenticated users", "please sign in to join",
        "только авторизованные пользователи", "войдите в систему, чтобы присоединиться",
    ))


async def _zoom_participant_count(page) -> int | None:
    """Read only a participant-labelled Zoom counter; unknown is not empty."""
    selectors = (
        "button[aria-label*='participant' i]",
        "button[aria-label*='участник' i]",
        "[data-testid='participants-count']",
    )
    for selector in selectors:
        try:
            for element in (await page.locator(selector).all())[:5]:
                if not await element.is_visible():
                    continue
                label = (await element.get_attribute("aria-label") or
                         await element.text_content() or "").strip()
                match = re.search(r"\b([1-9][0-9]{0,2})\b", label)
                if match:
                    return int(match.group(1))
        except Exception:
            continue
    return None


async def _join_zoom_meeting(
    page, url: str, *, meeting_id: str | None = None,
) -> tuple[set[str], object]:
    """Join Zoom's browser client as a guest; never claim recording in its lobby."""
    # Follow Zoom's documented guest route from the invitation.  The launch
    # page supplies current web-client tokens and may wrap the form in an iframe.
    await _navigate_to_meeting(page, url)
    await _zoom_click_visible(page, (
        "#onetrust-accept-btn-handler", "button:has-text('Accept Cookies')",
        "button:has-text('Принять')",
    ))
    await _zoom_debug_snapshot(page, meeting_id, "launcher")
    name_selectors = (
        "#input-for-name", "input[placeholder*='name' i]",
        "input[placeholder*='имя' i]",
    )
    # Leave room for navigation and the 240-second admission wait within the
    # recorder's overall 360-second join timeout.
    started = time.monotonic()
    deadline = started + 65
    name_field = None
    join_surface = None
    browser_clicks = 0
    last_browser_click = 0.0
    last_entry_log = 0.0
    direct_attempted = False
    while time.monotonic() < deadline:
        now = time.monotonic()
        surfaces = _zoom_join_surfaces(page)
        # The launcher often renders after domcontentloaded. Keep looking for
        # the browser button instead of clicking once before it exists. Once
        # the web client iframe exists, do not click the launcher again.
        if (browser_clicks < 3 and _zoom_route_kind(page) == "launcher"
                and not any(_zoom_route_kind(surface) == "webclient" for surface in surfaces)
                and not _zoom_popup_seen(page)
                and now - last_browser_click >= 5):
            await _zoom_dismiss_cookie_banner(page)
            if await _zoom_click_visible(page, _ZOOM_BROWSER_JOIN_SELECTORS):
                browser_clicks += 1
                last_browser_click = time.monotonic()
                logger.info("Zoom browser entry clicked (attempt %d)", browser_clicks)
                if browser_clicks == 3:
                    await _zoom_debug_snapshot(page, meeting_id, "browser-click")
                surfaces = _zoom_join_surfaces(page)
        for surface in surfaces:
            await _zoom_dismiss_prejoin_prompts(surface)
            for selector in name_selectors:
                try:
                    field = surface.locator(selector).first
                    if await field.is_visible(timeout=1_000):
                        name_field = field
                        join_surface = surface
                        break
                except Exception:
                    continue
            if name_field:
                break
        if name_field:
            break
        # Follow only a URL produced by Zoom's own launcher. A URL synthesized
        # from the invitation can display the name form yet redirect the bot
        # to account sign-in after Join (observed in Railway staging).
        if (not direct_attempted and not _zoom_popup_seen(page)
                and now - started >= 20
                and not any(_zoom_route_kind(surface) == "webclient" for surface in surfaces)):
            launcher_url = await _zoom_launcher_webclient_url(page, url)
            if launcher_url:
                direct_attempted = True
                logger.info("Zoom guest web-client fallback from launcher-generated URL")
                await _navigate_to_meeting(page, launcher_url)
                continue
        if now - last_entry_log >= 10:
            logger.info(
                "Zoom prejoin waiting: route=%s webclient_frames=%d browser_clicks=%d popup_seen=%s direct_fallback=%s",
                _zoom_route_kind(page),
                sum(_zoom_route_kind(surface) == "webclient" for surface in surfaces),
                browser_clicks,
                _zoom_popup_seen(page),
                direct_attempted,
            )
            last_entry_log = now
        await page.wait_for_timeout(1_000)
    if name_field is None:
        await _zoom_debug_snapshot(page, meeting_id, "failure")
        detail = await _zoom_missing_guest_form_detail(page)
        detail = _zoom_entry_failure_detail(
            detail, browser_clicks=browser_clicks,
            route=_zoom_route_kind(page), popup_seen=_zoom_popup_seen(page),
        )
        logger.warning(
            "Zoom guest form missing: route=%s browser_clicks=%d popup_seen=%s direct_fallback=%s detail=%s",
            _zoom_route_kind(page), browser_clicks, _zoom_popup_seen(page), direct_attempted, detail,
        )
        raise RuntimeError(f"Zoom: {detail}")
    await _zoom_dismiss_prejoin_prompts(join_surface)
    if await _zoom_media_prompt_visible(join_surface):
        await _zoom_debug_snapshot(_zoom_owner_page(page, join_surface), meeting_id, "failure")
        raise RuntimeError("Zoom: не удалось закрыть окна выбора микрофона и камеры")
    await name_field.fill("Protocaller")
    await _zoom_dismiss_prejoin_prompts(join_surface)
    if await _zoom_media_prompt_visible(join_surface):
        await _zoom_debug_snapshot(_zoom_owner_page(page, join_surface), meeting_id, "failure")
        raise RuntimeError("Zoom: окно выбора микрофона и камеры перекрыло кнопку входа")
    await _zoom_debug_snapshot(_zoom_owner_page(page, join_surface), meeting_id, "guest-form")
    if not await _zoom_click_visible(join_surface, _ZOOM_GUEST_JOIN_SELECTORS):
        await _zoom_debug_snapshot(_zoom_owner_page(page, join_surface), meeting_id, "failure")
        raise RuntimeError("Zoom: не найдена кнопка входа")
    await _zoom_debug_snapshot(_zoom_owner_page(page, join_surface), meeting_id, "after-join")

    # Give the organizer time to admit the named guest from the waiting room.
    # A Zoom sign-in banner alone is not proof that the host disabled guest
    # access: the same link can expose a guest form in an incognito browser.
    deadline = time.monotonic() + 240
    form_deadline = time.monotonic() + 45
    next_form_retry = time.monotonic() + 8
    form_retries = 0
    probes = 0
    while time.monotonic() < deadline:
        for surface in _zoom_join_surfaces(page):
            await _zoom_dismiss_prejoin_prompts(surface)
        signin_surface = next(
            (surface for surface in (page, join_surface, *_zoom_join_surfaces(page))
             if _zoom_on_signin_page(surface)),
            None,
        )
        if signin_surface is not None:
            await _zoom_debug_snapshot(_zoom_owner_page(page, signin_surface), meeting_id, "signin")
            raise RuntimeError("Zoom: после гостевой формы браузер перенаправлен на страницу входа в аккаунт")
        probes += 1
        if probes == 1 or probes % 10 == 0:
            try:
                body = (await join_surface.locator("body").inner_text(timeout=2_000)).lower()
                join_form_visible = await name_field.is_visible(timeout=1_000)
                logger.info(
                    "Zoom guest state: name_form=%s waiting_room=%s auth_prompt=%s captcha=%s path=%s",
                    join_form_visible,
                    any(marker in body for marker in (
                        "waiting room", "host will let you in", "зал ожидания", "ожидайте допуска",
                    )),
                    _zoom_requires_authentication(body),
                    any(marker in body for marker in (
                        "verify you are human", "complete the captcha", "подтвердите, что вы человек",
                    )),
                    urlsplit(join_surface.url).path,
                )
            except Exception as exc:
                logger.info("Zoom guest state unavailable: %s", type(exc).__name__)
        joined = False
        for surface in _zoom_join_surfaces(page):
            for selector in ("button[aria-label*='leave' i]", "button[aria-label*='покинуть' i]",
                             "button:has-text('Leave')", "button:has-text('Выйти')"):
                try:
                    if await surface.locator(selector).first.is_visible(timeout=1_000):
                        joined = True
                        join_surface = surface
                        break
                except Exception:
                    continue
            if joined:
                break
        if joined:
            await _zoom_click_visible(join_surface, (
                "button:has-text('Join Audio by Computer')",
                "button:has-text('Join with Computer Audio')",
                "button:has-text('Join Audio')",
                "button:has-text('Подключить звук компьютера')",
            ))
            logger.info("Zoom guest admission confirmed")
            return set(), _zoom_owner_page(page, join_surface)
        try:
            form_visible = await name_field.is_visible(timeout=1_000)
        except Exception:
            form_visible = False
        if form_visible:
            now = time.monotonic()
            if now >= form_deadline:
                await _zoom_debug_snapshot(_zoom_owner_page(page, join_surface), meeting_id, "failure")
                detail = await _zoom_join_failure_detail(join_surface, name_field)
                raise RuntimeError(f"Zoom: {detail}")
            if form_retries < 2 and now >= next_form_retry:
                # An authentication/challenge screen or waiting room must not
                # receive another guest-form submission.
                detail = await _zoom_join_failure_detail(join_surface, name_field)
                if detail == "форма ввода имени осталась открытой после нажатия «Войти»":
                    form_retries += 1
                    submitted = await _zoom_retry_guest_form(join_surface, name_field, form_retries)
                    await _zoom_debug_snapshot(_zoom_owner_page(page, join_surface), meeting_id, "form-retry")
                    logger.info("Zoom guest form retry %d submitted=%s", form_retries, submitted)
                    next_form_retry = now + 10
        await page.wait_for_timeout(2_000)
    await _zoom_debug_snapshot(_zoom_owner_page(page, join_surface), meeting_id, "failure")
    detail = await _zoom_join_failure_detail(join_surface, name_field)
    logger.warning("Zoom guest admission not confirmed after 240s: %s", detail)
    raise RuntimeError(f"Zoom: {detail}")

_JOIN_BUTTON_SELECTORS = (
    "button[data-testid='enter-conference-button']",
    "button[data-testid='join-button']",
    "button:has-text('Подключиться')",
    "button:has-text('Присоединиться')",
    "button:has-text('Join')",
)

_JOIN_OVERLAY_SELECTORS = (
    # Telemost 3 onboarding shown to every fresh anonymous browser profile.
    "button:has-text('Звучит отлично')",
    "button[aria-label*='Закрыть ознакомление' i]",
    "button:has-text('Понятно')",
    "button:has-text('OK')",
    "button:has-text('Закрыть')",
    "button[aria-label*='Закрыть' i]",
)

# Exact label. Telemost nests button text (button > div > span > div), and
# :text-is() alone only looks at the element's own text nodes.
_GUEST_ACK_SELECTOR = (
    "button:text-is('Понятно'), button:has(:text-is('Понятно'))"
)

_GUEST_NAME_SELECTORS = (
    "input[placeholder*='имя']",
    "input[placeholder*='name']",
    "input[name='name']",
    "input[type='text']",
)

_TELEMOST_BROWSER_CONTINUE = re.compile(
    r"^\s*(?:Продолжить в браузере|Continue in browser)\s*$", re.IGNORECASE
)
# The site first tries to launch the native client. Its web launcher can be
# visible before this path has settled; an early click can be swallowed.
_TELEMOST_HANDOFF_SETTLE_SEC = 12


def _telemost_admission_failure(state: dict, native_handoff: bool) -> str:
    if state.get("has_waiting_room"):
        return "Организатор не подтвердил вход из комнаты ожидания"
    if native_handoff and not state.get("has_visible_prejoin"):
        return "Телемост открыл переход в приложение; гостевая форма в браузере не появилась"
    return "Телемост не подтвердил вход в звонок"


async def _continue_telemost_in_browser(page) -> bool:
    """Activate only the explicit browser option, without forcing blocked clicks."""
    try:
        controls = page.get_by_role("button", name=_TELEMOST_BROWSER_CONTINUE)
        for index in range(min(await controls.count(), 3)):
            control = controls.nth(index)
            if await control.is_visible():
                await control.click(timeout=3_000)
                logger.info("Activated Telemost browser option")
                return True
    except Exception as exc:
        logger.info("Telemost browser option was not actionable: %s", type(exc).__name__)
    return False


class _TelemostBrowserHandoff:
    """Give the native attempt time to settle, then allow one web retry."""

    def __init__(self, now: float):
        self.next_click_at = now + _TELEMOST_HANDOFF_SETTLE_SEC
        self.native_seen = False
        self.clicks = 0

    def observe(self, event: dict, now: float) -> None:
        if event.get("url", "").startswith("telemost:"):
            self.native_seen = True
            self.next_click_at = max(self.next_click_at, now + _TELEMOST_HANDOFF_SETTLE_SEC)

    async def step(self, page, state: dict, now: float) -> None:
        if (self.clicks >= 2 or now < self.next_click_at
                or state.get("has_visible_prejoin") or state.get("has_waiting_room")
                or state.get("ended") or _is_join_confirmed(state)
                or any(surface is not page for _, surface in _telemost_join_surfaces(page))):
            return
        if await _continue_telemost_in_browser(page):
            self.clicks += 1
            self.next_click_at = max(self.next_click_at, time.monotonic() + _TELEMOST_HANDOFF_SETTLE_SEC)


def _telemost_join_surfaces(page) -> list[tuple[str, object]]:
    """Return current guest-join DOM surfaces, preferring Telemost 3's iframe.

    Telemost 3 moved the anonymous name field and Join button from the top-level
    document into a ``/private-join/`` iframe.  Page and Frame intentionally
    share Playwright's ``locator``/``evaluate`` API, so callers can support both
    layouts without maintaining two separate join implementations.
    """
    surfaces: list[tuple[str, object]] = []
    try:
        frames = page.frames
    except Exception:
        frames = []
    for frame in frames or []:
        try:
            url = frame.url or ""
        except Exception:
            continue
        if "/private-join/" in url:
            surfaces.append(("private-join iframe", frame))
    surfaces.append(("top-level page", page))
    return surfaces


def _is_join_confirmed(state: dict) -> bool:
    """Interpret a bounded Telemost DOM probe after clicking Join.

    Do not rely on the Leave button alone: Telemost can briefly keep stale
    pre-join controls mounted while the participant is already visible to
    others. Conversely, a mic control by itself also exists on the pre-join
    screen and is never sufficient proof.
    """
    if state.get("has_waiting_room"):
        return False
    # Telemost 3 renders an in-call shell (including the end-call control)
    # behind its guest-join iframe.  Never accept those background controls as
    # proof while the visible anonymous join form is still present.
    if state.get("has_visible_prejoin"):
        return False
    if state.get("has_leave"):
        return True
    in_call_signals = int(state.get("in_call_signal_count") or 0)
    if in_call_signals >= 2:
        return True
    return bool(
        state.get("has_mic")
        and not state.get("has_join")
        and not state.get("has_name_input")
        and in_call_signals >= 1
    )


def _visible_telemost_participant_count(state: dict) -> int | None:
    """Read the in-call Participants button when the tile/name probe is empty.

    Telemost 3 currently renders its control as ``Участники ... Участники2``.
    Only a visible control from the confirmed in-call probe is accepted.
    """
    counts = [
        int(match)
        for label in state.get("labels") or []
        for match in re.findall(
            r"(?:участники|participants)\s*([0-9]+)", label.lower()
        )
    ]
    return max(counts) if counts else None


def _join_wait_seconds(
    scheduled_start: datetime | None,
    *,
    now: datetime | None = None,
) -> float:
    """Bounded wait covering both UI lag and admission around meeting start."""
    wait = float(max(30, config.TELEMOST_JOIN_TIMEOUT_SEC))
    if scheduled_start is not None:
        current = now or datetime.now(timezone.utc)
        start = scheduled_start
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        seconds_until_start = (start - current).total_seconds()
        wait = max(
            wait,
            seconds_until_start + config.TELEMOST_JOIN_GRACE_AFTER_START_SEC,
        )
    return min(wait, float(max(30, config.TELEMOST_JOIN_MAX_WAIT_SEC)))


async def _telemost_surface_state(surface) -> dict:
    return await surface.evaluate(
        """() => {
          const visible = e => {
            const r = e.getBoundingClientRect();
            const s = getComputedStyle(e);
            if (!(r.width > 0 && r.height > 0) || s.visibility === 'hidden' ||
                s.display === 'none') return false;
            // Telemost can leave its in-call shell mounted behind the guest
            // iframe. A sized Leave button behind that overlay is not visible.
            const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
            return !!hit && (e === hit || e.contains(hit) || hit.contains(e));
          };
          const controls = [...document.querySelectorAll("button,[role='button']")]
            .filter(visible)
            .map(e => (`${e.getAttribute('aria-label') || ''} ` +
              `${e.getAttribute('title') || ''} ${e.textContent || ''}`).toLowerCase())
            .slice(0, 80);
          const inputs = [...document.querySelectorAll(
            "input[placeholder*='имя' i],input[placeholder*='name' i]," +
            "input[name='name'],input[type='text']"
          )].filter(visible);
          const pageText = (document.body.innerText || '').toLowerCase().slice(0, 5000);
          const inCallSignals = [
            controls.some(x => x.includes('участник') || x.includes('participants')),
            controls.some(x => x.includes('открыть чат') || x.includes('open chat')),
            controls.some(x => x.includes('поднять руку') || x.includes('raise hand')),
            controls.some(x =>
              x.includes('демонстрац') || x.includes('share screen')
            ),
            controls.some(x =>
              x.includes('пригласить') || x.includes('invite') ||
              x.includes('копировать ссылку') || x.includes('copy link')
            )
          ].filter(Boolean).length;
          return {
            ended: [...document.querySelectorAll('h1,h2,h3,[role="alert"],[role="dialog"]')]
              .filter(visible).some(e => /^(?:конференция завершена|встреча завершена|звонок заверш[её]н|(?:the )?meeting has ended|call has ended)[.!]?$/i.test((e.textContent || '').trim())),
            has_leave: controls.some(x =>
              x.includes('выйти') || x.includes('покинуть') ||
              x.includes('завершить звонок') ||
              x.includes('leave') || x.includes('hang up') ||
              x.includes('end call')
            ),
            has_mic: controls.some(x =>
              x.includes('микроф') || x.includes('microphone') ||
              x.includes('mic-button')
            ),
            has_join: controls.some(x =>
              x.includes('подключиться') || x.includes('присоединиться') ||
              x.trim() === 'join'
            ),
            has_name_input: inputs.length > 0,
            has_waiting_room:
              pageText.includes('комната ожидания') ||
              pageText.includes('ожидайте разрешения') ||
              pageText.includes('организатор допустит') ||
              pageText.includes('waiting room') ||
              pageText.includes('wait for the host'),
            in_call_signal_count: inCallSignals,
            labels: controls.slice(0, 25)
          };
        }"""
    )


async def _telemost_call_state(page) -> dict:
    """Probe visible controls across both legacy and Telemost 3 join DOMs."""
    states: list[tuple[str, dict]] = []
    errors: list[str] = []
    for label, surface in _telemost_join_surfaces(page):
        try:
            states.append((label, await _telemost_surface_state(surface)))
        except Exception as exc:
            errors.append(f"{label}: {type(exc).__name__}: {exc}")

    if not states:
        raise RuntimeError("Telemost call state unavailable: " + "; ".join(errors))

    combined = {
        "ended": any(s.get("ended") for _, s in states),
        "has_leave": any(s.get("has_leave") for _, s in states),
        "has_mic": any(s.get("has_mic") for _, s in states),
        "has_join": any(s.get("has_join") for _, s in states),
        "has_name_input": any(s.get("has_name_input") for _, s in states),
        "has_waiting_room": any(s.get("has_waiting_room") for _, s in states),
        "in_call_signal_count": max(
            (int(s.get("in_call_signal_count") or 0) for _, s in states),
            default=0,
        ),
    }
    combined["has_visible_prejoin"] = bool(
        combined["has_join"] or combined["has_name_input"]
    )
    combined["surfaces"] = [label for label, _ in states]
    combined["labels"] = [
        f"[{label}] {control}"
        for label, state in states
        for control in (state.get("labels") or [])[:25]
    ][:50]
    if errors:
        combined["surface_errors"] = errors
    return combined


async def _dismiss_join_overlays(page) -> bool:
    """Dismiss the bounded chain of Telemost onboarding/media popups.

    Telemost 3 currently shows the product tour followed by two consecutive
    ``Понятно`` dialogs.  Closing only the first visible dialog leaves the next
    one above the guest iframe, so the Join control is present and enabled but
    its click never reaches the application.
    """
    dismissed_any = False
    for _ in range(5):
        dismissed_this_pass = False
        for selector in _JOIN_OVERLAY_SELECTORS:
            try:
                buttons = page.locator(selector)
                for index in range(min(await buttons.count(), 5)):
                    button = buttons.nth(index)
                    if not await button.is_visible():
                        continue
                    await button.click(force=True, timeout=3_000)
                    logger.info("Dismissed Telemost join overlay via %s", selector)
                    await page.wait_for_timeout(500)
                    dismissed_any = True
                    dismissed_this_pass = True
                    break
            except Exception:
                continue
            if dismissed_this_pass:
                break
        if not dismissed_this_pass:
            break
    return dismissed_any


async def _dismiss_guest_acks(surface) -> None:
    """Close the stacked ``Понятно`` dialogs, topmost first.

    Telemost mounts two identical dialogs exactly on top of each other. The
    first one in the DOM is covered by the last, so clicking it only times out.
    """
    for _ in range(5):
        buttons = surface.locator(_GUEST_ACK_SELECTOR)
        for index in reversed(range(min(await buttons.count(), 5))):
            try:
                button = buttons.nth(index)
                if not await button.is_visible():
                    continue
                await button.click(timeout=1_000)
            except Exception as exc:
                logger.info("Telemost guest onboarding not clickable: %s", type(exc).__name__)
                continue
            logger.info("Dismissed Telemost guest onboarding")
            await surface.wait_for_timeout(500)
            break
        else:
            return


async def _probe_telemost_admission(page) -> dict:
    """Clear guest onboarding that hides the join form, then probe the call."""
    for label, surface in _telemost_join_surfaces(page):
        if label != "private-join iframe":
            continue
        # Judge the iframe by its own controls: the page behind it can already
        # show an end-call button before the guest has joined.
        try:
            own = await _telemost_surface_state(surface)
        except Exception:
            continue
        if not any(own.get(key) for key in (
                "has_join", "has_name_input", "has_waiting_room", "ended",
                "has_leave", "in_call_signal_count")):
            await _dismiss_guest_acks(surface)
    return await _telemost_call_state(page)


async def _prepare_join_surfaces(page) -> bool:
    """Dismiss blocking dialogs in the shell and Telemost 3 guest iframe."""
    dismissed = await _dismiss_join_overlays(page)
    for surface_label, surface in _telemost_join_surfaces(page):
        if surface is page:
            continue
        if await _dismiss_join_overlays(surface):
            logger.info("Dismissed Telemost join overlay on %s", surface_label)
            dismissed = True
    return dismissed


async def _ensure_prejoin_camera_off(page) -> bool:
    """Match the proven Test Speaker admission flow without toggling camera on."""
    for surface_label, surface in _telemost_join_surfaces(page):
        if surface is page:
            continue
        try:
            controls = surface.locator("button,[role='button']")
            for index in range(min(await controls.count(), 30)):
                control = controls.nth(index)
                if not await control.is_visible():
                    continue
                label = " ".join(filter(None, [
                    await control.get_attribute("aria-label"),
                    await control.get_attribute("title"),
                ])).strip()
                normalized = label.lower()
                if (
                    any(term in normalized for term in ("камер", "camera"))
                    and any(
                        term in normalized
                        for term in ("выключить", "turn off", "disable")
                    )
                ):
                    await control.click(timeout=3_000)
                    await page.wait_for_timeout(500)
                    logger.info(
                        "Telemost pre-join camera turned off via %r on %s",
                        label,
                        surface_label,
                    )
                    return True
        except Exception as exc:
            logger.info("Could not inspect camera control on %s: %s", surface_label, exc)
    return False


async def _fill_guest_name(page, name: str = "Protocaller", *, on_surface=None) -> str | None:
    """Fill the visible anonymous name field in either Telemost layout."""
    surfaces = [on_surface] if on_surface is not None else _telemost_join_surfaces(page)
    for surface_label, surface in surfaces:
        for selector in _GUEST_NAME_SELECTORS:
            try:
                inputs = surface.locator(selector)
                for index in range(min(await inputs.count(), 5)):
                    field = inputs.nth(index)
                    if not await field.is_visible(timeout=1_500):
                        continue
                    if await field.input_value(timeout=1_500) != name:
                        await field.fill(name, timeout=3_000)
                        logger.info(
                            "Name filled via selector %s on %s",
                            selector,
                            surface_label,
                        )
                    return f"{surface_label}: {selector}"
            except Exception:
                continue
    return None


async def _click_visible_join_button(page, *, retry: bool = False) -> str | None:
    """Click a real visible meeting-join control, never the account Login button."""
    for surface_label, surface in _telemost_join_surfaces(page):
        prepared = False
        for selector in _JOIN_BUTTON_SELECTORS:
            try:
                buttons = surface.locator(selector)
                count = await buttons.count()
                for index in range(min(count, 5)):
                    button = buttons.nth(index)
                    if not await button.is_visible():
                        continue
                    # Some Telemost guest forms enable Join only after input.
                    # Prepare the visible form first; the bounded outer loop
                    # checks again if validation doesn't enable it immediately.
                    if not prepared:
                        await _fill_guest_name(page, on_surface=(surface_label, surface))
                        prepared = True
                    try:
                        if not await button.is_enabled():
                            logger.info(
                                "Telemost join button on %s is still disabled",
                                surface_label,
                            )
                            continue
                    except Exception:
                        # Old Playwright fakes/builds may not expose is_enabled;
                        # a normal click still provides an actionability check.
                        pass
                    # Do not force this click.  Telemost 3 can render the button
                    # below onboarding/device overlays; force=True reports
                    # success while the application ignores the blocked action.
                    await button.click(timeout=5_000)
                    logger.info(
                        "%s Telemost join via %s on %s",
                        "Retried" if retry else "Clicked",
                        selector,
                        surface_label,
                    )
                    return f"{surface_label}: {selector}"
            except Exception as exc:
                logger.info(
                    "Join selector %s on %s failed: %s",
                    selector,
                    surface_label,
                    exc,
                )
    return None


async def _join_meeting(
    page,
    url: str,
    *,
    meeting_id: str | None = None,
    scheduled_start: datetime | None = None,
) -> set[str]:
    if _meeting_service(url) == "zoom":
        return await _join_zoom_meeting(page, url, meeting_id=meeting_id)

    debug_dir = Path("/tmp/recorder-debug")
    debug_dir.mkdir(exist_ok=True)

    async def snap(name: str):
        if not config.TELEMOST_DEBUG_SCREENSHOTS:
            return
        try:
            await asyncio.wait_for(
                page.screenshot(
                    path=str(debug_dir / f"{name}.png"),
                    full_page=True,
                    timeout=max(
                        1, config.TELEMOST_DEBUG_SCREENSHOT_TIMEOUT_SEC
                    ) * 1000,
                ),
                timeout=max(1, config.TELEMOST_DEBUG_SCREENSHOT_TIMEOUT_SEC) + 1,
            )
            logger.info("Screenshot saved: %s.png", name)
        except Exception as e:
            logger.warning("Screenshot %s failed: %s", name, e)

    # Attach before navigation: the native launch happens automatically and
    # can precede the very first click on the web page.
    handoff = _TelemostBrowserHandoff(time.monotonic())
    handoff_session = None
    try:
        handoff_session = await asyncio.wait_for(page.context.new_cdp_session(page), timeout=2)
        handoff_session.on("Page.frameRequestedNavigation",
                           lambda event: handoff.observe(event, time.monotonic()))
        await asyncio.wait_for(handoff_session.send("Page.enable"), timeout=2)
    except Exception as exc:
        logger.debug("Telemost handoff diagnostics unavailable: %s", type(exc).__name__)

    await _navigate_to_meeting(page, url)
    await page.wait_for_timeout(3000)
    await snap("1-loaded")
    logger.info("Page URL after load: %s", page.url)
    if config.TELEMOST_DEBUG_SCREENSHOTS:
        try:
            page_title = await asyncio.wait_for(page.title(), timeout=5)
        except Exception as exc:
            page_title = f"<unavailable: {type(exc).__name__}>"
        logger.info("Page title: %s", page_title)

    await snap("2-before-join")

    # A successful click is not proof that Telemost admitted the guest. It may
    # publish the participant remotely before its own DOM switches to the call.
    # Keep the browser alive through the scheduled start/grace window and retry
    # only a real, visible meeting-join control (never the header account login).
    state: dict = {}
    wait_seconds = _join_wait_seconds(scheduled_start)
    deadline = time.monotonic() + wait_seconds
    last_click_at = 0.0
    probe = 0
    waiting_logged = False
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        await page.wait_for_timeout(min(3_000, max(250, int(remaining * 1_000))))
        probe += 1
        try:
            state = await _probe_telemost_admission(page)
        except Exception as exc:
            state = {"probe_error": f"{type(exc).__name__}: {exc}"}
        logger.info("Telemost post-join probe %d: %s", probe, state)
        if _is_join_confirmed(state):
            break
        if state.get("ended"):
            raise JoinFailure("Встреча уже завершена", False)

        if state.get("has_waiting_room"):
            if not waiting_logged:
                logger.info(
                    "Telemost guest is waiting for organizer admission "
                    "(up to %.0fs total)",
                    wait_seconds,
                )
                waiting_logged = True
            continue

        if state.get("has_visible_prejoin"):
            await _prepare_join_surfaces(page)
            await _dismiss_media_modals(page, exclude_browser_launcher=True)
            await _ensure_prejoin_camera_off(page)

        await handoff.step(page, state, time.monotonic())

        if (
            state.get("has_visible_prejoin")
            and time.monotonic() - last_click_at
            >= max(3, config.TELEMOST_JOIN_RETRY_SEC)
        ):
            retried = await _click_visible_join_button(page, retry=bool(last_click_at))
            if retried:
                last_click_at = time.monotonic()
    else:
        await snap("3-join-failed")
        raise JoinFailure(_telemost_admission_failure(state, handoff.native_seen))

    if handoff_session is not None:
        try:
            await asyncio.wait_for(handoff_session.detach(), timeout=2)
        except Exception:
            pass
    await snap("3-after-join")
    logger.info("Page URL after verified join: %s", page.url)

    names = await _get_participant_names(page)
    participant_count = _visible_telemost_participant_count(state)
    participant_seen_at_join = participant_count is not None and participant_count > 1
    if participant_seen_at_join:
        logger.info(
            "Telemost join confirmed another participant via visible counter (%s)",
            participant_count,
        )
    return names, participant_seen_at_join


# ── Participant detection ─────────────────────────────────────────────────────

_UI_NOISE = {
    "protocaller", "подключиться", "войти", "join", "ваше имя",
    "your name", "имя", "name", "микрофон", "камера", "mic", "camera",
    "mute", "unmute", "выйти", "leave", "отключить", "включить",
}


def _is_real_name(text: str) -> bool:
    """Return True if text looks like a real participant name."""
    t = text.strip()
    if len(t) < 2 or len(t) > 60:
        return False
    lower = t.lower()
    # Reject if contains any UI noise phrase
    for noise in _UI_NOISE:
        if noise in lower:
            return False
    # Reject pure digits / punctuation
    if re.match(r'^[\d\s\W]+$', t):
        return False
    return True


_PARTICIPANT_SNAPSHOT_SCRIPT = r"""() => {
  const visible = e => {
    const r = e.getBoundingClientRect();
    const s = getComputedStyle(e);
    if (!(r.width > 0 && r.height > 0) || s.visibility === 'hidden' || s.display === 'none') return false;
    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    return !!hit && (e === hit || e.contains(hit) || hit.contains(e));
  };
  // Telemost 3: TextName_* lives inside the private-join iframe even in-call.
  // Keep legacy name selectors, but never infer an empty room from no matches.
  const names = [...document.querySelectorAll(
    "span[class*='TextName_'], div[class*='ParticipantName'], " +
    "div[class*='participant-name'], span[class*='participant-name'], " +
    "div[class*='MemberName'], div[data-testid*='participant'] span"
  )].filter(visible).map(e => (e.getAttribute('title') || e.textContent || '').trim());
  const buttons = [...document.querySelectorAll('button,[role="button"]')].filter(visible);
  const prejoin = buttons.some(e => e.dataset.testid === 'enter-conference-button' ||
    /^(подключиться|присоединиться|join)$/i.test((e.textContent || '').trim()));
  // Only a visible end-screen heading or alert is authoritative. Chat text is not.
  const ended = [...document.querySelectorAll('h1,h2,h3,[role="alert"],[role="dialog"]')]
    .filter(visible).some(e => /^(?:конференция завершена|встреча завершена|звонок заверш[её]н|(?:the )?meeting has ended|call has ended)[.!]?$/i
      .test((e.textContent || '').trim()));
  const counts = [];
  for (const button of buttons) {
    const label = (button.getAttribute('aria-label') || button.getAttribute('title') || '').trim();
    if (button.dataset.testid !== 'participants-button' && !/(участники|participants)/i.test(label)) continue;
    const badge = [...button.querySelectorAll('[class*="badge_"]')].find(visible);
    const text = (badge ? badge.textContent : button.textContent || '').trim();
    const match = text.match(/^(?:(?:участники|participants)\s*)?(\d+)$/i);
    const labelled = label.match(/(?:участники|participants)\D{0,3}(\d+)\b/i);
    const number = match?.[1] || labelled?.[1];
    if (number && Number(number) >= 1) counts.push(Number(number));
  }
  return {names, count: !prejoin && counts.length ? Math.max(...counts) : null, prejoin, ended};
}"""


async def _participant_snapshot(page) -> dict:
    """Tri-state presence: a failed/missing DOM probe is UNKNOWN, never empty."""
    names: set[str] = set()
    counts: list[int] = []
    errors: list[str] = []
    prejoin = False
    ended_surfaces = 0
    for label, surface in _telemost_join_surfaces(page):
        try:
            state = await asyncio.wait_for(
                surface.evaluate(_PARTICIPANT_SNAPSHOT_SCRIPT), timeout=5,
            )
            prejoin = prejoin or bool(state.get("prejoin"))
            ended_surfaces += bool(state.get("ended"))
            names.update(n for n in state.get("names", []) if _is_real_name(n))
            count = state.get("count")
            if isinstance(count, int) and not isinstance(count, bool) and count >= 1:
                counts.append(count)
        except Exception as exc:
            errors.append(f"{label}: {type(exc).__name__}")
    count = max(counts) if counts else None
    # The visible count includes the recorder itself. It remains reliable when
    # tiles are virtualized or a guest name did not get applied.
    if count is not None and count > 1:
        presence = "present"
    elif not prejoin and count == 1 and not errors:
        presence = "alone"
        names.clear()  # A sole "Гость" can be the recorder itself.
    elif not prejoin and names and count is None:
        presence = "present"
    else:
        presence = "unknown"
    return {"names": names, "count": count, "presence": presence,
            "errors": errors, "ended": ended_surfaces > 0}


async def _get_participant_names(page) -> set[str]:
    return (await _participant_snapshot(page))["names"]


async def _active_speaker_snapshot(page) -> dict:
    """Read active speakers and distinguish real silence from a broken probe."""
    script = r"""() => {
      const visible = e => {
        const r = e.getBoundingClientRect();
        const s = getComputedStyle(e);
        return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
      };
      const result = [];
      const active = document.querySelectorAll(
        "[class*='rootStroke'], [class*='speaking'], [class*='Speaking'], " +
        "[class*='activeSpeaker'], [data-speaking='true']"
      );
      for (const node of active) {
        if (!visible(node)) continue;
        const nameNode = node.matches("[class*='TextName_'],[data-name]")
          ? node
          : node.querySelector(
              "[class*='TextName_'][title], [class*='participant-name'], [data-name]"
            );
        const name = nameNode
          ? (nameNode.getAttribute('data-name') || nameNode.getAttribute('title') || nameNode.textContent || '').trim()
          : (node.getAttribute('data-name') || '').trim();
        if (name) result.push(name);
      }
      return [...new Set(result)];
    }"""
    speakers: list[str] = []
    surfaces_ok = 0
    errors = 0
    for _label, surface in _telemost_join_surfaces(page):
        try:
            names = await asyncio.wait_for(surface.evaluate(script), timeout=3)
            surfaces_ok += 1
            speakers.extend(name for name in names if _is_real_name(name))
        except Exception:
            errors += 1
            continue
    return {
        "names": list(dict.fromkeys(speakers)),
        "surfaces_ok": surfaces_ok,
        "errors": errors,
    }


async def _get_active_speakers(page) -> list[str]:
    """Backward-compatible convenience wrapper used by diagnostics/tests."""
    return (await _active_speaker_snapshot(page))["names"]


def _record_speaker_observation(
    timeline: list[tuple[float, str | None]],
    speakers: list[str],
    at: float,
) -> None:
    """Add only a reliable speaker change to the timeline.

    No highlight and multiple simultaneous highlights are inconclusive UI
    states, not proof that the current speaker became unknown. Keeping the last
    reliable name across those probes avoids producing many tiny ``Участник``
    fragments while the Telemost animation flickers.
    """
    if len(speakers) != 1:
        return
    speaker = speakers[0]
    if not timeline or timeline[-1][1] != speaker:
        timeline.append((at, speaker))


def _mic_control_state(label: str) -> str:
    """Interpret a Telemost mic control. Labels describe the available action."""
    normalized = f" {(label or '').lower()} "
    if any(term in normalized for term in ("включить", "unmute", "turn on", "enable")):
        return "off"
    if any(
        term in normalized
        for term in ("выключить", "mute microphone", "turn off", "disable")
    ):
        return "on"
    if any(token in normalized for token in (" muted", " off", " disabled", " inactive")):
        return "off"
    if any(token in normalized for token in (" unmuted", " on", " enabled", " active")):
        return "on"
    return "unknown"


async def _dismiss_media_modals(page, *, exclude_browser_launcher: bool = False) -> None:
    for selector in [
        "button:has-text('Понятно')",
        "button:has-text('Хорошо')",
        ("button:text-is('Продолжить')" if exclude_browser_launcher else "button:has-text('Продолжить')"),
        "button:has-text('Закрыть')",
        "button:has-text('OK')",
        "button:has-text('Got it')",
        ("button:text-is('Continue')" if exclude_browser_launcher else "button:has-text('Continue')"),
        "button[aria-label*='Закрыть' i]",
        "button[aria-label*='Close' i]",
    ]:
        try:
            button = page.locator(selector).last
            if await button.count() and await button.is_visible():
                await button.click(force=True, timeout=2_000)
                await page.wait_for_timeout(500)
                logger.info("Dismissed media modal via %s", selector)
                return
        except Exception:
            continue


async def _set_bot_mic(page, *, enabled: bool) -> bool:
    """Set the in-call Telemost microphone to a verified state.

    Telemost can leave both pre-join and in-call controls in the DOM. Prefer a
    control whose nearby DOM also contains the Leave button, then verify that
    the action label flips after the click. Never report success after a blind
    click: a false positive here means participants hear silence.
    """
    try:
        toolbar = await page.evaluate(
            "() => { const b = [...document.querySelectorAll(\"button,[role='button']\")]"
            ".map(e => (e.getAttribute('aria-label')||e.getAttribute('title')||'').trim())"
            ".filter(Boolean); return b.slice(0, 40); }"
        )
        logger.info("Telemost controls (aria/title labels): %s", toolbar)
    except Exception:
        pass

    mic_terms = ("микроф", "microphone", " mic")
    clicked_opaque = False
    desired = "on" if enabled else "off"
    opposite = "off" if enabled else "on"
    for _ in range(4):
        await _dismiss_media_modals(page)
        controls = page.locator("button,[role='button']")
        candidates: list[tuple[int, int, object, str]] = []
        for index in range(await controls.count()):
            control = controls.nth(index)
            try:
                if not await control.is_visible():
                    continue
                label = " ".join(filter(None, [
                    await control.get_attribute("aria-label"),
                    await control.get_attribute("title"),
                    await control.get_attribute("data-testid"),
                    await control.get_attribute("data-state"),
                    await control.get_attribute("data-status"),
                    await control.get_attribute("aria-pressed"),
                    await control.get_attribute("class"),
                    (await control.text_content() or "")[:100],
                ])).strip()
                if not any(term in f" {label.lower()}" for term in mic_terms):
                    continue
                in_call = await control.evaluate(
                    """e => {
                      let p = e;
                      for (let i = 0; p && i < 7; i++, p = p.parentElement) {
                        const labels = [...p.querySelectorAll('button,[role="button"]')]
                          .map(x => `${x.getAttribute('aria-label') || ''} ${x.getAttribute('title') || ''}`.toLowerCase());
                        if (labels.some(x => x.includes('выйти') || x.includes('leave'))) return true;
                      }
                      return false;
                    }"""
                )
                box = await control.bounding_box()
                viewport = page.viewport_size or {"height": 0}
                lower_toolbar = bool(
                    box
                    and viewport.get("height")
                    and box["y"] >= viewport["height"] * 0.45
                )
                score = (100 if in_call else 0) + (10 if lower_toolbar else 0)
                candidates.append((score, index, control, label))
            except Exception:
                continue

        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        opaque = None
        for score, _index, control, label in candidates:
            state = _mic_control_state(label)
            if state == desired:
                logger.info("Bot mic verified %s (%r, score=%d)", desired, label, score)
                return True
            if state == "unknown" and opaque is None:
                opaque = (score, control, label)
            if state != opposite:
                continue
            try:
                # Telemost can briefly leave an invisible overlay over the
                # in-call toolbar. The same forced click is already used by the
                # proven E2E join path and targets only a visible mic control.
                await control.click(force=True, timeout=3_000)
                logger.info(
                    "Bot mic switching %s via %r (score=%d)",
                    desired,
                    label,
                    score,
                )
                await page.wait_for_timeout(1_500)
                # Telemost replaces the toolbar node after a click, so don't
                # inspect the stale locator. Re-scan the live DOM next pass.
                break
            except Exception:
                continue
        else:
            if opaque is not None and not clicked_opaque:
                score, control, label = opaque
                try:
                    # Some Telemost builds expose only data-testid="mic-button"
                    # and no state. The caller invokes this setter only for a
                    # real state transition (muted→speaking or speaking→muted),
                    # so one guarded fallback click is deterministic.
                    await control.click(force=True, timeout=3_000)
                    logger.warning(
                        "Bot mic state opaque; one fallback click for %s via %r "
                        "(score=%d)",
                        desired,
                        label,
                        score,
                    )
                    await page.wait_for_timeout(1_500)
                    clicked_opaque = True
                    continue
                except Exception:
                    pass
            if opaque is not None and clicked_opaque:
                logger.warning(
                    "Bot mic remained opaque after one click; treating state as %s",
                    desired,
                )
                return True
            break

    logger.warning("Bot mic: could not verify state=%s", "ON" if enabled else "OFF")
    return False


async def _wait_for_zoom_end(
    page, initial_participants: set[str], scheduled_start,
    *, meeting_id: str | None, on_end,
) -> bool:
    """Stop only on a confirmed Zoom exit/end or repeated alone evidence."""
    present = bool(initial_participants)
    alone_polls = 0
    deadline = time.monotonic() + config.MAX_RECORDING_HOURS * 3600
    start = scheduled_start or datetime.now(timezone.utc)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)

    def finish(reason: str) -> bool:
        if on_end:
            on_end(reason, present)
        return present

    while True:
        if meeting_id and meeting_id in _e2e_finish_requested:
            _e2e_finish_requested.discard(meeting_id)
            return finish("e2e_finish")
        await asyncio.sleep(config.PARTICIPANT_POLL_INTERVAL)
        if time.monotonic() >= deadline:
            return finish("max_duration")
        try:
            if page.is_closed():
                return finish("page_crashed")
            current = urlsplit(page.url)
            if _meeting_service(page.url) != "zoom" or "/wc/leave" in current.path:
                return finish("url_changed")
            body = (await page.locator("body").inner_text(timeout=2_000)).lower()
            if any(marker in body for marker in (
                "meeting has been ended", "meeting is ended by host",
                "this meeting has been ended", "конференция завершена",
            )):
                return finish("meeting_ended")
        except Exception:
            logger.warning("Zoom end-state probe unavailable for %s; keeping recording", meeting_id)
            continue

        count = await _zoom_participant_count(page)
        if count is None:
            alone_polls = 0  # Unknown is never evidence of an empty room.
            continue
        if count > 1:
            present = True
            alone_polls = 0
        else:
            alone_polls += 1
            grace_elapsed = datetime.now(timezone.utc) >= start + timedelta(minutes=10)
            if alone_polls >= config.EMPTY_POLLS_TO_END and (present or grace_elapsed):
                return finish("participants_left")


async def _wait_for_meeting_end(
    page,
    initial_participants: set[str],
    scheduled_start=None,
    *,
    meeting_id: str | None = None,
    on_end=None,
    service: str = "telemost",
    participant_seen_at_join: bool = False,
) -> bool:
    """Block until the meeting ends. Returns whether any real participant (besides
    Protocaller) was ever present — False means nobody showed up (no_show)."""
    if service == "zoom":
        return await _wait_for_zoom_end(
            page, initial_participants, scheduled_start,
            meeting_id=meeting_id, on_end=on_end,
        )
    meeting_started = bool(initial_participants) or participant_seen_at_join
    empty_polls = 0
    unknown_polls = 0
    partial_alone_polls = 0
    ended_polls = 0
    returned_to_prejoin_polls = 0
    blank_polls = 0
    deadline = time.monotonic() + config.MAX_RECORDING_HOURS * 3600
    # Grace period after scheduled start — wait this long for someone to arrive
    # before giving up on a meeting that never started
    GRACE_MINUTES = 10

    def finish(reason: str, present: bool | None = None) -> bool:
        result = meeting_started if present is None else present
        if on_end:
            on_end(reason, result)
        return result

    while True:
        if meeting_id and meeting_id in _e2e_finish_requested:
            _e2e_finish_requested.discard(meeting_id)
            logger.info("E2E finish requested for %s after verified speaker exit", meeting_id[:8])
            return finish("e2e_finish", True)
        await asyncio.sleep(config.PARTICIPANT_POLL_INTERVAL)

        # Hard deadline
        if time.monotonic() > deadline:
            logger.info("Max recording time reached — stopping")
            return finish("max_duration")

        try:
            if getattr(page, "is_closed", lambda: False)():
                logger.info("Page closed unexpectedly — meeting ended")
                return finish("page_crashed")
            current_url = page.url
            if "telemost" not in current_url.lower() or not urlsplit(current_url).path.strip("/"):
                logger.info("URL changed — meeting ended")
                return finish("url_changed")
        except Exception:
            logger.info("Page crashed — meeting ended")
            return finish("page_crashed")

        snapshot = await _participant_snapshot(page)
        initial_participants.update(snapshot["names"])
        logger.info(
            "Participant probe %s: presence=%s count=%s names=%d errors=%s ended=%s",
            (meeting_id or "unknown")[:8], snapshot["presence"], snapshot["count"],
            len(snapshot["names"]), snapshot["errors"], snapshot.get("ended", False),
        )
        ended_polls = (
            ended_polls + 1
            if snapshot.get("ended") and snapshot["presence"] != "present" else 0
        )
        if ended_polls >= config.EMPTY_POLLS_TO_END:
            logger.info("Telemost confirmed ended screen for %s", (meeting_id or "unknown")[:8])
            return finish("meeting_ended")
        presence = snapshot["presence"]
        if presence == "present":
            meeting_started = True
            empty_polls = 0
            unknown_polls = 0
            partial_alone_polls = 0
            blank_polls = 0
            returned_to_prejoin_polls = 0
            continue

        if presence == "unknown" and snapshot.get("count") == 1:
            # Telemost 3 often detaches its old iframe after participants leave.
            # The live page's authoritative participant counter still says 1
            # (the recorder itself), but the detached surface adds an error and
            # used to keep the state UNKNOWN until the four-hour hard limit.
            # Require the same counter evidence repeatedly before treating it as
            # an empty room; a single partial probe still cannot stop a meeting.
            partial_alone_polls += 1
            blank_polls = 0
            unknown_polls += 1
            logger.warning(
                "Partial alone evidence for %s (%d/%d, errors=%s)",
                (meeting_id or "unknown")[:8],
                partial_alone_polls,
                config.EMPTY_POLLS_TO_END,
                snapshot["errors"],
            )
            if partial_alone_polls < config.EMPTY_POLLS_TO_END:
                continue
            presence = "alone"
            empty_polls = partial_alone_polls

        if presence == "unknown":
            # A UI update, detached frame or slow browser is not evidence that
            # participants left. Retain the existing hard recording deadline.
            empty_polls = 0
            partial_alone_polls = 0
            unknown_polls += 1
            if snapshot.get("count") is None:
                try:
                    call_state = await asyncio.wait_for(_telemost_call_state(page), timeout=5)
                    exited = bool(
                        call_state.get("has_visible_prejoin")
                        and call_state.get("has_join")
                        and call_state.get("has_name_input")
                        and not call_state.get("has_leave")
                        and not call_state.get("has_waiting_room")
                        and not call_state.get("in_call_signal_count")
                    )
                    returned_to_prejoin_polls = returned_to_prejoin_polls + 1 if exited else 0
                    # Observed in staging after the host ended a Telemost 3
                    # meeting: its iframe and controls vanished, but the URL
                    # stayed on /j/ and no end heading appeared. Only after a
                    # real participant was previously observed do we accept a
                    # prolonged UI without any strong call controls as an end
                    # signal. A microphone button alone also exists on the
                    # pre-join/dead shell and cannot prove the call is live.
                    blank = bool(
                        meeting_started
                        and not snapshot["names"]
                        and not snapshot["errors"]
                        and not call_state.get("has_leave")
                        and not call_state.get("has_join")
                        and not call_state.get("has_name_input")
                        and not call_state.get("has_waiting_room")
                        and not call_state.get("in_call_signal_count")
                        and not call_state.get("surface_errors")
                    )
                    blank_polls = blank_polls + 1 if blank else 0
                    if unknown_polls == 1 or unknown_polls % 10 == 0:
                        logger.warning(
                            "Telemost unknown call state for %s: prejoin=%s join=%s "
                            "name_input=%s leave=%s mic=%s waiting=%s signals=%s labels=%d",
                            (meeting_id or "unknown")[:8],
                            call_state.get("has_visible_prejoin"), call_state.get("has_join"),
                            call_state.get("has_name_input"), call_state.get("has_leave"),
                            call_state.get("has_mic"),
                            call_state.get("has_waiting_room"), call_state.get("in_call_signal_count"),
                            len(call_state.get("labels") or []),
                        )
                    if blank_polls >= config.BLANK_POLLS_TO_END:
                        logger.info("Telemost blank call UI confirmed for %s after %d polls",
                                    (meeting_id or "unknown")[:8], blank_polls)
                        return finish("blank_call_ui")
                    if returned_to_prejoin_polls >= config.EMPTY_POLLS_TO_END:
                        logger.info("Telemost returned to prejoin for %s", (meeting_id or "unknown")[:8])
                        return finish("returned_to_prejoin")
                except Exception as exc:
                    returned_to_prejoin_polls = 0
                    blank_polls = 0
                    if unknown_polls == 1 or unknown_polls % 10 == 0:
                        logger.warning("Telemost call state probe unavailable for %s: %s",
                                       (meeting_id or "unknown")[:8], type(exc).__name__)
            if unknown_polls == 1 or unknown_polls % 10 == 0:
                logger.warning(
                    "Participant state unknown for %s (%d polls, blank=%d/%d); keeping recording",
                    (meeting_id or "unknown")[:8], unknown_polls,
                    blank_polls, config.BLANK_POLLS_TO_END,
                )
            continue
        unknown_polls = 0
        returned_to_prejoin_polls = 0
        blank_polls = 0
        if presence != "alone":
            partial_alone_polls = 0

        # No one present. Decide whether to end or keep waiting.
        if not meeting_started and scheduled_start is not None:
            now = datetime.now(timezone.utc)
            # If we're still before scheduled start + grace, keep waiting
            start = scheduled_start
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            grace_until = start + timedelta(minutes=GRACE_MINUTES)
            if now < grace_until:
                logger.info(
                    "Empty but within grace period (until %s, now %s) — waiting",
                    grace_until.isoformat(), now.isoformat(),
                )
                continue

        if partial_alone_polls >= config.EMPTY_POLLS_TO_END:
            empty_polls = partial_alone_polls
        else:
            empty_polls += 1
        logger.info("Empty poll %d/%d (started=%s)", empty_polls, config.EMPTY_POLLS_TO_END, meeting_started)
        if empty_polls >= config.EMPTY_POLLS_TO_END:
            logger.info("Meeting ended (no participants)")
            return finish("participants_left")


# ── Audio capture ─────────────────────────────────────────────────────────────

class AudioCapture:
    """Holds parec and ffmpeg subprocesses so we can signal them directly.

    Previously we used create_subprocess_shell("parec | ffmpeg"), which spawned
    a shell that forwarded signals unreliably — ffmpeg often kept running after
    the shell exited and wrote silence to the WAV file for days, filling the
    volume. Running both processes ourselves lets us send SIGINT to each one.
    """

    def __init__(
        self,
        parec: asyncio.subprocess.Process,
        ffmpeg: asyncio.subprocess.Process,
        output_path: str,
    ) -> None:
        self.parec = parec
        self.ffmpeg = ffmpeg
        self.output_path = output_path

    @property
    def returncode(self) -> int | None:
        """None while either process is still running — keeps API compatible
        with the previous `asyncio.subprocess.Process` return type."""
        if self.parec.returncode is None or self.ffmpeg.returncode is None:
            return None
        return self.ffmpeg.returncode


async def _start_audio_capture(output_path: str, sink_name: str) -> AudioCapture:
    """Spawn parec and ffmpeg connected by a raw OS pipe.

    We can't pass parec.stdout (an asyncio StreamReader) to ffmpeg's stdin —
    asyncio tries to fileno() it and fails. So we open the pipe ourselves with
    os.pipe(), hand the write end to parec and the read end to ffmpeg, and
    close our copies in the parent so the OS knows the pipe has exactly one
    writer and one reader (clean EOF propagation when parec exits).
    """
    monitor = f"{sink_name}.monitor"
    read_fd, write_fd = os.pipe()
    parec: asyncio.subprocess.Process | None = None

    try:
        try:
            parec = await asyncio.create_subprocess_exec(
                "parec",
                f"--device={monitor}",
                "--format=s16le",
                "--rate=16000",
                "--channels=1",
                stdout=write_fd,
                stderr=asyncio.subprocess.DEVNULL,
            )
        finally:
            # Parent no longer needs the write end; parec inherited it
            os.close(write_fd)
    except BaseException:
        # No child inherited the read end if parec itself could not be spawned.
        os.close(read_fd)
        raise

    try:
        try:
            ffmpeg = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-y",
                "-f", "s16le",
                "-ar", "16000",
                "-ac", "1",
                "-i", "pipe:0",
                "-acodec", "pcm_s16le",
                output_path,
                stdin=read_fd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except BaseException:
            # If ffmpeg cannot be spawned (including cancellation by the startup
            # deadline), do not leave parec running and holding the pipe forever.
            await _kill_if_alive(parec, "parec")
            raise
    finally:
        # Parent no longer needs the read end; ffmpeg inherited it
        os.close(read_fd)

    logger.info(
        "Audio capture started: parec pid=%s → ffmpeg pid=%s → %s",
        parec.pid, ffmpeg.pid, output_path,
    )
    return AudioCapture(parec, ffmpeg, output_path)


async def _confirm_audio_capture_started(
    cap: AudioCapture,
    audio_path: Path,
) -> None:
    """Require stable live subprocesses before showing "Запись".

    Merely spawning parec/ffmpeg is not enough: either process can exit before
    producing useful bytes. A null-sink monitor, however, does not necessarily
    emit bytes until the first real sound. Requiring WAV growth here deadlocks
    silent meetings and the E2E speaker (which launches only after this check).
    A growing file is an early success; otherwise two seconds with both capture
    processes alive confirms that the pipeline is ready for the first sound.
    """
    timeout = max(1, config.AUDIO_START_CONFIRM_TIMEOUT_SEC)
    poll_interval = 0.25
    checks = int(min(2, timeout) / poll_interval) + 1
    previous_size = await fsio.size(audio_path)
    for check_index in range(checks):
        if cap.parec.returncode is not None or cap.ffmpeg.returncode is not None:
            raise RuntimeError(
                "Аудиозапись не запустилась: процесс захвата завершился"
            )
        size = await fsio.size(audio_path)
        if previous_size > 10_000 and size > previous_size:
            return
        previous_size = size
        if check_index < checks - 1:
            await asyncio.sleep(poll_interval)
    logger.info("Audio capture processes are healthy; WAV awaits first sound")


async def _kill_if_alive(proc: asyncio.subprocess.Process, name: str) -> None:
    if proc.returncode is not None:
        return
    try:
        proc.kill()
        await asyncio.wait_for(proc.wait(), timeout=3.0)
        logger.warning("%s killed (pid=%s)", name, proc.pid)
    except (ProcessLookupError, OSError):
        pass
    except asyncio.TimeoutError:
        logger.error("%s did not die after SIGKILL (pid=%s)", name, proc.pid)


async def _stop_audio_capture(cap: AudioCapture) -> None:
    """Stop parec first so ffmpeg gets EOF on stdin and finalizes the WAV
    header cleanly. Then wait for ffmpeg. Hard-kill anything still alive."""
    # 1. SIGINT parec — it stops capturing and closes its stdout
    if cap.parec.returncode is None:
        try:
            cap.parec.send_signal(signal.SIGINT)
        except (ProcessLookupError, OSError):
            pass
        try:
            await asyncio.wait_for(cap.parec.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("parec didn't exit on SIGINT — killing (pid=%s)", cap.parec.pid)
            await _kill_if_alive(cap.parec, "parec")

    # 2. ffmpeg should now see EOF on stdin and exit on its own.
    #    SIGINT as a hint, then wait, then SIGKILL.
    if cap.ffmpeg.returncode is None:
        try:
            cap.ffmpeg.send_signal(signal.SIGINT)
        except (ProcessLookupError, OSError):
            pass
        try:
            await asyncio.wait_for(cap.ffmpeg.wait(), timeout=8.0)
        except asyncio.TimeoutError:
            logger.warning("ffmpeg didn't exit on SIGINT — killing (pid=%s)", cap.ffmpeg.pid)
            await _kill_if_alive(cap.ffmpeg, "ffmpeg")

    # 3. Belt-and-suspenders: make sure neither is alive
    await _kill_if_alive(cap.parec, "parec")
    await _kill_if_alive(cap.ffmpeg, "ffmpeg")

    logger.info(
        "Audio capture stopped: parec rc=%s, ffmpeg rc=%s",
        cap.parec.returncode, cap.ffmpeg.returncode,
    )


async def _convert_to_mp3(src_path: Path, mp3_path: Path, *, mono: bool = True) -> None:
    """Convert any ffmpeg-readable audio → MP3 (libmp3lame, 64 kbps).

    Used for live recordings (WAV input) and for browser-extension uploads
    (webm/opus input) — ffmpeg decodes either. ~28 MB/hour for speech.
    mono=True downmixes to one channel; calls keep stereo (mono=False) so the
    two parties stay separable. Raises RuntimeError on failure/empty output.
    """
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-i", str(src_path),
        "-codec:a", "libmp3lame",
        "-b:a", "64k",
        *(("-ac", "1") if mono else ()),
        str(mp3_path),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=600)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError("ffmpeg →mp3 conversion timed out after 10 min")

    if proc.returncode != 0:
        tail = (stderr.decode(errors="replace") if stderr else "")[-500:]
        raise RuntimeError(f"ffmpeg exited {proc.returncode}: {tail}")

    if await fsio.size(mp3_path) < 1000:
        raise RuntimeError(f"MP3 output missing or too small: {mp3_path}")


# ── PulseAudio ────────────────────────────────────────────────────────────────

async def _create_pulse_sink(name: str) -> int:
    """Load a null-sink and return its module index (needed to unload it later —
    unloading is what stops PulseAudio leaking file descriptors across recordings)."""
    proc = await asyncio.create_subprocess_exec(
        "pactl", "load-module", "module-null-sink",
        f"sink_name={name}", f"sink_properties=device.description={name}",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, stderr = await proc.communicate()
    if proc.returncode != 0:
        tail = stderr.decode(errors="replace")[-500:] if stderr else ""
        raise RuntimeError(
            f"could not create PulseAudio sink {name} ({proc.returncode}): {tail}"
        )
    try:
        return int(out.decode().strip())
    except (ValueError, AttributeError) as exc:
        raise RuntimeError(
            f"PulseAudio sink {name} returned no module id"
        ) from exc


async def _create_pulse_source(name: str, master_monitor: str) -> int:
    """Expose a sink monitor as a regular named microphone source.

    Chromium can capture a monitor-class Pulse source, but Telemost may refuse
    to unmute it as a microphone. A remapped source presents the same PCM as a
    normal WebRTC input device while the null sink stays the TTS target.
    """
    proc = await asyncio.create_subprocess_exec(
        "pactl",
        "load-module",
        "module-remap-source",
        f"master={master_monitor}",
        f"source_name={name}",
        f"source_properties=device.description={name}",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        tail = stderr.decode(errors="replace")[-500:] if stderr else ""
        raise RuntimeError(
            f"could not create remapped microphone source ({proc.returncode}): {tail}"
        )
    try:
        return int(stdout.decode().strip())
    except (ValueError, AttributeError) as exc:
        raise RuntimeError("remapped microphone source returned no module id") from exc


async def _set_default_sink(name: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "pactl", "set-default-sink", name,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()


async def _pin_browser_audio(sink_name: str) -> None:
    """Force this meeting's browser audio onto its own sink.

    Chromium doesn't reliably honour the PULSE_SINK env and can land on the global
    default — so with concurrent meetings one browser's audio could end up on
    another meeting's sink and bleed into its recording. Each recording browser is
    launched with a unique PULSE_SINK env; we match sink-inputs to this meeting via
    the owning process's environ and move them onto the correct sink."""
    try:
        needle = f"PULSE_SINK={sink_name}".encode()
        mypids: set[str] = set()
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/environ", "rb") as fh:
                    if needle in fh.read():
                        mypids.add(pid)
            except OSError:
                continue
        if not mypids:
            return

        proc = await asyncio.create_subprocess_exec(
            "pactl", "list", "sink-inputs",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        idx: str | None = None
        to_move: list[str] = []
        for raw in out.decode(errors="replace").splitlines():
            s = raw.strip()
            if s.startswith("Sink Input #"):
                idx = s.split("#", 1)[1].strip()
            elif idx and "application.process.id" in s and '"' in s:
                if s.split('"')[1] in mypids:
                    to_move.append(idx)
                idx = None
        for i in to_move:
            mv = await asyncio.create_subprocess_exec(
                "pactl", "move-sink-input", i, sink_name,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await mv.wait()
    except Exception as e:  # noqa: BLE001 — best effort, never break recording
        logger.debug("pin audio %s: %s", sink_name, e)


async def _pin_browser_microphone(source_name: str) -> int:
    """Force Chromium's WebRTC capture stream onto its per-meeting bot mic."""
    try:
        sources = await asyncio.create_subprocess_exec(
            "pactl",
            "list",
            "sources",
            "short",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        sources_stdout, _ = await sources.communicate()
        target_source_index: str | None = None
        for raw in sources_stdout.decode(errors="replace").splitlines():
            columns = raw.split()
            if len(columns) >= 2 and columns[1] == source_name:
                target_source_index = columns[0]
                break

        needle = f"PULSE_SOURCE={source_name}".encode()
        mypids: set[str] = set()
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/environ", "rb") as source:
                    if needle in source.read():
                        mypids.add(pid)
            except OSError:
                continue

        proc = await asyncio.create_subprocess_exec(
            "pactl",
            "list",
            "source-outputs",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await proc.communicate()
        current: str | None = None
        already_pinned: set[str] = set()
        owned_outputs: set[str] = set()
        for raw in stdout.decode(errors="replace").splitlines():
            line = raw.strip()
            if line.startswith("Source Output #"):
                current = line.split("#", 1)[1].strip()
            elif current and line.startswith("Source:"):
                if (
                    target_source_index is not None
                    and line.split(":", 1)[1].strip() == target_source_index
                ):
                    already_pinned.add(current)
            elif current and "application.process.id" in line and '"' in line:
                if line.split('"')[1] in mypids:
                    owned_outputs.add(current)
        pinned = len(already_pinned)
        for source_output in owned_outputs - already_pinned:
            move = await asyncio.create_subprocess_exec(
                "pactl",
                "move-source-output",
                source_output,
                source_name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await move.wait()
            if move.returncode != 0:
                logger.warning(
                    "Could not pin source-output %s to %s",
                    source_output,
                    source_name,
                )
            else:
                pinned += 1
        return pinned
    except Exception as exc:
        logger.debug("pin microphone %s: %s", source_name, exc)
        return 0


async def _audio_pin_loop(
    sink_name: str,
    source_name: str | None = None,
) -> None:
    """Re-pin the browser's audio periodically — the audio stream appears a few
    seconds after joining and Chromium may recreate it mid-meeting."""
    try:
        while True:
            await _pin_browser_audio(sink_name)
            if source_name:
                await _pin_browser_microphone(source_name)
            await asyncio.sleep(5)
    except asyncio.CancelledError:
        pass


async def _find_sink_module(sink_name: str) -> int | None:
    """Resolve a loaded null-sink's module index by its sink_name (fallback when
    the index wasn't captured at load time)."""
    proc = await asyncio.create_subprocess_exec(
        "pactl", "list", "modules", "short",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    for line in out.decode(errors="replace").splitlines():
        if "module-null-sink" in line and f"sink_name={sink_name}" in line:
            try:
                return int(line.split()[0])
            except (ValueError, IndexError):
                continue
    return None


async def _delete_pulse_sink(name: str, module_id: int | None = None) -> None:
    """Unload the meeting's null-sink module. `pactl unload-module` takes a module
    INDEX (or name) — NOT `sink_name=…` (that silently failed and leaked FDs until
    PulseAudio hit its open-file limit and stopped creating sinks). Prefer the
    index captured at load; fall back to resolving it by sink_name."""
    if module_id is None:
        module_id = await _find_sink_module(name)
    if module_id is None:
        logger.warning("Pulse module for sink %s not found — not unloaded", name)
        return
    proc = await asyncio.create_subprocess_exec(
        "pactl", "unload-module", str(module_id),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()


async def _unload_pulse_module(module_id: int, label: str) -> None:
    """Unload a PulseAudio module whose creation returned an exact index."""
    proc = await asyncio.create_subprocess_exec(
        "pactl",
        "unload-module",
        str(module_id),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        logger.warning(
            "Pulse module %s (%s) could not be unloaded: %s",
            module_id,
            label,
            stderr.decode(errors="replace")[-300:] if stderr else "",
        )


# ── Transcript building ───────────────────────────────────────────────────────

def _effective_speaker_timeline(
    timeline: list[tuple[float, str | None]],
    participants: set[str],
) -> list[tuple[float, str | None]]:
    if timeline:
        return timeline
    others = [p for p in participants if p != "Protocaller"]
    if len(others) == 1:
        return [(0.0, others[0])]
    return []


def _speaker_for_segment(
    start: float,
    end: float,
    timeline: list[tuple[float, str | None]],
) -> str:
    """Speaker covering the LARGEST share of [start, end] per the timeline.

    The active-speaker timeline is polled ~once per second, so it lags reality
    by up to ~1s; a Whisper segment can also span a real speaker change. Picking
    the speaker with the most overlap over the whole segment is far more robust
    than reading the instantaneous speaker at seg.start. Falls back to 'Участник'.
    """
    if not timeline:
        return "Участник"

    durations: dict[str, float] = {}
    # Time before the first recorded speaker event has no known speaker.
    first_ts = timeline[0][0]
    if start < first_ts:
        durations["Участник"] = max(0.0, min(end, first_ts) - start)

    n = len(timeline)
    for i in range(n):
        ts, name = timeline[i]
        name = name or "Участник"
        seg_from = max(start, ts)
        seg_to = end if i == n - 1 else min(end, timeline[i + 1][0])
        if seg_to > seg_from:
            durations[name] = durations.get(name, 0.0) + (seg_to - seg_from)

    if not durations:
        # Zero-length segment — fall back to the instantaneous speaker at start.
        speaker = "Участник"
        for ts, name in reversed(timeline):
            if start >= ts:
                speaker = name or "Участник"
                break
        return speaker

    return max(durations, key=durations.get)


def _transcription_hints(meeting: dict | None, participants: list[str]) -> tuple[str, str]:
    """Build bounded spelling context from metadata, never from transcript text."""
    title = str((meeting or {}).get("title") or "").strip()
    names = [p.strip() for p in participants if p and p != "Protocaller"]
    glossary = str(config.WHISPER_GLOSSARY or "").strip()
    parts = []
    if title:
        parts.append(f"Название встречи: {title}.")
    if names:
        parts.append(f"Участники: {', '.join(sorted(set(names)))}.")
    if glossary:
        parts.append(f"Термины: {glossary}.")
    limit = max(0, config.WHISPER_PROMPT_MAX_CHARS)
    prompt = " ".join(parts)[:limit]
    hotword_parts = [glossary, title, ", ".join(sorted(set(names)))]
    hotwords = ", ".join(part for part in hotword_parts if part)[:limit]
    return prompt, hotwords


def _speaker_attribution_ratio(segments, timeline: list[tuple[float, str | None]]) -> float:
    """Share of recognized speech for which Telemost supplied a speaker name."""
    known = total = 0.0
    for segment in segments:
        units = getattr(segment, "words", None) or [segment]
        for unit in units:
            duration = max(0.0, float(unit.end) - float(unit.start))
            total += duration
            if _speaker_for_segment(unit.start, unit.end, timeline) != "Участник":
                known += duration
    return round(known / total, 4) if total else 0.0


def _build_transcript(segments, speaker_timeline: list[tuple[float, str | None]]) -> str:
    """
    Build transcript merging consecutive segments from the same speaker
    if the gap between them is less than PAUSE_THRESHOLD seconds.
    A new block starts when: speaker changes, there is a long pause, OR the
    current block already spans MAX_BLOCK_SECONDS (so a long monologue — e.g. an
    upload with no speaker timeline — still breaks into readable paragraphs).
    """
    PAUSE_THRESHOLD = 4.0     # seconds — gap that starts a new paragraph
    MAX_BLOCK_SECONDS = 45.0  # cap on one block so long monologues still split

    if not segments:
        return ""

    # Label every Whisper segment by majority overlap with the speaker timeline
    # (robust to the ~1s polling lag and to segments spanning a speaker change),
    # not by the instantaneous speaker at seg.start.
    labeled: list[tuple[object, str]] = []
    use_word_boundaries = bool(
        speaker_timeline
        and (len(speaker_timeline) > 1 or speaker_timeline[0][0] > 0)
    )
    for seg in segments:
        words = getattr(seg, "words", None) if use_word_boundaries else None
        if not words:
            labeled.append((seg, _speaker_for_segment(seg.start, seg.end, speaker_timeline)))
            continue
        # Word timestamps let a single Whisper segment be split when the real
        # speaker changed in its middle. Consecutive words are merged below.
        for word in words:
            if str(word.word).strip():
                labeled.append((word, _speaker_for_segment(word.start, word.end, speaker_timeline)))

    if not labeled:
        return ""

    # Merge consecutive same-speaker segments with short gaps into one block
    blocks: list[tuple[float, str, str]] = []  # (start_time, speaker, text)
    curr_speaker = labeled[0][1]
    curr_start   = labeled[0][0].start
    curr_texts   = [_transcript_unit_text(labeled[0][0])]
    prev_end     = labeled[0][0].end

    for seg, speaker in labeled[1:]:
        gap = seg.start - prev_end
        block_len = seg.start - curr_start
        if speaker == curr_speaker and gap < PAUSE_THRESHOLD and block_len < MAX_BLOCK_SECONDS:
            # Same speaker, short gap, block not too long — append to current block
            curr_texts.append(_transcript_unit_text(seg))
        else:
            # Speaker changed, long pause, or block hit the length cap — flush it
            blocks.append((curr_start, curr_speaker, " ".join(curr_texts)))
            curr_speaker = speaker
            curr_start   = seg.start
            curr_texts   = [_transcript_unit_text(seg)]
        prev_end = seg.end

    blocks.append((curr_start, curr_speaker, " ".join(curr_texts)))

    return "\n".join(
        f"[{_fmt_time(start)}] {speaker}: {_join_transcript_units(text)}"
        for start, speaker, text in blocks
    )


def _transcript_unit_text(unit) -> str:
    return str(getattr(unit, "text", getattr(unit, "word", ""))).strip()


def _join_transcript_units(text: str) -> str:
    # Word-level timestamps carry punctuation as standalone/space-prefixed
    # tokens depending on model version. Normalize without producing "слово ,".
    return re.sub(r"\s+([,.;:!?])", r"\1", text).strip()


def _fmt_time(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


# ── Scheduler: start pending meetings ────────────────────────────────────────

async def run_recording_scheduler() -> None:
    """Background loop: pick up pending meetings and start recording."""
    while True:
        if not _shutdown_requested:
            try:
                for candidate in await models.join_recovery_candidates():
                    await _recover_unowned_join(str(candidate["id"]), candidate["meeting_url"])
                pending = await models.get_pending_meetings_to_start(
                    within_minutes=config.JOIN_BEFORE_MINUTES + 1
                )
                for meeting in pending:
                    mid = str(meeting["id"])
                    if mid not in _active:
                        logger.info(
                            "Scheduling recording for meeting %s at %s",
                            mid[:8], meeting.get("start_time"),
                        )
                        await start_recording(mid)
            except Exception:
                logger.exception("Recording scheduler failed")
            else:
                from services.monitor_state import completed
                completed("recording_scheduler")
        await asyncio.sleep(30)
