"""All asyncpg queries for telemost-web."""
import json
import logging
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any

from database.connection import get_pool
from utils.encryption import encrypt, decrypt

logger = logging.getLogger(__name__)


# ── Users ─────────────────────────────────────────────────────────────────────

async def upsert_user(
    google_id: str,
    email: str,
    name: str,
    avatar_url: str | None,
    is_admin_default: bool = False,
) -> dict[str, Any]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO users (google_id, email, name, avatar_url, is_admin, last_login)
            VALUES ($1, $2, $3, $4, $5, NOW())
            ON CONFLICT (email) DO UPDATE
              SET google_id = EXCLUDED.google_id,
                  name = EXCLUDED.name,
                  avatar_url = EXCLUDED.avatar_url,
                  last_login = NOW()
            WHERE users.is_active = TRUE
              AND (users.google_id IS NULL OR users.google_id = EXCLUDED.google_id)
            RETURNING *
            """,
            google_id, email, name, avatar_url, is_admin_default,
        )
    # A different Google subject must never take over an existing email.
    # The same exact verified email may attach Google to a GitLab-first user.
    return dict(row) if row else None


async def get_user_by_id(user_id: int) -> dict[str, Any] | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM users WHERE id = $1", user_id)
    return dict(row) if row else None


async def get_user_by_email(email: str) -> dict[str, Any] | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM users WHERE email = $1", email.lower())
    return dict(row) if row else None


async def set_user_admin(user_id: int, is_admin: bool) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET is_admin = $1 WHERE id = $2", is_admin, user_id
        )


async def set_user_active(user_id: int, is_active: bool, actor_id: int) -> bool:
    """Change account access atomically; never lock out the acting/last admin."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Serialise competing block operations before taking a row lock.
            await conn.execute("SELECT pg_advisory_xact_lock(7081942)")
            row = await conn.fetchrow(
                "SELECT id, is_admin, is_active FROM users WHERE id = $1 FOR UPDATE",
                user_id,
            )
            if row is None:
                return False
            if not is_active and user_id == actor_id:
                raise ValueError("Cannot block your own account")
            if not is_active and row["is_admin"] and row["is_active"]:
                active_admins = await conn.fetchval(
                    "SELECT count(*) FROM users WHERE is_admin AND is_active"
                )
                if active_admins <= 1:
                    raise ValueError("Cannot block the last active administrator")
            await conn.execute(
                "UPDATE users SET is_active = $1 WHERE id = $2", is_active, user_id
            )
            if not is_active:
                await conn.execute("DELETE FROM sessions WHERE user_id = $1", user_id)
    return True


async def list_users(limit: int = 1000) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, email, name, avatar_url, is_admin, is_active, created_at, last_login "
            "FROM users ORDER BY created_at DESC LIMIT $1",
            limit,
        )
    return [dict(r) for r in rows]


# ── Sessions ──────────────────────────────────────────────────────────────────

async def create_session(user_id: int, ttl_days: int = 30) -> str:
    import secrets
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(days=ttl_days)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO sessions (id, user_id, expires_at) VALUES ($1, $2, $3)",
            token, user_id, expires_at,
        )
    return token


async def create_preview_session(user_id: int, ttl_hours: int = 1) -> str:
    """Short-lived session flagged as a preview (admin 'view as user'). The flag
    lets the public /auth/preview activator accept it while refusing real
    login sessions."""
    import secrets
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=ttl_hours)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO sessions (id, user_id, expires_at, is_preview) VALUES ($1, $2, $3, TRUE)",
            token, user_id, expires_at,
        )
    return token


async def get_session(token: str) -> dict[str, Any] | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT s.*, u.email, u.name, u.avatar_url, u.google_id,
                   u.is_admin, u.is_active
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.id = $1 AND s.expires_at > NOW()
            """,
            token,
        )
    if not row:
        return None
    session = dict(row)
    # A preview session always behaves as a regular (non-admin) user — that is the
    # whole point of "view as user", even when the underlying account is an admin.
    if session.get("is_preview"):
        session["is_admin"] = False
    return session


async def delete_session(token: str) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM sessions WHERE id = $1", token)


async def purge_expired_sessions() -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM sessions WHERE expires_at <= NOW()")


# ── Google tokens ──────────────────────────────────────────────────────────────

async def save_google_token(
    user_id: int,
    access_token: str,
    refresh_token: str | None,
    token_expiry: datetime | None,
    *,
    account_id: str | None = None,
    account_email: str | None = None,
) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO google_tokens
              (user_id, access_token, refresh_token, token_expiry,
               google_account_id, google_account_email, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, NOW())
            ON CONFLICT (user_id) DO UPDATE
              SET access_token = EXCLUDED.access_token,
                  refresh_token = COALESCE(EXCLUDED.refresh_token, google_tokens.refresh_token),
                  token_expiry = EXCLUDED.token_expiry,
                  google_account_id = COALESCE(EXCLUDED.google_account_id, google_tokens.google_account_id),
                  google_account_email = COALESCE(EXCLUDED.google_account_email, google_tokens.google_account_email),
                  updated_at = NOW()
            """,
            user_id,
            encrypt(access_token),
            encrypt(refresh_token) if refresh_token else None,
            token_expiry,
            account_id,
            account_email,
        )


async def get_google_token(user_id: int) -> dict[str, Any] | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM google_tokens WHERE user_id = $1", user_id
        )
    if not row:
        return None
    result = dict(row)
    result["access_token"] = decrypt(result["access_token"])
    if result.get("refresh_token"):
        result["refresh_token"] = decrypt(result["refresh_token"])
    return result


async def save_google_write_token(
    user_id: int,
    access_token: str,
    refresh_token: str | None,
    token_expiry: datetime | None,
) -> None:
    """Save a Google token with full calendar write scope (E2E test admin only)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO google_tokens
              (user_id, access_token, refresh_token, token_expiry, has_write_scope, updated_at)
            VALUES ($1, $2, $3, $4, TRUE, NOW())
            ON CONFLICT (user_id) DO UPDATE
              SET access_token    = EXCLUDED.access_token,
                  refresh_token   = COALESCE(EXCLUDED.refresh_token, google_tokens.refresh_token),
                  token_expiry    = EXCLUDED.token_expiry,
                  has_write_scope = TRUE,
                  updated_at      = NOW()
            """,
            user_id,
            encrypt(access_token),
            encrypt(refresh_token) if refresh_token else None,
            token_expiry,
        )


async def get_google_write_token(user_id: int) -> dict[str, Any] | None:
    """Return Google token only if it has calendar write scope (for E2E test creation)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM google_tokens WHERE user_id = $1 AND has_write_scope = TRUE",
            user_id,
        )
    if not row:
        return None
    result = dict(row)
    result["access_token"] = decrypt(result["access_token"])
    if result.get("refresh_token"):
        result["refresh_token"] = decrypt(result["refresh_token"])
    return result


async def save_gmail_send_token(
    user_id: int,
    access_token: str,
    refresh_token: str | None,
    token_expiry: datetime | None,
) -> None:
    """Save a personal OAuth token with the gmail.send scope (for sending
    protocols). Stored apart from google_tokens — see gmail_send_tokens."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO gmail_send_tokens
              (user_id, access_token, refresh_token, token_expiry, updated_at)
            VALUES ($1, $2, $3, $4, NOW())
            ON CONFLICT (user_id) DO UPDATE
              SET access_token  = EXCLUDED.access_token,
                  refresh_token = COALESCE(EXCLUDED.refresh_token, gmail_send_tokens.refresh_token),
                  token_expiry  = EXCLUDED.token_expiry,
                  updated_at    = NOW()
            """,
            user_id,
            encrypt(access_token),
            encrypt(refresh_token) if refresh_token else None,
            token_expiry,
        )


async def get_gmail_send_token(user_id: int) -> dict[str, Any] | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM gmail_send_tokens WHERE user_id = $1", user_id
        )
    if not row:
        return None
    result = dict(row)
    result["access_token"] = decrypt(result["access_token"])
    if result.get("refresh_token"):
        result["refresh_token"] = decrypt(result["refresh_token"])
    return result


async def get_any_admin_write_token() -> tuple[int, dict] | None:
    """Return (user_id, token) for any admin user who has calendar write scope."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT gt.*, u.id AS uid
            FROM google_tokens gt
            JOIN users u ON u.id = gt.user_id
            WHERE u.is_admin = TRUE AND gt.has_write_scope = TRUE AND u.is_active = TRUE
            LIMIT 1
            """
        )
    if not row:
        return None
    result = dict(row)
    uid = result.pop("uid")
    result["access_token"] = decrypt(result["access_token"])
    if result.get("refresh_token"):
        result["refresh_token"] = decrypt(result["refresh_token"])
    return uid, result


async def delete_google_token(user_id: int) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM google_tokens WHERE user_id = $1", user_id)


async def get_all_users_with_tokens() -> list[dict]:
    """Users who have connected Google Calendar."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT u.id, u.email, u.name, u.is_admin, gt.calendar_sync_enabled
            FROM users u
            JOIN google_tokens gt ON gt.user_id = u.id
            WHERE u.is_active = TRUE AND gt.calendar_sync_enabled = TRUE
            """
        )
    return [dict(r) for r in rows]


# ── Calendars ──────────────────────────────────────────────────────────────────

async def upsert_calendar(
    owner_user_id: int,
    google_calendar_id: str,
    name: str,
    is_primary: bool,
) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO calendars
              (owner_user_id, google_calendar_id, name, is_primary)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (owner_user_id, google_calendar_id) DO UPDATE
              SET name = EXCLUDED.name,
                  is_primary = EXCLUDED.is_primary
            """,
            owner_user_id, google_calendar_id, name, is_primary,
        )


async def get_calendars(owner_user_id: int | None = None, *, managed: bool = True) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        if owner_user_id:
            rows = await conn.fetch(
                "SELECT * FROM calendars WHERE owner_user_id = $1 AND is_managed = $2 ORDER BY is_primary DESC, name",
                owner_user_id, managed,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT c.*, u.email AS owner_email, u.name AS owner_name
                FROM calendars c
                JOIN users u ON u.id = c.owner_user_id
                WHERE u.google_id IS DISTINCT FROM '__preview__' AND c.is_managed = $1
                ORDER BY u.email, c.is_primary DESC, c.name
                """, managed
            )
    return [dict(r) for r in rows]


async def get_calendar_status(user_id: int) -> dict:
    """Return whether the user has connected Google Calendar and enabled any calendar."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        account = await conn.fetchrow(
            "SELECT google_account_email FROM google_tokens WHERE user_id = $1", user_id
        )
        has_enabled = await conn.fetchval(
            "SELECT 1 FROM calendars WHERE owner_user_id = $1 AND is_managed = TRUE AND record_enabled = TRUE", user_id
        )
        cal_count = await conn.fetchval(
            "SELECT COUNT(*) FROM calendars WHERE owner_user_id = $1 AND is_managed = TRUE", user_id
        ) or 0
    return {
        "connected": bool(account),
        "google_account_email": account["google_account_email"] if account else None,
        "has_enabled_calendar": bool(has_enabled),
        "calendar_count": int(cal_count),
    }


