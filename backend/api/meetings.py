"""Meeting routes: list, detail, transcript, audio stream."""
import os
import re
import logging
import asyncio
import hashlib
import secrets
from datetime import datetime, timedelta
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StrictInt
from uuid import UUID
from typing import Annotated

from auth.deps import get_current_user
from config import config
from database import models

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/meetings", tags=["meetings"])

CurrentUser = Annotated[dict, Depends(get_current_user)]


@router.get("/calendar-status")
async def calendar_status(user: CurrentUser):
    """Return whether the current user has connected and enabled their Google Calendar."""
    return await models.get_calendar_status(user["user_id"])


@router.get("/my-calendars")
async def my_calendars(user: CurrentUser):
    """List only the signed-in user's connected calendars."""
    managed = await models.get_calendars(owner_user_id=user["user_id"])
    available = await models.get_calendars(owner_user_id=user["user_id"], managed=False)
    return {"calendars": managed + available}


class SetOwnCalendarEnabledRequest(BaseModel):
    record_enabled: bool


@router.patch("/my-calendars/{calendar_id}")
async def set_my_calendar_enabled(
    calendar_id: int, req: SetOwnCalendarEnabledRequest, user: CurrentUser,
):
    if not await models.set_own_calendar_record_enabled(
        user["user_id"], calendar_id, req.record_enabled,
    ):
        raise HTTPException(404, "Календарь не найден")
    return {"ok": True}


# Skimmable-by-design weekly summary. Kept short on purpose: a one-glance recap
# plus one line per topic/meeting. Length is bounded by both this format and a
# small max_tokens below.
_WEEK_SYSTEM_PROMPT = (
    "Ты составляешь КОРОТКУЮ сводку по итогам рабочей недели на основе полных "
    "транскриптов встреч (каждая — со своим заголовком и текстом с разбивкой по "
    "участникам, формат реплики «[ВРЕМЯ] Имя: текст»).\n\n"
    "Сводку должно быть видно одним взглядом, почти без прокрутки. Формат строго такой:\n"
    "1) Первая строка — обзор недели в 1–2 предложениях.\n"
    "2) Дальше маркированный список, по одному пункту на тему/встречу. Каждый пункт — "
    "ОДНА короткая строка вида «‹заказчик/проект/тема› — суть и ключевое решение или итог».\n"
    "3) Если несколько встреч по одной теме — объедини их в один пункт.\n\n"
    "Ограничения: не больше 8 пунктов; никаких длинных абзацев, цитат и воды; "
    "опирайся только на транскрипты, ничего не выдумывай; пиши на русском языке."
)


