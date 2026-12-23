"""
Calendar sync service.
Polls Google Calendar for all users with tokens,
finds Telemost meetings, deduplicates by URL.
"""
import asyncio
import logging
import re
from datetime import datetime, timezone, timedelta
from typing import Any

from config import config
from database import models

logger = logging.getLogger(__name__)

_TELEMOST_RE = re.compile(r"https?://telemost\.yandex\.ru/[^\s\"'<>]+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text: str) -> str:
    """Remove HTML tags so regex doesn't capture href= or tag attributes."""
    return _HTML_TAG_RE.sub(" ", text)


def _extract_telemost_url(event: dict) -> str | None:
    # 1. conferenceData — cleanest source, no HTML
    for ep in event.get("conferenceData", {}).get("entryPoints", []):
        uri = ep.get("uri", "")
        if "telemost" in uri:
            return uri.rstrip(".,;)")

    # 2. location field (usually plain text)
    location = event.get("location", "") or ""
    m = _TELEMOST_RE.search(_strip_html(location))
    if m:
        return m.group(0).rstrip(".,;)")

    # 3. description (may be HTML — strip tags first)
    description = event.get("description", "") or ""
    # Also try extracting from href="..." before stripping
    href_match = re.search(r'href="(https?://telemost\.yandex\.ru/[^"]+)"', description)
    if href_match:
        return href_match.group(1).rstrip(".,;)")
    m = _TELEMOST_RE.search(_strip_html(description))
    if m:
        return m.group(0).rstrip(".,;)")

    return None


def _get_attendee_emails(event: dict) -> list[str]:
    emails: list[str] = []
    seen: set[str] = set()

    def add(email: str | None) -> None:
        e = (email or "").lower()
        if e and e not in seen:
            seen.add(e)
            emails.append(e)

    for att in event.get("attendees", []):
        if not att.get("resource", False):
            add(att.get("email"))
    # The organizer/creator count as participants too — so a solo event (no
    # invited guests) still belongs to its owner and shows in their "Мои встречи".
    # No leak: for events on a team/shared calendar the organizer is the colleague
    # who created them, not whoever records that calendar.
    add((event.get("organizer") or {}).get("email"))
    add((event.get("creator") or {}).get("email"))
    return emails


def _naive_expiry(dt) -> "datetime | None":
    """Strip timezone from expiry datetime — google-auth expects naive UTC."""
    if dt is None:
        return None
    if hasattr(dt, "tzinfo") and dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _fetch_events_sync(token_row: dict, calendar_ids: list[str], days: int = 7) -> tuple[list[dict[str, Any]], list[str]]:
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build

    creds = Credentials(
        token=token_row["access_token"],
        refresh_token=token_row.get("refresh_token"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=config.GOOGLE_CLIENT_ID,
        client_secret=config.GOOGLE_CLIENT_SECRET,
        expiry=_naive_expiry(token_row.get("token_expiry")),
    )
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        token_row["_refreshed"] = {
            "access_token": creds.token,
            "expiry": creds.expiry,
        }

    service = build("calendar", "v3", credentials=creds, cache_discovery=False)
    now = datetime.now(timezone.utc)
    # Look 30 min into the past so recurring meetings that started recently
    # are still captured (Google Calendar filters by start_time with singleEvents=True)
    time_min = now - timedelta(minutes=30)
    time_max = now + timedelta(days=days)

    events = []
    cancelled_ids: list[str] = []
    for cal_id in calendar_ids:
        try:
            result = service.events().list(
                calendarId=cal_id,
                timeMin=time_min.isoformat(),
                timeMax=time_max.isoformat(),
                singleEvents=True,
                orderBy="startTime",
                maxResults=50,
            ).execute()
        except Exception as e:
            logger.warning("Failed to fetch from calendar %s: %s", cal_id, e)
            continue

        for item in result.get("items", []):
            # Cancelled occurrences come back with status='cancelled' and often
            # without start/conference fields — collect their ids (to delete the
            # pending meeting) and skip them before touching other fields.
            if item.get("status") == "cancelled":
                cancelled_ids.append(item["id"])
                continue

            telemost_url = _extract_telemost_url(item)
            if not telemost_url:
                continue

            start_raw = item["start"].get("dateTime") or item["start"].get("date")
            try:
                start_dt = datetime.fromisoformat(start_raw)
                if start_dt.tzinfo is None:
                    start_dt = start_dt.replace(tzinfo=timezone.utc)
            except Exception:
                continue

            end_raw = item.get("end", {}).get("dateTime")
            try:
                end_dt = datetime.fromisoformat(end_raw) if end_raw else None
                if end_dt is not None and (end_dt.utcoffset() is None or end_dt <= start_dt):
                    end_dt = None
            except (TypeError, ValueError):
                end_dt = None

            events.append({
                "google_id": item["id"],
                "title": item.get("summary", "Встреча"),
                "start": start_dt,
                "end": end_dt,
                "url": telemost_url,
                "calendar_id": cal_id,
                "attendee_emails": _get_attendee_emails(item),
            })

    return events, cancelled_ids


def _fetch_calendar_list_sync(token_row: dict) -> list[dict]:
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build

    creds = Credentials(
        token=token_row["access_token"],
        refresh_token=token_row.get("refresh_token"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=config.GOOGLE_CLIENT_ID,
        client_secret=config.GOOGLE_CLIENT_SECRET,
        expiry=_naive_expiry(token_row.get("token_expiry")),
    )
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())

    service = build("calendar", "v3", credentials=creds, cache_discovery=False)
    result = service.calendarList().list(showHidden=False).execute()
    return [
        {
            "id": c["id"],
            "name": c.get("summary", c["id"]),
            "primary": c.get("primary", False),
        }
        for c in result.get("items", [])
        if not c.get("deleted") and c.get("accessRole") in ("owner", "writer", "reader")
    ]


def _create_test_event_sync(
    token_row: dict,
    calendar_id: str,
    meeting_url: str,
    title: str = "[E2E Test] Тестовая встреча",
    start_minutes_from_now: int = 3,
    duration_minutes: int = 10,
) -> str:
    """Create a Google Calendar event for E2E testing. Returns event ID."""
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build

    creds = Credentials(
        token=token_row["access_token"],
        refresh_token=token_row.get("refresh_token"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=config.GOOGLE_CLIENT_ID,
        client_secret=config.GOOGLE_CLIENT_SECRET,
        expiry=_naive_expiry(token_row.get("token_expiry")),
    )
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())

    service = build("calendar", "v3", credentials=creds, cache_discovery=False)

    start = datetime.now(timezone.utc) + timedelta(minutes=start_minutes_from_now)
    end = start + timedelta(minutes=duration_minutes)

    event = service.events().insert(
        calendarId=calendar_id,
        body={
            "summary": title,
            "description": f"Автоматический E2E тест системы записи.\n{meeting_url}",
            "location": meeting_url,
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": end.isoformat()},
        },
    ).execute()

    logger.info("Created test calendar event %s at %s", event["id"], start.isoformat())
    return event["id"]


def _delete_event_sync(token_row: dict, calendar_id: str, event_id: str) -> None:
    """Delete a Google Calendar event (cleanup after E2E test)."""
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build

    creds = Credentials(
        token=token_row["access_token"],
        refresh_token=token_row.get("refresh_token"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=config.GOOGLE_CLIENT_ID,
        client_secret=config.GOOGLE_CLIENT_SECRET,
        expiry=_naive_expiry(token_row.get("token_expiry")),
    )
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())

    service = build("calendar", "v3", credentials=creds, cache_discovery=False)
    service.events().delete(calendarId=calendar_id, eventId=event_id).execute()
    logger.info("Deleted test calendar event %s", event_id)


async def sync_user_calendars(user_id: int) -> None:
    """Sync calendar list for a user (for admin display)."""
    token_row = await models.get_google_token(user_id)
    if not token_row:
        return

    loop = asyncio.get_running_loop()
    calendars = await loop.run_in_executor(None, _fetch_calendar_list_sync, token_row)

    for cal in calendars:
        await models.upsert_calendar(user_id, cal["id"], cal["name"], cal["primary"])

    logger.info("Synced %d calendars for user %d", len(calendars), user_id)


async def sync_user_events(user_id: int) -> None:
    """Sync events for user's enabled calendars and create pending meetings."""
    token_row = await models.get_google_token(user_id)
    if not token_row:
        return

    # Get enabled calendars for this user
    user_cals = await models.get_calendars(owner_user_id=user_id)
    enabled_cal_ids = [c["google_calendar_id"] for c in user_cals if c["record_enabled"]]
    if not enabled_cal_ids:
        return

    loop = asyncio.get_running_loop()
    events, cancelled_ids = await loop.run_in_executor(
        None, _fetch_events_sync, token_row, enabled_cal_ids
    )

    # An admin may remove/disable a calendar while the Google request is in
    # flight. Do not recreate pending meetings from that stale response.
    current_cals = await models.get_calendars(owner_user_id=user_id)
    current_enabled_ids = {c["google_calendar_id"] for c in current_cals if c["record_enabled"]}
    if current_enabled_ids != set(enabled_cal_ids):
        logger.info("Calendar selection changed during sync for user %d; skip stale events", user_id)
        return

    # Refresh token if needed
    if token_row.get("_refreshed"):
        r = token_row["_refreshed"]
        await models.save_google_token(user_id, r["access_token"], None, r["expiry"])

    # Cancelled events → drop the still-pending meeting (and don't recreate it).
    # Guard: never delete an id that also came back as a live (confirmed) event —
    # a rescheduled occurrence keeps its id but stays 'confirmed', not 'cancelled'.
    live_ids = {ev["google_id"] for ev in events}
    for gid in set(cancelled_ids) - live_ids:
        if await models.delete_meeting_by_event_id(gid):
            logger.info("Deleted pending meeting for cancelled event %s", gid)

    for ev in events:
        # Upsert meeting (dedup by google_event_id — one row per occurrence)
        meeting = await models.upsert_meeting(
            meeting_url=ev["url"],
            title=ev["title"],
            start_time=ev["start"],
            google_event_id=ev["google_id"],
            scheduled_end=ev.get("end"),
        )
        # Link calendar event to meeting (with attendees)
        await models.link_calendar_event_to_meeting(
            google_event_id=ev["google_id"],
            user_id=user_id,
            meeting_id=str(meeting["id"]),
            calendar_id=ev["calendar_id"],
            attendee_emails=ev["attendee_emails"],
        )

    # Reconcile DELETED events (vanished from the calendar, not flagged
    # 'cancelled'): drop orphaned pending meetings this user's calendars no longer
    # have. Only runs when the fetch returned events (avoids mass-deletion on a
    # transient empty/failed fetch).
    removed = await models.reconcile_disappeared_events(user_id, list(live_ids))
    if removed:
        logger.info("Reconcile: removed %d pending meeting(s) gone from user %d's calendar", removed, user_id)

    logger.info("Synced %d events for user %d", len(events), user_id)


async def sync_all_users() -> None:
    """Sync events for all users with connected calendars."""
    users = await models.get_all_users_with_tokens()
    logger.info("Syncing calendars for %d users", len(users))
    for user in users:
        try:
            await sync_user_events(user["id"])
        except Exception as e:
            logger.error("Sync failed for user %d: %s", user["id"], e)


async def run_sync_loop() -> None:
    """Background loop: sync every 5 minutes."""
    while True:
        try:
            await sync_all_users()
        except Exception as e:
            logger.error("Sync loop error: %s", e)
        else:
            from services.monitor_state import completed
            completed("calendar_sync")
        await asyncio.sleep(300)  # 5 minutes