async def auto_enable_primary_calendar(user_id: int) -> bool:
    """
    Enable record_enabled on the user's primary calendar (or first calendar).
    Called automatically after a user connects their Google Calendar.
    Returns True if a calendar was enabled.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Enable primary first, fall back to first available
        row = await conn.fetchrow(
            """
            UPDATE calendars
               SET record_enabled = TRUE, is_managed = TRUE
             WHERE owner_user_id = $1
               AND id = (
                   SELECT id FROM calendars
                    WHERE owner_user_id = $1
                    ORDER BY is_primary DESC, id
                    LIMIT 1
               )
            RETURNING id, name, is_primary
            """,
            user_id,
        )
    return row is not None


async def set_calendar_record_enabled(calendar_id: int, enabled: bool) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE calendars SET record_enabled = $1 WHERE id = $2 AND is_managed = TRUE",
            enabled, calendar_id,
        )


async def set_own_calendar_record_enabled(user_id: int, calendar_id: int, enabled: bool) -> bool:
    """Let a user select only calendars discovered from their own OAuth account."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """UPDATE calendars
               SET is_managed = CASE WHEN $3 THEN TRUE ELSE is_managed END,
                   record_enabled = $3
               WHERE id = $2 AND owner_user_id = $1
               RETURNING id""",
            user_id, calendar_id, enabled,
        )
    return row is not None


async def set_calendar_managed(calendar_id: int, managed: bool) -> bool:
    """Only change Sifox tracking; never delete Google calendars or recordings."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """UPDATE calendars
               SET is_managed = $1, record_enabled = FALSE
               WHERE id = $2 AND is_managed IS DISTINCT FROM $1
               RETURNING id""",
            managed, calendar_id,
        )
    return row is not None


async def get_enabled_calendars() -> list[dict]:
    """All calendars with recording enabled (for sync worker)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT c.*, u.id AS user_id
            FROM calendars c
            JOIN users u ON u.id = c.owner_user_id
            WHERE c.is_managed = TRUE AND c.record_enabled = TRUE AND u.is_active = TRUE
            """
        )
    return [dict(r) for r in rows]


# ── Meetings ──────────────────────────────────────────────────────────────────

def _is_rescheduled_occurrence(
    status: str,
    old_start: datetime | None,
    start_time: datetime,
    *,
    now: datetime | None = None,
) -> bool:
    """Return whether a finished calendar occurrence moved to a new time.

    ``no_show`` is terminal for the old slot, but not for the calendar event:
    organizers commonly move a meeting after nobody joined the original slot.
    Treat it like other finished states so the new slot gets a fresh pending row.
    """
    current_time = now or datetime.now(timezone.utc)
    return (
        status in ("done", "error", "no_show")
        and old_start is not None
        and abs((start_time - old_start).total_seconds()) > 60
        and start_time >= current_time - timedelta(minutes=30)
    )


async def upsert_meeting(
    meeting_url: str,
    title: str,
    start_time: datetime,
    google_event_id: str | None = None,
    scheduled_end: datetime | None = None,
) -> dict[str, Any]:
    """Insert or update a meeting.

    Calendar meetings are deduplicated by ``google_event_id`` — each calendar
    occurrence (unique via singleEvents=True) gets its own row, so recurring
    meetings and permanent Telemost rooms reused across events never overwrite
    each other. Manual meetings (no calendar event) just insert a fresh row.

    Returns the meeting row.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        if not google_event_id:
            # Manual / non-calendar meeting: no dedup key, always a new row.
            row = await conn.fetchrow(
                """
                INSERT INTO meetings (meeting_url, title, start_time)
                VALUES ($1, $2, $3)
                RETURNING *
                """,
                meeting_url, title, start_time,
            )
            return dict(row)

        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT id, status, start_time FROM meetings "
                "WHERE google_event_id = $1 FOR UPDATE",
                google_event_id,
            )

            if existing is None:
                row = await conn.fetchrow(
                    """
                    INSERT INTO meetings (meeting_url, title, start_time, google_event_id, scheduled_end)
                    VALUES ($1, $2, $3, $4, $5)
                    RETURNING *
                    """,
                    meeting_url, title, start_time, google_event_id, scheduled_end,
                )
                return dict(row)

            old_start = existing["start_time"]
            # A finished occurrence (done/error) whose event was moved to a new,
            # still-recordable time is a genuine reschedule: keep the old recording
            # and split off a fresh pending occurrence so the bot records the new
            # time (and it shows up in the upcoming list).
            rescheduled = _is_rescheduled_occurrence(
                existing["status"], old_start, start_time,
            )

            if rescheduled:
                # Release the google_event_id from the archived recording (its
                # transcript/audio/summary stay intact; the partial unique index
                # allows NULL) so the new pending row can hold it.
                await conn.execute(
                    "UPDATE meetings SET google_event_id = NULL, updated_at = NOW() WHERE id = $1",
                    existing["id"],
                )
                row = await conn.fetchrow(
                    """
                    INSERT INTO meetings (meeting_url, title, start_time, google_event_id, scheduled_end)
                    VALUES ($1, $2, $3, $4, $5)
                    RETURNING *
                    """,
                    meeting_url, title, start_time, google_event_id, scheduled_end,
                )
                logger.info(
                    "Event %s rescheduled (%s → %s): archived recording %s, new occurrence %s",
                    google_event_id, old_start, start_time,
                    str(existing["id"])[:8], str(row["id"])[:8],
                )
                return dict(row)

            # Normal re-sync: update in place. Keep start_time fresh only while
            # still pending; otherwise freeze it so re-syncing the same occurrence
            # never disturbs an in-flight or finished recording.
            row = await conn.fetchrow(
                """
                UPDATE meetings
                   SET title = COALESCE($2, title),
                       meeting_url = CASE WHEN status = 'pending' THEN $1 ELSE meeting_url END,
                       scheduled_end = COALESCE($5, scheduled_end),
                       updated_at = NOW(),
                       start_time = CASE WHEN status = 'pending' THEN $3 ELSE start_time END
                 WHERE id = $4
                RETURNING *
                """,
                meeting_url, title, start_time, existing["id"], scheduled_end,
            )
            return dict(row)


async def create_manual_meeting(
    meeting_url: str, title: str, recorder_user_id: int,
) -> tuple[dict[str, Any] | None, bool]:
    """Create one immediate recording per room, atomically across API workers.

    Returns (meeting, already_exists). Another user's active or recent recording
    is never exposed to the requester.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", meeting_url)
            sibling = await conn.fetchrow(
                """SELECT id, recorder_user_id FROM meetings
                   WHERE rtrim(split_part(meeting_url, '?', 1), '/') = $1 AND (
                       status IN ('joining', 'recording')
                       OR (status = 'pending' AND start_time BETWEEN NOW() - INTERVAL '30 minutes'
                                                           AND NOW() + INTERVAL '15 minutes')
                       OR (status IN ('transcribing', 'analyzing', 'done')
                           AND start_time > NOW() - INTERVAL '15 minutes')
                   )
                   ORDER BY CASE
                              WHEN status IN ('joining', 'recording') THEN 0
                              WHEN status = 'pending' THEN 1
                              ELSE 2
                            END, created_at DESC LIMIT 1""",
                meeting_url,
            )
            if sibling:
                if sibling["recorder_user_id"] == recorder_user_id:
                    row = await conn.fetchrow("SELECT * FROM meetings WHERE id = $1", sibling["id"])
                    return dict(row), True
                return None, True
            row = await conn.fetchrow(
                """INSERT INTO meetings (meeting_url, title, start_time, recorder_user_id)
                   VALUES ($1, $2, NOW(), $3) RETURNING *""",
                meeting_url, title, recorder_user_id,
            )
            return dict(row), False


async def get_meeting_by_url(meeting_url: str) -> dict[str, Any] | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        # meeting_url is no longer unique (one Telemost room can back many
        # meetings), so return the most recently created match.
        row = await conn.fetchrow(
            """
            SELECT id, title, status, start_time FROM meetings
            WHERE meeting_url = $1
            ORDER BY created_at DESC
            LIMIT 1
            """,
            meeting_url,
        )
    return dict(row) if row else None


async def create_staging_recorder_e2e(room: str) -> tuple[dict | None, bool]:
    """Reuse an in-flight test, but never attach to a regular meeting."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Same room creation lock as the manual launch path.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", room)
            active = await conn.fetchrow("""
                SELECT id, status, staging_recorder_e2e
                FROM meetings
                WHERE rtrim(split_part(meeting_url, '?', 1), '/') = $1
                  AND (status IN ('joining', 'recording', 'uploading', 'transcribing', 'analyzing')
                       OR (status = 'pending' AND start_time BETWEEN NOW() - INTERVAL '30 minutes'
                                                               AND NOW() + INTERVAL '15 minutes'))
                ORDER BY staging_recorder_e2e ASC, created_at DESC
                LIMIT 1
            """, room)
            if active:
                return (dict(active) if active["staging_recorder_e2e"] else None), True
            row = await conn.fetchrow("""
                INSERT INTO meetings(meeting_url, title, start_time, scheduled_end, staging_recorder_e2e)
                VALUES ($1, '[E2E Test] Автопроверка записи', NOW(), NOW() + INTERVAL '13 minutes', TRUE)
                RETURNING id, status
            """, room)
            return dict(row), False