def _week_signature(meetings: list[dict]) -> str:
    """Stable hash over (id, updated_at) of the in-window meetings, plus the
    summary prompt. Changes when a meeting is added, edited (updated_at moves),
    drops out of the 7-day window, OR the prompt/format itself changes — so a
    prompt tweak transparently invalidates all cached summaries."""
    import hashlib
    items = []
    for m in meetings:
        upd = m.get("updated_at")
        upd_str = upd.isoformat() if hasattr(upd, "isoformat") else str(upd)
        items.append(f"{m['id']}:{upd_str}")
    raw = "|".join(sorted(items)) + "||" + _WEEK_SYSTEM_PROMPT
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@router.get("/week-summary")
async def week_summary(user: CurrentUser):
    """AI-generated summary of the last 7 days for Dashboard.

    Cached per user: regenerated via OpenAI only when the set of in-window
    meetings changes (see _week_signature); otherwise served from week_summaries.
    """
    from openai import AsyncOpenAI
    meetings = await models.get_meetings_this_week(user["user_id"], user["is_admin"])
    if not meetings:
        return {"summary": None, "count": 0}

    signature = _week_signature(meetings)
    cached = await models.get_week_summary_cache(user["user_id"])
    if cached and cached["signature"] == signature and cached.get("summary"):
        return {"summary": cached["summary"], "count": cached["meeting_count"]}

    # Feed FULL transcripts (with speaker labels), newest first, up to the budget.
    max_chars = config.CHAT_MAX_CONTEXT_CHARS
    parts = []
    used = 0
    included = 0
    for m in meetings:
        transcript = m.get("transcript")
        if not transcript:
            continue
        name = m.get("topic") or m.get("title") or "Без названия"
        date_val = m.get("start_time")
        date_str = date_val.strftime("%d.%m") if hasattr(date_val, "strftime") else str(date_val)[:10]
        block = (
            f"### Встреча: {name} ({date_str})\n"
            f"Транскрипт (с разбивкой по участникам):\n{transcript}"
        )
        if used + len(block) <= max_chars:
            parts.append(block)
            used += len(block)
            included += 1
        elif included == 0:
            parts.append(block[:max_chars])
            included += 1
            break
        else:
            break
    if included < len(meetings):
        logger.info(
            "week-summary: %d/%d meetings fit the %d-char budget",
            included, len(meetings), max_chars,
        )

    context = "\n\n---\n\n".join(parts)
    client = AsyncOpenAI(api_key=config.OPENAI_API_KEY)
    resp = await client.chat.completions.create(
        model=config.CHAT_MODEL,
        messages=[
            {"role": "system", "content": _WEEK_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Встречи за последние 7 дней (полные транскрипты):\n\n{context}\n\n"
                    "Составь короткую сводку по правилам выше."
                ),
            },
        ],
        max_tokens=600,
        temperature=0.3,
    )
    summary_text = resp.choices[0].message.content
    await models.upsert_week_summary_cache(
        user["user_id"], signature, summary_text, len(meetings)
    )
    return {"summary": summary_text, "count": len(meetings)}


@router.get("/upcoming")
async def upcoming_meetings(user: CurrentUser):
    """Pending/active meetings for the user's own "Мои встречи" calendar tab.
    Always user-scoped (even for admins — they see ALL upcoming via /admin/upcoming)."""
    meetings = await models.get_upcoming_meetings_for_user(user["user_id"], False)
    return {"meetings": meetings}


@router.get("/week")
async def meetings_this_week(user: CurrentUser):
    """Last 7 days of completed meetings with summaries (for Dashboard)."""
    meetings = await models.get_meetings_this_week(user["user_id"], user["is_admin"])
    return {"meetings": meetings}


@router.get("/tags")
async def list_known_tags(user: CurrentUser):
    """All tags ever used, most frequent first — for autocomplete and filtering."""
    return {"tags": await models.get_known_tags()}