async def claim_meeting_for_recording(meeting_id: str, room_url: str) -> bool:
    """
    Atomically claim a pending meeting for recording.
    Returns True if successfully claimed, False if already taken.

    Refuses the claim if another meeting sharing the same Telemost URL is
    ALREADY JOINING OR RECORDING right now (a bot owns that room — regardless of schedule
    gap; covers back-to-back meetings on one permanent link where the first
    overran), OR was just recorded/processed within a 15-minute window (same-time
    duplicate events). Completed E2E tests are exempt from the time-window rule
    so the permanent test room can be rerun immediately; active recordings still
    block every caller. Prevents sending a second protocaller into an occupied room.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            """
            UPDATE meetings SET status = 'joining', updated_at = NOW(),
                join_attempts = join_attempts + 1, error_message = NULL
            WHERE id = $1 AND status = 'pending'
              AND meeting_url = $2 AND join_attempts < 2 AND NOT join_confirmed
              AND (join_attempts = 0 OR
                   NOW() < COALESCE(scheduled_end, start_time + interval '30 minutes'))
              AND (
                  (meetings.google_event_id IS NULL
                   AND NOT EXISTS (SELECT 1 FROM calendar_meeting_links l WHERE l.meeting_id = meetings.id))
                  OR EXISTS (
                      SELECT 1 FROM calendar_meeting_links l
                      JOIN calendars c ON c.owner_user_id = l.user_id
                                      AND c.google_calendar_id = l.calendar_id
                      WHERE l.meeting_id = meetings.id
                        AND c.is_managed = TRUE AND c.record_enabled = TRUE
                  )
              )
              AND NOT EXISTS (
                  SELECT 1 FROM meetings o
                  WHERE rtrim(split_part(o.meeting_url, '?', 1), '/') =
                        rtrim(split_part(meetings.meeting_url, '?', 1), '/')
                    AND o.id <> meetings.id
                    AND (
                        -- another bot is actively recording the SAME room right
                        -- now → never send a second protocaller, no matter the
                        -- schedule gap (covers back-to-back meetings on one link)
                        o.status IN ('joining', 'recording')
                        -- ...or a same-time sibling just recorded/processed it
                        OR (o.status IN ('transcribing', 'analyzing', 'done')
                            AND abs(extract(epoch FROM (o.start_time - meetings.start_time))) < 900)
                            AND NOT (
                                COALESCE(meetings.title, '') LIKE '[E2E Test]%'
                                AND COALESCE(o.title, '') LIKE '[E2E Test]%'
                            )
                    )
              )
            """,
            meeting_id, room_url,
        )
    return result == "UPDATE 1"


async def finish_join_failure(mid: str, reason: str, retry: bool) -> None:
    """CAS: never reset an admitted/recording meeting or an operator's decision."""
    pool = await get_pool()
    await pool.execute("""
        UPDATE meetings SET status = CASE
            WHEN $3 AND join_attempts = 1 AND NOT join_confirmed AND
                 NOW() < COALESCE(scheduled_end, start_time + interval '30 minutes')
            THEN 'pending' ELSE 'error' END,
            join_browser_started = CASE WHEN $3 THEN FALSE ELSE join_browser_started END,
            error_message = 'Подключение: ' || $2, updated_at = NOW()
        WHERE id = $1 AND status = 'joining'
    """, mid, reason, retry)


async def join_recovery_candidates() -> list:
    pool = await get_pool()
    # Expire a queued retry even if the calendar window closed between scheduler ticks.
    await pool.execute("""
        UPDATE meetings SET status='error', updated_at=NOW(),
            error_message=COALESCE(error_message,'Не удалось подключиться') || ' — время встречи истекло'
        WHERE status='pending' AND (join_attempts > 0 OR staging_recorder_e2e)
          AND NOW() >= COALESCE(scheduled_end, start_time + interval '30 minutes')
    """)
    return await pool.fetch("SELECT id, meeting_url FROM meetings WHERE status='joining' AND join_attempts > 0")


async def mark_duplicate_if_sibling_active(meeting_id: str) -> bool:
    """
    Mark a pending meeting as a duplicate (status='error') if another meeting
    with the same Telemost URL is already recording/processing/done within a
    15-minute window. Completed E2E pairs are exempt so a permanent test room
    can be rerun immediately; an actively recording sibling always wins. Keeps
    real duplicate calendar events from lingering as pending and later sending
    a lone protocaller into an already-finished meeting. Returns True if marked.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            """
            UPDATE meetings m
            SET status = 'error',
                error_message = 'Дубль звонка: запись для этой ссылки уже идёт или сделана',
                updated_at = NOW()
            WHERE m.id = $1 AND m.status = 'pending'
              AND EXISTS (
                  SELECT 1 FROM meetings o
                  WHERE rtrim(split_part(o.meeting_url, '?', 1), '/') =
                        rtrim(split_part(m.meeting_url, '?', 1), '/')
                    AND o.id <> m.id
                    AND (
                        o.status IN ('joining', 'recording')
                        OR (o.status IN ('transcribing', 'analyzing', 'done')
                            AND abs(extract(epoch FROM (o.start_time - m.start_time))) < 900)
                            AND NOT (
                                COALESCE(m.title, '') LIKE '[E2E Test]%'
                                AND COALESCE(o.title, '') LIKE '[E2E Test]%'
                            )
                    )
              )
            """,
            meeting_id,
        )
    return result == "UPDATE 1"


async def update_meeting_status(
    meeting_id: str,
    status: str,
    error_message: str | None = None,
) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE meetings
            SET status = $1,
                error_message = COALESCE($2, error_message),
                updated_at = NOW()
            WHERE id = $3
            """,
            status, error_message, meeting_id,
        )


async def save_meeting_audio(
    meeting_id: str, audio_path: str, audio_size: int
) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE meetings SET audio_path = $1, audio_size = $2, updated_at = NOW() WHERE id = $3",
            audio_path, audio_size, meeting_id,
        )


async def save_transcript(meeting_id: str, transcript: str) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE meetings SET transcript = $1, updated_at = NOW() WHERE id = $2",
            transcript, meeting_id,
        )


async def save_recording_end_diagnostic(
    meeting_id: str, reason: str, had_participants: bool,
) -> None:
    """Record why Telemost capture stopped, even if analysis later succeeds."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """UPDATE meetings
               SET recording_end_reason = $2,
                   recording_ended_at = NOW(),
                   recording_had_participants = $3
               WHERE id = $1""",
            meeting_id, reason, had_participants,
        )


async def get_monitor_meetings(limit: int = 250) -> list[dict]:
    """Small read-only snapshot of recent calendar-triggered Telemost meetings."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT m.id, m.title, m.start_time, m.end_time, m.status,
                      m.updated_at, m.recording_end_reason,
                      m.recording_ended_at, m.recording_had_participants,
                      (
                        (m.recorder_user_id IS NOT NULL AND m.google_event_id IS NULL
                         AND m.meeting_url LIKE 'https://telemost.yandex.ru/j/%')
                        OR EXISTS (
                          SELECT 1 FROM calendar_meeting_links l
                          JOIN calendars c ON c.owner_user_id = l.user_id
                                          AND c.google_calendar_id = l.calendar_id
                          JOIN users u ON u.id = c.owner_user_id
                          WHERE l.meeting_id = m.id
                            AND c.is_managed = TRUE AND c.record_enabled = TRUE
                            AND u.is_active = TRUE
                        )
                      ) AS record_eligible
               FROM meetings m
               WHERE (m.google_event_id IS NOT NULL
                      OR (m.recorder_user_id IS NOT NULL
                          AND m.meeting_url LIKE 'https://telemost.yandex.ru/j/%'))
                 AND m.start_time >= NOW() - INTERVAL '8 hours'
                 AND m.start_time <= NOW() + INTERVAL '1 hour'
               ORDER BY m.start_time DESC
               LIMIT $1""",
            limit,
        )
    return [dict(row) for row in rows]


async def enqueue_monitor_alert(alert_key: str, message: str) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO monitor_alerts (alert_key, message)
               VALUES ($1, $2) ON CONFLICT (alert_key) DO NOTHING""",
            alert_key, message,
        )


async def get_unsent_monitor_alerts(limit: int = 20) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT alert_key, message FROM monitor_alerts
               WHERE sent_at IS NULL AND created_at > NOW() - INTERVAL '6 hours'
               ORDER BY created_at ASC LIMIT $1""",
            limit,
        )
    return [dict(row) for row in rows]


async def mark_monitor_alert_sent(alert_key: str) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE monitor_alerts SET sent_at = NOW() WHERE alert_key = $1 AND sent_at IS NULL",
            alert_key,
        )


async def save_transcription_diagnostics(meeting_id: str, diagnostics: dict) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE meetings SET transcription_diagnostics = $1::jsonb, updated_at = NOW() WHERE id = $2",
            json.dumps(diagnostics, ensure_ascii=False), meeting_id,
        )


async def save_analysis(
    meeting_id: str,
    summary: str,
    tags: list[str],
    topic: str,
    meeting_type: str,
) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE meetings
            SET summary = $1, tags = $2, topic = $3, meeting_type = $4,
                status = 'done', updated_at = NOW()
            WHERE id = $5
            """,
            summary, tags, topic, meeting_type, meeting_id,
        )


async def update_meeting_tags(meeting_id: str, tags: list[str]) -> None:
    """Overwrite a meeting's tags (manual edit from the web UI)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE meetings SET tags = $2, updated_at = NOW() WHERE id = $1",
            meeting_id, tags,
        )


async def get_known_tags(limit: int = 200) -> list[str]:
    """Distinct tags ever used across meetings, most frequent first. Serves both
    the AI tagging step (reuse existing tags) and the web UI autocomplete/filter."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT tag, COUNT(*) AS cnt
            FROM meetings, unnest(tags) AS tag
            WHERE tags IS NOT NULL
            GROUP BY tag
            ORDER BY cnt DESC, tag ASC
            LIMIT $1
            """,
            limit,
        )
    return [r["tag"] for r in rows]


async def get_meeting(meeting_id: str) -> dict[str, Any] | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM meetings WHERE id = $1", meeting_id)
    return dict(row) if row else None


async def get_meeting_attendee_emails(meeting_id: str) -> list[str]:
    """All attendee e-mails from the calendar event(s) for this meeting —
    including external (non-sifox.com) guests. The most complete recipient set
    for sending the protocol."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT DISTINCT lower(email) AS email
            FROM calendar_meeting_links, LATERAL unnest(attendee_emails) AS email
            WHERE meeting_id = $1
            """,
            meeting_id,
        )
    return [r["email"] for r in rows if r["email"] and "@" in r["email"]]


async def set_protocol_sent(meeting_id: str) -> None:
    """Mark that the protocol was e-mailed to participants (for UI badge)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE meetings SET protocol_sent_at = NOW(), updated_at = NOW() WHERE id = $1",
            meeting_id,
        )