@router.get("")
async def list_meetings(
    user: CurrentUser,
    limit: int = Query(default=20, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    q: str = Query(default="", max_length=120),
    start_from: datetime | None = None,
    start_to: datetime | None = None,
):
    """The caller's OWN meetings ("Мои встречи"). Admins see all meetings via the
    separate /api/admin/meetings page, not here."""
    meetings = await models.get_meetings_for_user(
        user["user_id"], limit=limit + 1, offset=offset,
        search=q.strip(), start_from=start_from, start_to=start_to,
    )
    return {"meetings": meetings[:limit], "has_more": len(meetings) > limit,
            "limit": limit, "offset": offset}


@router.get("/completed-dates")
async def completed_meeting_dates(
    user: CurrentUser, start_from: datetime, start_to: datetime,
):
    """Meeting timestamps in one calendar month, scoped to this user's access."""
    if (start_from.utcoffset() is None or start_to.utcoffset() is None
            or not start_from < start_to
            or start_to - start_from > timedelta(days=32)):
        raise HTTPException(400, "Invalid calendar date range")
    dates = await models.get_completed_meeting_starts_for_user(
        user["user_id"], start_from, start_to,
    )
    return {"dates": dates}


class ManualMeetingRequest(BaseModel):
    meeting_url: str = Field(min_length=20, max_length=300)
    title: str = Field(default="", max_length=120)


@router.post("/manual", status_code=202)
async def start_manual_meeting(body: ManualMeetingRequest, user: CurrentUser):
    if user.get("is_preview"):
        raise HTTPException(403, "В режиме просмотра нельзя запускать запись")
    from services.manual_meetings import (
        MeetingAlreadyInProgress, RecorderUnavailable, launch_manual_meeting,
    )
    try:
        meeting, existing = await launch_manual_meeting(
            body.meeting_url, body.title, user["user_id"],
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except MeetingAlreadyInProgress as exc:
        raise HTTPException(409, "Протоколлер уже записывает эту встречу") from exc
    except RecorderUnavailable as exc:
        raise HTTPException(503, "Протоколлер перезапускается; попробуйте позже") from exc
    return {"meeting_id": str(meeting["id"]), "status": meeting["status"], "existing": existing}


@router.get("/mattermost-recorder")
async def mattermost_recorder_status(user: CurrentUser):
    enabled = bool(config.MM_RECORDER_COMMANDS_ENABLED and config.MM_SERVER_URL
                   and (config.MM_RECORDER_TOKEN or config.MM_TOKEN))
    linked = await models.get_mm_recorder_link_by_user(user["user_id"]) if enabled else None
    bot_username = config.MM_RECORDER_BOT_USERNAME or None
    if enabled and not bot_username:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(
                    f"{config.MM_SERVER_URL.rstrip('/')}/api/v4/users/me",
                    headers={"Authorization": f"Bearer {config.MM_RECORDER_TOKEN or config.MM_TOKEN}"},
                )
                response.raise_for_status()
                bot_username = response.json().get("username")
        except (httpx.HTTPError, ValueError, KeyError):
            logger.warning("Mattermost recorder account lookup failed")
    return {"enabled": enabled, "linked": bool(linked), "bot_username": bot_username}


@router.post("/mattermost-recorder/link-code")
async def create_mattermost_recorder_link_code(user: CurrentUser):
    if user.get("is_preview"):
        raise HTTPException(403, "В режиме просмотра нельзя привязать Mattermost")
    if not (config.MM_RECORDER_COMMANDS_ENABLED and config.MM_SERVER_URL
            and (config.MM_RECORDER_TOKEN or config.MM_TOKEN)):
        raise HTTPException(503, "Команды Mattermost пока не включены")
    if await models.get_mm_recorder_link_by_user(user["user_id"]):
        raise HTTPException(409, "Mattermost уже привязан к вашей учётной записи")
    code = secrets.token_urlsafe(12)
    await models.save_mm_link_code(user["user_id"], hashlib.sha256(code.encode()).hexdigest())
    return {"code": code, "expires_minutes": 15}


@router.get("/{meeting_id}")
async def get_meeting(meeting_id: str, user: CurrentUser):
    meeting = await _get_accessible_meeting(meeting_id, user)
    participants = await models.get_participants(meeting_id)
    return {**meeting, "participants": participants}


class MeetingAccessRequest(BaseModel):
    user_ids: list[Annotated[StrictInt, Field(gt=0, le=9223372036854775807)]] = Field(min_length=1, max_length=100)


class PublishMeetingRequest(BaseModel):
    password: str = Field(min_length=4, max_length=256)
    expires_at: datetime | None = None


class MeetingVisibilityRequest(BaseModel):
    value: bool


async def _check_access_sharing(meeting_id: str, user: dict) -> dict:
    # Read-only preview sessions must never grant real meeting permissions.
    if user.get("is_preview"):
        raise HTTPException(403, "В режиме просмотра нельзя управлять доступом")
    meeting = await _get_accessible_meeting(meeting_id, user)
    if (not user.get("is_admin") and meeting["status"] != "done"
            and meeting.get("recorder_user_id") != user["user_id"]):
        raise HTTPException(403, "Управление доступом доступно после завершения встречи")
    return meeting


@router.get("/{meeting_id}/access")
async def meeting_access(meeting_id: UUID, user: CurrentUser):
    meeting = await _check_access_sharing(str(meeting_id), user)
    return {
        "users": await models.get_meeting_access_users(str(meeting_id)),
        "visible_to_all": bool(meeting.get("visible_to_all")),
    }


@router.post("/{meeting_id}/access")
async def grant_meeting_access(meeting_id: UUID, body: MeetingAccessRequest, user: CurrentUser):
    await _check_access_sharing(str(meeting_id), user)
    try:
        await models.grant_meeting_access_many(
            list(dict.fromkeys(body.user_ids)), str(meeting_id), user["user_id"],
        )
    except ValueError:
        raise HTTPException(400, "Один из выбранных пользователей не найден или отключён")
    return {"ok": True}


@router.post("/{meeting_id}/share")
async def publish_meeting(meeting_id: UUID, body: PublishMeetingRequest, user: CurrentUser):
    await _check_access_sharing(str(meeting_id), user)
    from services import share
    token = share.new_share_token()
    password_hash = await asyncio.to_thread(share.hash_password, body.password)
    await models.create_meeting_share(
        token, str(meeting_id), password_hash, user["user_id"], body.expires_at,
    )
    return {"token": token, "url": f"{config.BASE_URL}/share/{token}"}


@router.get("/{meeting_id}/shares")
async def meeting_share_links(meeting_id: UUID, user: CurrentUser):
    await _check_access_sharing(str(meeting_id), user)
    shares = await models.list_meeting_shares(str(meeting_id))
    return {"shares": [dict(s, url=f"{config.BASE_URL}/share/{s['token']}") for s in shares]}


@router.delete("/{meeting_id}/shares/{token}")
async def revoke_meeting_link(meeting_id: UUID, token: str, user: CurrentUser):
    await _check_access_sharing(str(meeting_id), user)
    link = await models.get_meeting_share(token)
    if not link or str(link["meeting_id"]) != str(meeting_id):
        raise HTTPException(404, "Share not found")
    await models.delete_meeting_share(token)
    return {"ok": True}


@router.post("/{meeting_id}/visible-to-all")
async def publish_to_all(meeting_id: UUID, body: MeetingVisibilityRequest, user: CurrentUser):
    await _check_access_sharing(str(meeting_id), user)
    await models.set_meeting_visible_to_all(str(meeting_id), body.value)
    return {"ok": True, "visible_to_all": body.value}


class TagsUpdate(BaseModel):
    tags: list[str]


@router.put("/{meeting_id}/tags")
async def update_meeting_tags(meeting_id: str, body: TagsUpdate, user: CurrentUser):
    """Manually edit a meeting's tags. Anyone with access to the meeting can edit."""
    from services.analyzer import normalize_tags
    await _get_accessible_meeting(meeting_id, user)  # enforces 403/404
    tags = normalize_tags(body.tags)
    await models.update_meeting_tags(meeting_id, tags)
    return {"tags": tags}


@router.get("/{meeting_id}/live-qa")
async def live_qa(meeting_id: str, user: CurrentUser):
    """Questions asked to the live in-meeting assistant for this meeting."""
    await _get_accessible_meeting(meeting_id, user)
    items = await models.get_live_qa(meeting_id)
    # Search diagnostics may contain excerpts from corporate meetings, chat and
    # email. They are intentionally available only through the admin endpoint.
    for item in items:
        item.pop("search_query", None)
        item.pop("source_details", None)
    return {"items": items}


@router.get("/{meeting_id}/protocol-recipients")
async def protocol_recipients(meeting_id: str, user: CurrentUser):
    """Default recipient list for sending the protocol — all calendar attendees
    (incl. external guests). Used to prefill the send dialog."""
    await _get_accessible_meeting(meeting_id, user)
    recipients = await models.get_meeting_attendee_emails(meeting_id)
    return {"recipients": recipients}


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class SendProtocolRequest(BaseModel):
    subject: str
    recipients: list[str]
    body_markdown: str


@router.post("/{meeting_id}/send-protocol")
async def send_protocol(meeting_id: str, body: SendProtocolRequest, user: CurrentUser):
    """E-mail the (edited) protocol to the given recipients from the current
    user's own mailbox via personal OAuth (gmail.send)."""
    from services import gmail_send
    from config import config

    if config.APP_ENV == "staging":
        raise HTTPException(403, "В staging отправка протоколов отключена")

    meeting = await _get_accessible_meeting(meeting_id, user)

    recipients = [r.strip().lower() for r in body.recipients if r.strip()]
    invalid = [r for r in recipients if not _EMAIL_RE.match(r)]
    if not recipients:
        raise HTTPException(400, "Не указаны получатели")
    if invalid:
        raise HTTPException(400, f"Некорректные адреса: {', '.join(invalid)}")
    if not body.body_markdown.strip():
        raise HTTPException(400, "Пустой текст протокола")

    token = await models.get_gmail_send_token(user["user_id"])
    if not token:
        # Frontend handles this by offering the "connect gmail.send" flow.
        raise HTTPException(409, "gmail_send_not_connected")

    result = await gmail_send.send_protocol_email(
        user_id=user["user_id"],
        token_row=token,
        sender=user["email"],
        recipients=recipients,
        subject=body.subject.strip() or f"Протокол встречи: {meeting.get('title') or ''}".strip(),
        body_markdown=body.body_markdown,
    )
    if not result.get("ok"):
        # 400 (not 5xx): a 5xx from the app can be replaced by Railway's edge with
        # a non-JSON gateway page, hiding the real reason. Keep it 4xx so the
        # actual Gmail error text reaches the user.
        raise HTTPException(400, f"Не удалось отправить письмо: {result.get('error', 'unknown')}")

    try:
        await models.set_protocol_sent(meeting_id)
    except Exception as e:
        # The mail already went out — don't fail the request over the UI badge.
        logger.warning("set_protocol_sent failed for %s: %s", meeting_id, e)
    return {"ok": True, "sent_to": len(recipients)}


@router.get("/{meeting_id}/transcript")
async def get_transcript(meeting_id: str, user: CurrentUser):
    meeting = await _get_accessible_meeting(meeting_id, user)
    if not meeting.get("transcript"):
        raise HTTPException(404, "Transcript not available yet")
    return {"transcript": meeting["transcript"]}


@router.get("/{meeting_id}/audio")
async def get_audio(meeting_id: str, request: Request, user: CurrentUser, download: int = 0):
    meeting = await _get_accessible_meeting(meeting_id, user)
    if not meeting.get("audio_path"):
        raise HTTPException(404, "Audio not available")

    full_path = os.path.join(config.AUDIO_DIR, meeting["audio_path"])
    if not os.path.exists(full_path):
        raise HTTPException(404, "Audio file not found on disk")

    # New recordings are MP3; legacy ones may still be WAV.
    ext = os.path.splitext(meeting["audio_path"])[1].lower() or ".mp3"
    media_type = "audio/mpeg" if ext == ".mp3" else "audio/wav"
    download_name = f"meeting-{meeting_id[:8]}{ext}"
    from utils.audio_range import audio_response

    return audio_response(
        full_path,
        media_type,
        request.headers.get("range"),
        download_name=download_name if download else None,
    )


# ── helpers ───────────────────────────────────────────────────────────────────

async def _get_accessible_meeting(meeting_id: str, user: dict) -> dict:
    """Get meeting, raise 403/404 if not accessible."""
    meeting = await models.get_meeting(meeting_id)
    if not meeting:
        raise HTTPException(404, "Meeting not found")

    if user["is_admin"]:
        return meeting

    # Check user has access
    user_id = user["user_id"]
    email = user["email"]

    if not await models.user_can_access_meeting(user_id, email, meeting_id):
        raise HTTPException(403, "Access denied")

    return meeting