async def set_meeting_visible_to_all(meeting_id: str, value: bool) -> None:
    """Toggle whether a meeting shows in EVERY user's 'Мои встречи'."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE meetings SET visible_to_all = $1, updated_at = NOW() WHERE id = $2",
            value, meeting_id,
        )


async def create_meeting_share(
    token: str, meeting_id: str, password_hash: str,
    created_by: int | None, expires_at=None,
) -> None:
    """Create a public share link (password-protected) for a meeting."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO meeting_shares (token, meeting_id, password_hash, created_by, expires_at)
            VALUES ($1, $2, $3, $4, $5)
            """,
            token, meeting_id, password_hash, created_by, expires_at,
        )


async def get_meeting_share(token: str) -> dict | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM meeting_shares WHERE token = $1", token)
    return dict(row) if row else None


async def list_meeting_shares(meeting_id: str) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT token, created_at, expires_at FROM meeting_shares WHERE meeting_id = $1 ORDER BY created_at DESC",
            meeting_id,
        )
    return [dict(r) for r in rows]


async def delete_meeting_share(token: str) -> bool:
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute("DELETE FROM meeting_shares WHERE token = $1", token)
    return result.split()[-1] != "0"


async def get_meeting_full_access(meeting_id: str) -> bool:
    """Host opt-in flag: force FULL assistant data access on this meeting."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT assistant_full_access FROM meetings WHERE id = $1", meeting_id
        )
    return bool(row and row["assistant_full_access"])


async def get_meeting_public_info_enabled(meeting_id: str) -> bool:
    """Whether this meeting may send public-only questions to web search."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT assistant_public_info_enabled FROM meetings WHERE id = $1",
            meeting_id,
        )
    return bool(row and row["assistant_public_info_enabled"])


async def set_meeting_assistant_enabled(meeting_id: str, value: bool) -> bool:
    """Opt one pending meeting into/out of the globally gated live assistant.

    Keeping the status check in the UPDATE closes the race with the recording
    scheduler: once it claims the meeting, a late UI toggle cannot report a
    setting that the already-running recorder never read.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            """
            UPDATE meetings
               SET assistant_enabled = $1,
                   assistant_public_info_enabled = CASE
                       WHEN $1 THEN assistant_public_info_enabled
                       ELSE FALSE
                   END,
                   updated_at = NOW()
             WHERE id = $2 AND status = 'pending'
            """,
            value,
            meeting_id,
        )
    return result.split()[-1] != "0"


async def set_meeting_public_info_enabled(
    meeting_id: str,
    value: bool,
) -> bool:
    """Allow/deny public web answers for one not-yet-started meeting."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            """
            UPDATE meetings
               SET assistant_public_info_enabled = $1, updated_at = NOW()
             WHERE id = $2
               AND status = 'pending'
               AND ($1 = FALSE OR assistant_enabled = TRUE)
            """,
            value,
            meeting_id,
        )
    return result.split()[-1] != "0"


async def save_live_note(meeting_id: str, text: str) -> dict:
    """Persist an explicit dictated note and return its audit fields."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO live_notes (meeting_id, text)
            VALUES ($1, $2)
            RETURNING id, meeting_id, text, created_at
            """,
            meeting_id,
            text,
        )
    return dict(row)


async def get_live_notes(meeting_id: str) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, text, created_at
            FROM live_notes
            WHERE meeting_id = $1
            ORDER BY created_at ASC, id ASC
            """,
            meeting_id,
        )
    return [dict(row) for row in rows]


async def save_live_qa(
    meeting_id: str,
    question: str,
    answer: str | None,
    scope: str,
    sources: list[str],
    *,
    spoken: bool = False,
    latency_ms: int | None = None,
    error: str | None = None,
    search_query: str | None = None,
    source_details: list[dict] | None = None,
) -> None:
    """Audit log of a live in-meeting assistant Q&A."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO live_qa
              (meeting_id, question, answer, scope, sources, spoken, latency_ms,
               error, search_query, source_details)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb)
            """,
            meeting_id,
            question,
            answer,
            scope,
            sources,
            spoken,
            latency_ms,
            error,
            search_query,
            json.dumps(source_details or [], ensure_ascii=False),
        )


async def get_live_qa(meeting_id: str) -> list[dict]:
    """All assistant Q&A for a meeting, oldest first."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT question, answer, scope, sources, spoken, latency_ms, error, "
            "search_query, source_details, asked_at FROM live_qa "
            "WHERE meeting_id = $1 ORDER BY asked_at ASC",
            meeting_id,
        )
    items = []
    for row in rows:
        item = dict(row)
        details = item.get("source_details")
        if isinstance(details, str):
            try:
                details = json.loads(details)
            except json.JSONDecodeError:
                details = []
        item["source_details"] = details or []
        items.append(item)
    return items


async def mark_no_show(meeting_id: str) -> None:
    """Terminal status for a meeting nobody joined ('Не состоялась') — distinct
    from 'error' so it's not flagged as a failure."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE meetings SET status='no_show', error_message=NULL, updated_at=NOW() WHERE id=$1",
            meeting_id,
        )


async def delete_meeting_by_event_id(google_event_id: str) -> bool:
    """Delete a still-pending meeting whose calendar event was cancelled. Only
    touches 'pending' rows (an in-progress/finished recording is left alone).
    Cascades to calendar_meeting_links / meeting_participants. Returns True if a
    row was deleted."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM meetings WHERE google_event_id=$1 AND status='pending'",
            google_event_id,
        )
    return result.split()[-1] != "0"


async def reconcile_disappeared_events(user_id: int, live_event_ids: list[str]) -> int:
    """Remove pending meetings whose calendar event vanished (deleted, not just
    'cancelled'). Considers only events we WOULD have fetched: links of this user
    on still-enabled calendars, for meetings scheduled in the sync window
    [now-30m, now+7d]. Drops the user's stale link; deletes the meeting only if no
    calendar still references it (so a shared event on someone else's calendar is
    kept). Returns the number of meetings deleted. No-op if live_event_ids is empty
    (avoids mass-deletion on a transient empty/failed fetch)."""
    if not live_event_ids:
        return 0
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            gone = await conn.fetch(
                """
                SELECT cml.google_event_id, cml.meeting_id
                FROM calendar_meeting_links cml
                JOIN meetings m ON m.id = cml.meeting_id
                JOIN calendars c ON c.owner_user_id = cml.user_id
                                AND c.google_calendar_id = cml.calendar_id
                                AND c.record_enabled = TRUE
                WHERE cml.user_id = $1
                  AND m.status = 'pending'
                  AND m.start_time BETWEEN NOW() - interval '30 minutes' AND NOW() + interval '7 days'
                  AND NOT (cml.google_event_id = ANY($2::text[]))
                """,
                user_id, live_event_ids,
            )
            if not gone:
                return 0
            event_ids = [r["google_event_id"] for r in gone]
            meeting_ids = list({r["meeting_id"] for r in gone})
            # Drop this user's links for the vanished events.
            await conn.execute(
                "DELETE FROM calendar_meeting_links WHERE user_id = $1 AND google_event_id = ANY($2::text[])",
                user_id, event_ids,
            )
            # Delete the (still-pending) meetings that no calendar references anymore.
            result = await conn.execute(
                """
                DELETE FROM meetings m
                WHERE m.id = ANY($1::uuid[])
                  AND m.status = 'pending'
                  AND NOT EXISTS (SELECT 1 FROM calendar_meeting_links c WHERE c.meeting_id = m.id)
                """,
                meeting_ids,
            )
    return int(result.split()[-1])


_USER_DONE_MEETING_ACCESS = """
    EXISTS (
        SELECT 1 FROM meeting_participants mp
        WHERE mp.meeting_id = m.id AND mp.user_id = $1
    )
    OR EXISTS (
        SELECT 1 FROM calendar_meeting_links cml
        WHERE cml.meeting_id = m.id AND $2 = ANY(cml.attendee_emails)
    )
    OR EXISTS (
        SELECT 1 FROM meeting_access_grants g
        WHERE g.meeting_id = m.id AND g.user_id = $1
    )
    OR m.recorder_user_id = $1
    OR m.visible_to_all = TRUE
"""


async def get_meetings_for_user(
    user_id: int,
    limit: int = 50,
    offset: int = 0,
    search: str = "",
    start_from: datetime | None = None,
    start_to: datetime | None = None,
) -> list[dict]:
    """
    Return meetings where:
    - user is in meeting_participants (matched by user_id), OR
    - user was a calendar attendee (calendar_meeting_links.attendee_emails contains their email), OR
    - admin access grant exists
    """
    pool = await get_pool()
    user = await get_user_by_id(user_id)
    if not user:
        return []
    email = user["email"]
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT DISTINCT m.id, m.title, m.start_time, m.end_time,
                   m.status, m.summary, m.tags, m.topic, m.meeting_type,
                   m.audio_path, m.audio_size, m.created_at
            FROM meetings m
            WHERE m.status = 'done'
              AND ({_USER_DONE_MEETING_ACCESS})
              AND ($5::text = '' OR
                   strpos(lower(coalesce(m.title, '')), lower($5)) > 0 OR
                   strpos(lower(coalesce(m.topic, '')), lower($5)) > 0 OR
                   strpos(lower(coalesce(m.summary, '')), lower($5)) > 0 OR
                   strpos(lower(coalesce(m.transcript, '')), lower($5)) > 0 OR
                   strpos(lower(coalesce(array_to_string(m.tags, ' '), '')), lower($5)) > 0)
              AND ($6::timestamptz IS NULL OR m.start_time >= $6)
              AND ($7::timestamptz IS NULL OR m.start_time < $7)
            ORDER BY m.start_time DESC NULLS LAST, m.id DESC
            LIMIT $3 OFFSET $4
            """,
            user_id, email, limit, offset, search, start_from, start_to,
        )
    return [dict(r) for r in rows]


async def get_mcp_meeting(user_id: int, email: str, meeting_id: uuid.UUID,
                          *, protocol: bool, offset: int, size: int, query: str):
    """Read only a bounded slice under the ordinary completed-meeting ACL."""
    pool = await get_pool()
    return await pool.fetchrow(
        f"""
        WITH permitted AS (
            SELECT m.id, m.title, m.start_time,
                   CASE WHEN $4::boolean THEN m.summary ELSE m.transcript END AS body
            FROM meetings m
            WHERE m.id = $3 AND m.status = 'done' AND ({_USER_DONE_MEETING_ACCESS})
        ), located AS (
            SELECT *, CASE WHEN $6::text = '' THEN 1 ELSE
                strpos(lower(substr(body, $5::int + 1)), lower($6)) END AS pos
            FROM permitted
        ), excerpt AS (
            SELECT *, $5 + greatest(0, pos - 1 - least(120, $7::int - length($6))) AS first_char
            FROM located
        )
        SELECT id, title, start_time, first_char,
               CASE WHEN pos > 0 THEN substr(body, first_char + 1, $7::int + 1) END AS fragment
        FROM excerpt
        """, user_id, email, meeting_id, protocol, offset, query, size,
    )


async def get_completed_meeting_starts_for_user(
    user_id: int, start_from: datetime, start_to: datetime,
) -> list[datetime]:
    """Dates for calendar markers, under the same access rules as the list."""
    user = await get_user_by_id(user_id)
    if not user:
        return []
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT m.start_time FROM meetings m
            WHERE m.status = 'done'
              AND m.start_time >= $3 AND m.start_time < $4
              AND ({_USER_DONE_MEETING_ACCESS})
            """,
            user_id, user["email"], start_from, start_to,
        )
    return [r["start_time"] for r in rows]


async def user_can_access_meeting(user_id: int, email: str, meeting_id: str) -> bool:
    """Invited attendees may open the scheduled card as well as the final result."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        return bool(await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM meetings m
                WHERE m.id = $3
                  AND (m.recorder_user_id = $1 OR (
                    (m.status IN ('pending', 'joining', 'recording', 'transcribing', 'analyzing', 'done')
                     OR (m.status = 'error' AND m.join_attempts > 0
                         AND m.error_message LIKE 'Подключение: %')) AND (
                    EXISTS (
                        SELECT 1 FROM meeting_participants mp
                        WHERE mp.meeting_id = m.id AND mp.user_id = $1
                    )
                    OR EXISTS (
                        SELECT 1 FROM calendar_meeting_links cml
                        WHERE cml.meeting_id = m.id AND $2 = ANY(cml.attendee_emails)
                    )
                    OR EXISTS (
                        SELECT 1 FROM meeting_access_grants g
                        WHERE g.meeting_id = m.id AND g.user_id = $1
                    )
                    OR (m.status = 'done' AND m.visible_to_all = TRUE)
                    )
                  ))
            )
            """,
            user_id, email, meeting_id,
        ))


async def create_upload_meeting(
    source_url: str, title: str, start_time: datetime, recorder_user_id: int, status: str,
) -> str:
    pool = await get_pool()
    return str(await pool.fetchval(
        """
        INSERT INTO meetings (meeting_url, title, start_time, recorder_user_id, status)
        VALUES ($1, $2, $3, $4, $5)
        RETURNING id
        """,
        source_url, title, start_time, recorder_user_id, status,
    ))


async def touch_upload(meeting_id: str) -> bool:
    """Mark an unfinished upload as still receiving data; False if it was cancelled."""
    pool = await get_pool()
    return bool(await pool.fetchval(
        "UPDATE meetings SET updated_at = NOW() WHERE id = $1 RETURNING TRUE",
        meeting_id,
    ))


async def get_idle_upload_ids(user_id: int, source_url: str, idle_minutes: int) -> list[str]:
    """The user's own unfinished uploads that stopped receiving data."""
    pool = await get_pool()
    rows = await pool.fetch(
        """
        SELECT id FROM meetings
        WHERE recorder_user_id = $1 AND meeting_url = $2 AND status = 'uploading'
          AND updated_at < NOW() - ($3 * interval '1 minute')
        """,
        user_id, source_url, idle_minutes,
    )
    return [str(row["id"]) for row in rows]


async def delete_unfinished_upload(meeting_id: str, user_id: int) -> bool:
    pool = await get_pool()
    return bool(await pool.fetchval(
        """
        DELETE FROM meetings
        WHERE id = $1 AND recorder_user_id = $2 AND status = 'uploading'
        RETURNING TRUE
        """,
        meeting_id, user_id,
    ))


async def set_meeting_audio_size(meeting_id: str, audio_size: int) -> None:
    pool = await get_pool()
    await pool.execute(
        "UPDATE meetings SET audio_size = $2, updated_at = NOW() WHERE id = $1",
        meeting_id, audio_size,
    )


async def get_recent_uploads(user_id: int, source_url: str) -> list[dict]:
    """The user's own uploads still being processed or recently failed."""
    pool = await get_pool()
    rows = await pool.fetch(
        """
        SELECT id, title, status FROM meetings
        WHERE recorder_user_id = $1 AND meeting_url = $2
          AND (status IN ('transcribing', 'analyzing')
               OR (status IN ('error', 'no_show') AND updated_at > NOW() - interval '3 days'))
        ORDER BY created_at DESC
        LIMIT 20
        """,
        user_id, source_url,
    )
    return [dict(row) for row in rows]


async def count_active_upload_jobs(user_id: int) -> int:
    """Uploads currently receiving data or waiting in the processing pipeline."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        return int(await conn.fetchval(
            """
            SELECT count(*)
            FROM meetings
            WHERE recorder_user_id = $1
              AND status IN ('uploading', 'transcribing', 'analyzing')
            """,
            user_id,
        ))


async def count_all_active_upload_jobs() -> int:
    pool = await get_pool()
    async with pool.acquire() as conn:
        return int(await conn.fetchval(
            """
            SELECT count(*)
            FROM meetings
            WHERE recorder_user_id IS NOT NULL
              AND status IN ('uploading', 'transcribing', 'analyzing')
            """
        ))


async def get_user_uploaded_audio_bytes(user_id: int) -> int:
    pool = await get_pool()
    async with pool.acquire() as conn:
        return int(await conn.fetchval(
            """
            SELECT COALESCE(sum(audio_size), 0)
            FROM meetings
            WHERE recorder_user_id = $1
              AND status <> 'no_show'  -- their files are deleted
            """,
            user_id,
        ))


async def get_all_meetings(
    limit: int = 100,
    offset: int = 0,
    search: str = "",
    start_from: datetime | None = None,
    start_to: datetime | None = None,
    completed_only: bool = False,
) -> list[dict]:
    """Admin: all meetings."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, title, start_time, end_time, status, summary, tags, topic,
                   meeting_type, audio_path, audio_size, error_message, created_at,
                   char_length(transcript) AS transcript_length,
                   transcription_diagnostics
            FROM meetings m
            WHERE ($6::boolean = FALSE OR m.status IN ('done', 'error', 'no_show'))
              AND ($3::text = '' OR
                   strpos(lower(coalesce(m.title, '')), lower($3)) > 0 OR
                   strpos(lower(coalesce(m.topic, '')), lower($3)) > 0 OR
                   strpos(lower(coalesce(m.summary, '')), lower($3)) > 0 OR
                   strpos(lower(coalesce(m.transcript, '')), lower($3)) > 0 OR
                   strpos(lower(coalesce(array_to_string(m.tags, ' '), '')), lower($3)) > 0)
              AND ($4::timestamptz IS NULL OR m.start_time >= $4)
              AND ($5::timestamptz IS NULL OR m.start_time < $5)
            ORDER BY m.start_time DESC NULLS LAST, m.id DESC
            LIMIT $1 OFFSET $2
            """,
            limit, offset, search, start_from, start_to, completed_only,
        )
    return [dict(r) for r in rows]


async def get_all_completed_meeting_starts(
    start_from: datetime, start_to: datetime,
) -> list[datetime]:
    """Admin calendar markers include completed, errored and no-show meetings."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT start_time FROM meetings
            WHERE status IN ('done', 'error', 'no_show')
              AND start_time >= $1 AND start_time < $2
            """,
            start_from, start_to,
        )
    return [r["start_time"] for r in rows]


async def get_recent_meetings_with_transcripts(
    days: int = 90,
    limit: int = 1000,
) -> list[dict]:
    """Admin global chat: completed meetings within the last `days` that have a
    transcript, newest first. Returns the FULL transcript text (not truncated)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, title, topic, start_time, end_time, transcript, tags
            FROM meetings
            WHERE status = 'done'
              AND transcript IS NOT NULL
              AND start_time >= NOW() - make_interval(days => $1::int)
            ORDER BY start_time DESC
            LIMIT $2
            """,
            days, limit,
        )
    return [dict(r) for r in rows]


async def search_meeting_transcripts(
    query_text: str,
    date_from=None,
    date_to=None,
    limit: int = 30,
    priority_query: str | None = None,
) -> list[dict]:
    """FTS-ranked completed meetings for a live-assistant question.

    Retrieval happens in PostgreSQL so the service no longer transfers hundreds
    of full transcripts into Python for every spoken question.
    """
    args = [query_text, priority_query or ""]
    extra = ["m.status = 'done'", "m.transcript IS NOT NULL"]

    def add(expr: str, value) -> None:
        args.append(value)
        extra.append(expr.format(len(args)))

    if date_from:
        add("m.start_time >= ${}", date_from)
    if date_to:
        add("m.start_time <= ${}", date_to)
    args.append(limit)
    limit_arg = len(args)
    where = " AND ".join(extra)
    sql = f"""
        WITH q AS (
            SELECT replace(
                websearch_to_tsquery('russian', $1)::text,
                '&',
                '|'
            )::tsquery AS tq
        ),
        priority AS (
            SELECT websearch_to_tsquery('russian', $2) AS tq
        )
        SELECT m.id, m.title, m.topic, m.start_time, m.end_time, m.transcript,
               m.tags,
               ts_rank(
                   to_tsvector(
                       'russian',
                       coalesce(m.title, '') || ' ' ||
                       coalesce(m.topic, '') || ' ' ||
                       coalesce(m.transcript, '')
                   ),
                   q.tq
               ) AS rank,
               CASE
                   WHEN numnode(priority.tq) > 0
                    AND priority.tq @@ to_tsvector(
                        'russian',
                        coalesce(m.title, '') || ' ' ||
                        coalesce(m.topic, '') || ' ' ||
                        coalesce(m.transcript, '')
                    )
                   THEN 1 ELSE 0
               END AS priority_match
        FROM meetings m, q, priority
        WHERE {where}
          AND q.tq @@ to_tsvector(
              'russian',
              coalesce(m.title, '') || ' ' ||
              coalesce(m.topic, '') || ' ' ||
              coalesce(m.transcript, '')
          )
        ORDER BY priority_match DESC, rank DESC, m.start_time DESC
        LIMIT ${limit_arg}
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *args)
    return [dict(row) for row in rows]


async def get_recent_meetings_with_transcripts_for_user(
    user_id: int,
    days: int = 90,
    limit: int = 1000,
) -> list[dict]:
    """Non-admin global chat: same as above but restricted to meetings the user
    can access (participant / calendar attendee / explicit grant)."""
    pool = await get_pool()
    user = await get_user_by_id(user_id)
    if not user:
        return []
    email = user["email"]
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT DISTINCT m.id, m.title, m.topic, m.start_time, m.end_time, m.transcript, m.tags
            FROM meetings m
            WHERE m.status = 'done'
              AND m.transcript IS NOT NULL
              AND m.start_time >= NOW() - make_interval(days => $3::int)
              AND (
                EXISTS (
                    SELECT 1 FROM meeting_participants mp
                    WHERE mp.meeting_id = m.id AND mp.user_id = $1
                )
                OR EXISTS (
                    SELECT 1 FROM calendar_meeting_links cml
                    WHERE cml.meeting_id = m.id AND $2 = ANY(cml.attendee_emails)
                )
                OR EXISTS (
                    SELECT 1 FROM meeting_access_grants g
                    WHERE g.meeting_id = m.id AND g.user_id = $1
                )
                OR m.visible_to_all = TRUE
              )
            ORDER BY m.start_time DESC
            LIMIT $4
            """,
            user_id, email, days, limit,
        )
    return [dict(r) for r in rows]


async def get_pending_meetings_to_start(within_minutes: int = 2) -> list[dict]:
    """Meetings that should start recording soon."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT m.* FROM meetings m
            WHERE m.status = 'pending'
              AND m.start_time <= NOW() + ($1 * interval '1 minute')
              AND (m.start_time >= NOW() - interval '30 minutes' OR
                   (m.join_attempts = 1 AND m.scheduled_end > NOW()))
              AND (NOT m.staging_recorder_e2e OR m.scheduled_end > NOW())
              AND (
                  (m.google_event_id IS NULL
                   AND NOT EXISTS (SELECT 1 FROM calendar_meeting_links l WHERE l.meeting_id = m.id))
                  OR EXISTS (
                      SELECT 1 FROM calendar_meeting_links l
                      JOIN calendars c ON c.owner_user_id = l.user_id
                                      AND c.google_calendar_id = l.calendar_id
                      WHERE l.meeting_id = m.id
                        AND c.is_managed = TRUE AND c.record_enabled = TRUE
                  )
              )
            ORDER BY m.start_time
            """,
            within_minutes,
        )
    return [dict(r) for r in rows]


async def reset_stuck_meetings() -> int:
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            """
            UPDATE meetings
            SET status = 'error',
                error_message = 'Прервано из-за перезапуска сервиса',
                updated_at = NOW()
            WHERE status IN ('joining', 'recording', 'transcribing', 'analyzing')
            """
        )
    return int(result.split()[-1])


# ── Participants ───────────────────────────────────────────────────────────────

async def upsert_participant(
    meeting_id: str, name: str, email: str | None = None
) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Try to resolve user_id by email
        user_id = None
        if email:
            row = await conn.fetchrow(
                "SELECT id FROM users WHERE email = $1", email.lower()
            )
            if row:
                user_id = row["id"]
        await conn.execute(
            """
            INSERT INTO meeting_participants (meeting_id, name, email, user_id)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (meeting_id, name) DO UPDATE
              SET email = COALESCE(EXCLUDED.email, meeting_participants.email),
                  user_id = COALESCE(EXCLUDED.user_id, meeting_participants.user_id)
            """,
            meeting_id, name, email, user_id,
        )


async def resolve_participants_by_email(meeting_id: str) -> None:
    """Try to match participant names to users by email after recording."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE meeting_participants mp
            SET user_id = u.id, email = u.email
            FROM users u
            WHERE mp.meeting_id = $1
              AND mp.user_id IS NULL
              AND mp.email IS NOT NULL
              AND lower(mp.email) = u.email
            """,
            meeting_id,
        )


async def get_participants(meeting_id: str) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT name, email, user_id FROM meeting_participants WHERE meeting_id = $1",
            meeting_id,
        )
    return [dict(r) for r in rows]


# ── Calendar meeting links ────────────────────────────────────────────────────

async def link_calendar_event_to_meeting(
    google_event_id: str,
    user_id: int,
    meeting_id: str,
    calendar_id: str,
    attendee_emails: list[str],
) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO calendar_meeting_links
              (google_event_id, user_id, meeting_id, calendar_id, attendee_emails)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (google_event_id, user_id) DO UPDATE
              SET attendee_emails = EXCLUDED.attendee_emails,
                  meeting_id = EXCLUDED.meeting_id,
                  calendar_id = EXCLUDED.calendar_id
            """,
            google_event_id, user_id, meeting_id, calendar_id, attendee_emails,
        )

async def get_calendar_link_for_meeting(meeting_id: str) -> dict[str, Any] | None:
    """Return the Calendar event linked to a meeting, if any."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT google_event_id, calendar_id, user_id
            FROM calendar_meeting_links
            WHERE meeting_id = $1
            ORDER BY created_at
            LIMIT 1
            """,
            meeting_id,
        )
    return dict(row) if row else None


async def link_auth_identity(user_id: int, provider: str, subject: str) -> bool:
    """Link an external identity once, never reassigning it to another user.

    The two unique constraints also prevent a user from silently replacing an
    already-linked identity. Both checks remain safe under concurrent callbacks.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO auth_identities (provider, subject, user_id)
                VALUES ($1, $2, $3)
                ON CONFLICT DO NOTHING
                """,
                provider, subject, user_id,
            )
            row = await conn.fetchrow(
                """
                SELECT subject, user_id FROM auth_identities
                WHERE provider = $1 AND (subject = $2 OR user_id = $3)
                """,
                provider, subject, user_id,
            )
    return bool(row and row["subject"] == subject and row["user_id"] == user_id)


async def get_user_by_auth_identity(provider: str, subject: str) -> dict[str, Any] | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT u.* FROM auth_identities i
            JOIN users u ON u.id = i.user_id
            WHERE i.provider = $1 AND i.subject = $2
            """,
            provider, subject,
        )
    return dict(row) if row else None


async def get_or_create_gitlab_pilot_user(
    *, subject: str, email: str, name: str, avatar_url: str | None,
    is_admin_default: bool,
) -> dict[str, Any] | None:
    """Atomically enroll a verified GitLab identity or pinned staging pilot.

    Reuse an existing user with the exact email, so their meetings
    and permissions remain intact. Never relink a different GitLab subject or
    reactivate a disabled account.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            user = await conn.fetchrow(
                """
                INSERT INTO users (email, name, avatar_url, is_admin, last_login)
                VALUES ($1, $2, $3, $4, NOW())
                ON CONFLICT (email) DO UPDATE SET last_login = NOW()
                WHERE users.is_active = TRUE
                RETURNING *
                """,
                email, name, avatar_url, is_admin_default,
            )
            if not user:
                return None
            await conn.execute(
                """
                INSERT INTO auth_identities (provider, subject, user_id)
                VALUES ('gitlab', $1, $2)
                ON CONFLICT DO NOTHING
                """,
                subject, user["id"],
            )
            identity = await conn.fetchrow(
                """
                SELECT subject, user_id FROM auth_identities
                WHERE provider = 'gitlab' AND (subject = $1 OR user_id = $2)
                """,
                subject, user["id"],
            )
            if not identity or identity["subject"] != subject or identity["user_id"] != user["id"]:
                return None
    return dict(user)


async def has_auth_identity(user_id: int, provider: str) -> bool:
    pool = await get_pool()
    async with pool.acquire() as conn:
        return bool(await conn.fetchval(
            "SELECT 1 FROM auth_identities WHERE user_id = $1 AND provider = $2",
            user_id, provider,
        ))


# ── Chat ──────────────────────────────────────────────────────────────────────

async def save_chat_message(
    user_id: int,
    role: str,
    content: str,
    meeting_id: str | None = None,
) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO chat_messages (user_id, meeting_id, role, content)
            VALUES ($1, $2, $3, $4)
            """,
            user_id, meeting_id, role, content,
        )


async def get_chat_history(
    user_id: int,
    meeting_id: str | None = None,
    limit: int = 20,
) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        if meeting_id:
            rows = await conn.fetch(
                """
                SELECT role, content, created_at FROM chat_messages
                WHERE user_id = $1 AND meeting_id = $2
                ORDER BY created_at DESC LIMIT $3
                """,
                user_id, meeting_id, limit,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT role, content, created_at FROM chat_messages
                WHERE user_id = $1 AND meeting_id IS NULL
                ORDER BY created_at DESC LIMIT $2
                """,
                user_id, limit,
            )
    return [dict(r) for r in reversed(rows)]


# ── Access grants ─────────────────────────────────────────────────────────────

async def get_meeting_access_users(meeting_id: str) -> list[dict]:
    """Minimal colleague directory plus effective and explicit meeting access."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT u.id, u.name, u.email, u.is_active,
                   g.user_id IS NOT NULL AS explicit_grant,
                   (u.is_active AND (u.is_admin OR m.recorder_user_id = u.id
                       OR (m.status IN ('pending', 'joining', 'recording', 'transcribing', 'analyzing', 'done') AND (
                       (m.status = 'done' AND m.visible_to_all)
                       OR g.user_id IS NOT NULL
                       OR EXISTS (SELECT 1 FROM meeting_participants mp
                                  WHERE mp.meeting_id = m.id AND mp.user_id = u.id)
                       OR EXISTS (SELECT 1 FROM calendar_meeting_links cml
                                  WHERE cml.meeting_id = m.id
                                    AND u.email = ANY(cml.attendee_emails))
                   )))) IS TRUE AS has_access
            FROM users u
            CROSS JOIN meetings m
            LEFT JOIN meeting_access_grants g ON g.meeting_id = m.id AND g.user_id = u.id
            WHERE m.id = $1 AND (u.is_active OR g.user_id IS NOT NULL)
            ORDER BY lower(COALESCE(NULLIF(u.name, ''), u.email)), u.id
            """,
            meeting_id,
        )
    return [dict(row) for row in rows]


async def grant_meeting_access_many(user_ids: list[int], meeting_id: str, granted_by: int) -> None:
    """Validate the entire batch and insert atomically; retries are idempotent."""
    ids = sorted(set(user_ids))
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                "SELECT id FROM users WHERE id = ANY($1::bigint[]) AND is_active ORDER BY id FOR SHARE",
                ids,
            )
            if len(rows) != len(ids):
                raise ValueError("Unknown or inactive recipient")
            await conn.execute(
                """
                INSERT INTO meeting_access_grants (user_id, meeting_id, granted_by)
                SELECT id, $2::uuid, $3::bigint FROM unnest($1::bigint[]) AS recipient(id)
                ON CONFLICT (user_id, meeting_id) DO NOTHING
                """,
                ids, meeting_id, granted_by if granted_by > 0 else None,
            )


async def grant_meeting_access(
    user_id: int, meeting_id: str, granted_by: int
) -> None:
    # granted_by=0 means system/API-key — store as NULL to avoid FK violation
    granted_by_val = granted_by if granted_by > 0 else None
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO meeting_access_grants (user_id, meeting_id, granted_by)
            VALUES ($1, $2, $3)
            ON CONFLICT DO NOTHING
            """,
            user_id, meeting_id, granted_by_val,
        )


async def revoke_meeting_access(user_id: int, meeting_id: str) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM meeting_access_grants WHERE user_id = $1 AND meeting_id = $2",
            user_id, meeting_id,
        )


# ── Invitations ───────────────────────────────────────────────────────────────

async def create_invitation(email: str, created_by: int, ttl_days: int = 7) -> dict[str, Any]:
    import secrets
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(days=ttl_days)
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO invitations (token, email, created_by, expires_at)
            VALUES ($1, $2, $3, $4)
            RETURNING *
            """,
            token, email.lower().strip(), created_by, expires_at,
        )
    return dict(row)


async def get_pending_invitation(email: str) -> dict[str, Any] | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT * FROM invitations
               WHERE lower(email) = $1 AND accepted_at IS NULL AND expires_at > NOW()
               ORDER BY created_at DESC LIMIT 1""",
            email.lower(),
        )
    return dict(row) if row else None


async def mark_invitation_delivery(invitation_id: int, error: str | None = None) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """UPDATE invitations
               SET sent_at = CASE WHEN $2::text IS NULL THEN NOW() ELSE sent_at END,
                   send_error = $2
               WHERE id = $1""",
            invitation_id, error,
        )


async def get_invitation_by_token(token: str) -> dict[str, Any] | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM invitations WHERE token = $1 AND expires_at > NOW()",
            token,
        )
    return dict(row) if row else None


async def accept_invitation(token: str) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE invitations SET accepted_at = NOW() WHERE token = $1",
            token,
        )


async def list_invitations(limit: int = 100) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT i.id, i.email, i.expires_at, i.accepted_at, i.created_at,
                   i.sent_at, i.send_error,
                   u.name AS created_by_name
            FROM invitations i
            LEFT JOIN users u ON u.id = i.created_by
            ORDER BY i.created_at DESC
            LIMIT $1
            """,
            limit,
        )
    return [dict(r) for r in rows]


async def delete_invitation(invitation_id: int) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM invitations WHERE id = $1", invitation_id)


# ── Weekly meetings (for Dashboard) ──────────────────────────────────────────

async def get_upcoming_meetings_for_user(user_id: int, is_admin: bool) -> list[dict]:
    """Pending, active and recent failed connections visible in the calendar tab."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        if is_admin:
            rows = await conn.fetch(
                """
                SELECT id, title, topic, start_time, end_time, status, meeting_type,
                       meeting_url, assistant_enabled,
                       assistant_public_info_enabled,
                       CASE WHEN status = 'error' THEN error_message END AS error_message
                FROM meetings
                WHERE (status IN ('joining', 'recording', 'transcribing', 'analyzing')
                   OR (status = 'pending' AND start_time > NOW() - interval '2 hours')
                   OR (status = 'error' AND join_attempts > 0 AND error_message LIKE 'Подключение: %'
                       AND start_time > NOW() - interval '2 hours'))
                ORDER BY start_time ASC
                LIMIT 100
                """,
            )
        else:
            user = await get_user_by_id(user_id)
            if not user:
                return []
            email = user["email"]
            rows = await conn.fetch(
                """
                SELECT DISTINCT m.id, m.title, m.topic, m.start_time, m.end_time,
                       m.status, m.meeting_type,
                       CASE WHEN m.status = 'error' THEN m.error_message END AS error_message
                FROM meetings m
                WHERE (m.status IN ('joining', 'recording', 'transcribing', 'analyzing')
                   OR (m.status = 'pending' AND m.start_time > NOW() - interval '2 hours')
                   OR (m.status = 'error' AND m.join_attempts > 0 AND m.error_message LIKE 'Подключение: %'
                       AND m.start_time > NOW() - interval '2 hours'))
                  AND (
                    -- the user is an actual attendee of the event...
                    EXISTS (SELECT 1 FROM calendar_meeting_links cml
                            WHERE cml.meeting_id = m.id AND $2 = ANY(cml.attendee_emails))
                    -- ...or has an explicit access grant...
                    OR EXISTS (SELECT 1 FROM meeting_access_grants g
                               WHERE g.meeting_id = m.id AND g.user_id = $1)
                    -- ...or recorded/uploaded it (parity with "Завершённые").
                    OR m.recorder_user_id = $1
                    OR (m.status = 'error' AND EXISTS (
                        SELECT 1 FROM meeting_participants mp
                        WHERE mp.meeting_id = m.id AND mp.user_id = $1
                    ))
                  )
                  -- NB: we intentionally do NOT match merely because the event
                  -- came from a calendar this user synced (cml.user_id = $1) —
                  -- that leaks other people's meetings into "Мои встречи" when an
                  -- admin records team/shared calendars. "Все встречи" still shows
                  -- everything via the is_admin branch / /api/admin/upcoming.
                ORDER BY m.start_time ASC
                LIMIT 100
                """,
                user_id, email,
            )
    return [dict(r) for r in rows]


async def get_meetings_this_week(user_id: int, is_admin: bool) -> list[dict]:
    """Meetings from last 7 days (done + summary) accessible to this user."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        if is_admin:
            rows = await conn.fetch(
                """
                SELECT id, title, topic, start_time, end_time, summary, tags,
                       meeting_type, updated_at, transcript
                FROM meetings
                WHERE status = 'done'
                  AND transcript IS NOT NULL
                  AND start_time >= NOW() - interval '7 days'
                ORDER BY start_time DESC
                LIMIT 20
                """,
            )
        else:
            user = await get_user_by_id(user_id)
            if not user:
                return []
            email = user["email"]
            rows = await conn.fetch(
                """
                SELECT DISTINCT m.id, m.title, m.topic, m.start_time, m.end_time,
                       m.summary, m.tags, m.meeting_type, m.updated_at, m.transcript
                FROM meetings m
                WHERE m.status = 'done'
                  AND m.transcript IS NOT NULL
                  AND m.start_time >= NOW() - interval '7 days'
                  AND (
                    EXISTS (
                        SELECT 1 FROM meeting_participants mp
                        WHERE mp.meeting_id = m.id AND mp.user_id = $1
                    )
                    OR EXISTS (
                        SELECT 1 FROM calendar_meeting_links cml
                        WHERE cml.meeting_id = m.id AND $2 = ANY(cml.attendee_emails)
                    )
                    OR EXISTS (
                        SELECT 1 FROM meeting_access_grants g
                        WHERE g.meeting_id = m.id AND g.user_id = $1
                    )
                    OR m.visible_to_all = TRUE
                  )
                ORDER BY m.start_time DESC
                LIMIT 20
                """,
                user_id, email,
            )
    return [dict(r) for r in rows]


async def get_week_summary_cache(user_id: int) -> dict | None:
    """Cached "итоги недели" for a user, or None if never generated."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT signature, summary, meeting_count FROM week_summaries WHERE user_id = $1",
            user_id,
        )
    return dict(row) if row else None


async def upsert_week_summary_cache(
    user_id: int,
    signature: str,
    summary: str | None,
    meeting_count: int,
) -> None:
    """Store/refresh the cached weekly summary for a user."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO week_summaries (user_id, signature, summary, meeting_count, generated_at)
            VALUES ($1, $2, $3, $4, NOW())
            ON CONFLICT (user_id) DO UPDATE
            SET signature     = EXCLUDED.signature,
                summary       = EXCLUDED.summary,
                meeting_count = EXCLUDED.meeting_count,
                generated_at  = NOW()
            """,
            user_id, signature, summary, meeting_count,
        )


# ── Communications: Mattermost + Gmail ────────────────────────────────────────

async def get_user_emails() -> list[str]:
    """Real user emails for Gmail sync. Excludes the synthetic preview account
    (google_id='__preview__', preview@sifox.local) — it has no real mailbox, so
    DWD impersonation would fail and spam the logs every cycle."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT email FROM users "
            "WHERE email IS NOT NULL AND google_id IS DISTINCT FROM '__preview__'"
        )
    return [r["email"] for r in rows]


async def get_sync_state(source: str) -> dict | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT source, last_synced_at, last_cursor FROM sync_state WHERE source = $1",
            source,
        )
    return dict(row) if row else None


async def get_mm_recorder_link_by_user(user_id: int) -> dict | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT mm_user_id, linked_at FROM mm_recorder_links WHERE user_id = $1",
            user_id,
        )
    return dict(row) if row else None


async def get_mm_recorder_user(mm_user_id: str) -> dict | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT u.id, u.email, u.is_active FROM mm_recorder_links l
               JOIN users u ON u.id = l.user_id WHERE l.mm_user_id = $1""",
            mm_user_id,
        )
    return dict(row) if row else None


async def save_mm_link_code(user_id: int, code_hash: str) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO mm_recorder_link_codes (user_id, code_hash, expires_at)
               VALUES ($1, $2, NOW() + INTERVAL '15 minutes')
               ON CONFLICT (user_id) DO UPDATE
               SET code_hash = EXCLUDED.code_hash,
                   expires_at = EXCLUDED.expires_at, used_at = NULL""",
            user_id, code_hash,
        )


async def claim_mm_link_code(code_hash: str, mm_user_id: str) -> bool:
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            code = await conn.fetchrow(
                """SELECT user_id FROM mm_recorder_link_codes
                   WHERE code_hash = $1 AND used_at IS NULL AND expires_at > NOW()
                   FOR UPDATE""",
                code_hash,
            )
            if not code:
                return False
            user_id = code["user_id"]
            existing = await conn.fetchrow(
                """SELECT mm_user_id, user_id FROM mm_recorder_links
                   WHERE mm_user_id = $1 OR user_id = $2 FOR UPDATE""",
                mm_user_id, user_id,
            )
            if existing and (existing["mm_user_id"] != mm_user_id or existing["user_id"] != user_id):
                return False
            if not existing:
                await conn.execute(
                    "INSERT INTO mm_recorder_links (mm_user_id, user_id) VALUES ($1, $2)",
                    mm_user_id, user_id,
                )
            await conn.execute(
                "UPDATE mm_recorder_link_codes SET used_at = NOW() WHERE code_hash = $1",
                code_hash,
            )
            return True


async def is_mm_recorder_post_processed(post_id: str) -> bool:
    pool = await get_pool()
    async with pool.acquire() as conn:
        return bool(await conn.fetchval(
            "SELECT 1 FROM mm_recorder_processed_posts WHERE post_id = $1", post_id,
        ))


async def mark_mm_recorder_post_processed(post_id: str) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO mm_recorder_processed_posts (post_id) VALUES ($1) ON CONFLICT DO NOTHING",
            post_id,
        )


async def upsert_sync_state(source: str, last_synced_at, last_cursor: str | None) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO sync_state (source, last_synced_at, last_cursor)
            VALUES ($1, $2, $3)
            ON CONFLICT (source) DO UPDATE
              SET last_synced_at = EXCLUDED.last_synced_at,
                  last_cursor    = EXCLUDED.last_cursor
            """,
            source, last_synced_at, last_cursor,
        )


async def insert_mm_messages(rows: list[dict]) -> int:
    """Bulk-insert Mattermost posts; skip duplicates. Returns count attempted."""
    if not rows:
        return 0
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.executemany(
            """
            INSERT INTO mm_messages
              (id, channel_id, channel_name, user_id, username, message, created_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (id) DO NOTHING
            """,
            [
                (r["id"], r["channel_id"], r.get("channel_name"), r.get("user_id"),
                 r.get("username"), r["message"], r["created_at"])
                for r in rows
            ],
        )
    return len(rows)


async def insert_email_messages(rows: list[dict]) -> int:
    if not rows:
        return 0
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.executemany(
            """
            INSERT INTO email_messages
              (id, user_email, from_email, to_emails, subject, body_text, received_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (id) DO NOTHING
            """,
            [
                (r["id"], r["user_email"], r.get("from_email"), r.get("to_emails") or [],
                 r.get("subject"), r.get("body_text"), r["received_at"])
                for r in rows
            ],
        )
    return len(rows)


async def query_mm_messages(
    channel_id: str | None = None,
    user_id: str | None = None,
    date_from=None,
    date_to=None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    conds, args = [], []
    def add(expr, val):
        args.append(val)
        conds.append(expr.format(len(args)))
    if channel_id: add("channel_id = ${}", channel_id)
    if user_id:    add("user_id = ${}", user_id)
    if date_from:  add("created_at >= ${}", date_from)
    if date_to:    add("created_at <= ${}", date_to)
    if q:          add("message ILIKE ${}", f"%{q}%")
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    args.append(limit); lim = len(args)
    args.append(offset); off = len(args)
    sql = f"SELECT * FROM mm_messages {where} ORDER BY created_at DESC LIMIT ${lim} OFFSET ${off}"
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *args)
    return [dict(r) for r in rows]


async def query_email_messages(
    user_email: str | None = None,
    date_from=None,
    date_to=None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    conds, args = [], []
    def add(expr, val):
        args.append(val)
        conds.append(expr.format(len(args)))
    if user_email: add("user_email = ${}", user_email)
    if date_from:  add("received_at >= ${}", date_from)
    if date_to:    add("received_at <= ${}", date_to)
    if q:
        args.append(f"%{q}%")
        n = len(args)
        conds.append(f"(subject ILIKE ${n} OR body_text ILIKE ${n})")
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    args.append(limit); lim = len(args)
    args.append(offset); off = len(args)
    sql = f"SELECT * FROM email_messages {where} ORDER BY received_at DESC LIMIT ${lim} OFFSET ${off}"
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *args)
    return [dict(r) for r in rows]


async def search_mm_messages(
    query_text: str,
    date_from=None,
    date_to=None,
    channel_id: str | None = None,
    limit: int = 200,
    priority_query: str | None = None,
) -> list[dict]:
    """Most relevant MM posts to `query_text` within the period (FTS, ts_rank)."""
    args = [query_text, priority_query or ""]
    extra = []
    def add(expr, val):
        args.append(val)
        extra.append(expr.format(len(args)))
    if date_from:  add("m.created_at >= ${}", date_from)
    if date_to:    add("m.created_at <= ${}", date_to)
    if channel_id: add("m.channel_id = ${}", channel_id)
    args.append(limit); lim = len(args)
    extra_sql = (" AND " + " AND ".join(extra)) if extra else ""
    # Broaden the query to OR semantics (any term) so a multi-word question still
    # matches; ts_rank then surfaces the messages matching the most/strongest terms.
    sql = f"""
        WITH q AS (
            SELECT replace(websearch_to_tsquery('russian', $1)::text, '&', '|')::tsquery AS tq
        ),
        priority AS (
            SELECT websearch_to_tsquery('russian', $2) AS tq
        )
        SELECT m.*,
               ts_rank(to_tsvector('russian', m.message), q.tq) AS rank,
               CASE
                   WHEN numnode(priority.tq) > 0
                    AND priority.tq @@ to_tsvector('russian', m.message)
                   THEN 1 ELSE 0
               END AS priority_match
        FROM mm_messages m, q, priority
        WHERE q.tq @@ to_tsvector('russian', m.message){extra_sql}
        ORDER BY priority_match DESC, rank DESC, m.created_at DESC
        LIMIT ${lim}
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *args)
    return [dict(r) for r in rows]


async def search_email_messages(
    query_text: str,
    date_from=None,
    date_to=None,
    user_email: str | None = None,
    limit: int = 200,
    priority_query: str | None = None,
) -> list[dict]:
    """Most relevant emails (subject+body) to `query_text` within the period."""
    args = [query_text, priority_query or ""]
    extra = []
    def add(expr, val):
        args.append(val)
        extra.append(expr.format(len(args)))
    if date_from:   add("e.received_at >= ${}", date_from)
    if date_to:     add("e.received_at <= ${}", date_to)
    if user_email:  add("e.user_email = ${}", user_email)
    args.append(limit); lim = len(args)
    extra_sql = (" AND " + " AND ".join(extra)) if extra else ""
    sql = f"""
        WITH q AS (
            SELECT replace(websearch_to_tsquery('russian', $1)::text, '&', '|')::tsquery AS tq
        ),
        priority AS (
            SELECT websearch_to_tsquery('russian', $2) AS tq
        )
        SELECT e.*,
               ts_rank(
                   to_tsvector(
                       'russian',
                       coalesce(e.subject,'') || ' ' || coalesce(e.body_text,'')
                   ),
                   q.tq
               ) AS rank,
               CASE
                   WHEN numnode(priority.tq) > 0
                    AND priority.tq @@ to_tsvector(
                        'russian',
                        coalesce(e.subject,'') || ' ' || coalesce(e.body_text,'')
                    )
                   THEN 1 ELSE 0
               END AS priority_match
        FROM email_messages e, q, priority
        WHERE q.tq @@ to_tsvector('russian', coalesce(e.subject,'') || ' ' || coalesce(e.body_text,'')){extra_sql}
        ORDER BY priority_match DESC, rank DESC, e.received_at DESC
        LIMIT ${lim}
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *args)
    return [dict(r) for r in rows]


async def distinct_mm_channels() -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT channel_id, MAX(channel_name) AS channel_name, COUNT(*) AS count
            FROM mm_messages
            GROUP BY channel_id
            ORDER BY channel_name NULLS LAST
            """
        )
    return [dict(r) for r in rows]


async def distinct_email_users() -> list[str]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT user_email FROM email_messages ORDER BY user_email"
        )
    return [r["user_email"] for r in rows]


async def comms_stats() -> dict:
    """Counts + sync cursors — for the comms debug endpoint."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        mm = await conn.fetchval("SELECT COUNT(*) FROM mm_messages")
        em = await conn.fetchval("SELECT COUNT(*) FROM email_messages")
        ss = await conn.fetch(
            "SELECT source, last_synced_at, last_cursor FROM sync_state ORDER BY source"
        )
    return {"mm_messages": mm, "email_messages": em, "sync_state": [dict(r) for r in ss]}


# ── Calls (imported from rec.megafon.ru) ──────────────────────────────────────
# JSONB columns (tasks/reminders/analysis) — asyncpg has no codec registered, so
# we json.dumps on write (with ::jsonb casts) and json.loads on read.

def _row_to_call(row) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    for k in ("tasks", "reminders", "analysis"):
        v = d.get(k)
        if isinstance(v, str):
            try:
                d[k] = json.loads(v)
            except (ValueError, TypeError):
                d[k] = None
    return d


async def call_external_ids_existing(external_ids: list[str]) -> set[str]:
    """Which of the given MegaFon call ids are already imported (for incremental sync)."""
    if not external_ids:
        return set()
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT external_id FROM calls WHERE external_id = ANY($1::text[])",
            external_ids,
        )
    return {r["external_id"] for r in rows}


async def create_call(
    external_id: str,
    *,
    phone: str | None = None,
    direction: str | None = None,
    started_at: datetime | None = None,
    duration_sec: int | None = None,
) -> dict[str, Any]:
    """Insert a new call row (status='pending'). Idempotent by external_id —
    returns the existing row on conflict so re-runs don't duplicate."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO calls (external_id, phone, direction, started_at, duration_sec)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (external_id) DO NOTHING
            RETURNING *
            """,
            external_id, phone, direction, started_at, duration_sec,
        )
        if row is None:  # already existed
            row = await conn.fetchrow("SELECT * FROM calls WHERE external_id = $1", external_id)
    return _row_to_call(row)


async def update_call_status(call_id: str, status: str, error_message: str | None = None) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE calls SET status = $2, error_message = $3, updated_at = NOW() WHERE id = $1",
            call_id, status, error_message,
        )


async def save_call_transcript(call_id: str, transcript: str) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE calls SET transcript = $2, updated_at = NOW() WHERE id = $1",
            call_id, transcript,
        )


async def save_call_audio(call_id: str, audio_path: str, audio_size: int) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE calls SET audio_path = $2, audio_size = $3, updated_at = NOW() WHERE id = $1",
            call_id, audio_path, audio_size,
        )


async def save_call_analysis(
    call_id: str,
    *,
    title: str | None = None,
    summary: str | None,
    tasks: Any = None,
    reminders: Any = None,
    tags: list[str] | None = None,
    analysis: Any = None,
) -> None:
    """Store AI analysis and mark the call done. tasks/reminders/analysis → JSONB."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE calls
            SET title = COALESCE($7, title), summary = $2,
                tasks = $3::jsonb, reminders = $4::jsonb,
                tags = $5, analysis = $6::jsonb, status = 'done', updated_at = NOW()
            WHERE id = $1
            """,
            call_id,
            summary,
            json.dumps(tasks) if tasks is not None else None,
            json.dumps(reminders) if reminders is not None else None,
            tags or [],
            json.dumps(analysis) if analysis is not None else None,
            title,
        )


async def get_calls(limit: int = 200) -> list[dict[str, Any]]:
    """All imported calls, newest first (for the demo 'Звонки' list)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM calls ORDER BY started_at DESC NULLS LAST, created_at DESC LIMIT $1",
            limit,
        )
    return [_row_to_call(r) for r in rows]


async def get_call(call_id: str) -> dict[str, Any] | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM calls WHERE id = $1", call_id)
    return _row_to_call(row)


async def delete_all_calls() -> list[str]:
    """Delete every call row; return their audio_paths so the caller can remove
    the files. Used to re-import from scratch (e.g. to re-diarize)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("DELETE FROM calls RETURNING audio_path")
    return [r["audio_path"] for r in rows if r["audio_path"]]
