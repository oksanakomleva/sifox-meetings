"""Exercise real production claim/retry SQL and independent lock sessions, loopback only."""
import asyncio
import os
from pathlib import Path
import sys
import uuid

import asyncpg

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
DSN = "postgresql://mcp_local@127.0.0.1:58429/postgres"
os.environ.update(DATABASE_URL=DSN, SECRET_KEY="local", APP_ENV="staging", GOOGLE_CLIENT_ID="local",
                  GOOGLE_CLIENT_SECRET="local", ENCRYPTION_KEY="local", OPENAI_API_KEY="local")
from database import connection, models
from services import join_guard


async def run():
    admin = await asyncpg.connect(DSN)
    schema = "retry_test_" + uuid.uuid4().hex
    await admin.execute(f"CREATE SCHEMA {schema}")
    try:
        pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4, server_settings={"search_path": schema})
        connection._pool = pool
        async with pool:
            await pool.execute((ROOT / "database/schema.sql").read_text("utf-8"))
            url = "https://telemost.yandex.ru/j/test123"
            async def create():
                return await pool.fetchval("INSERT INTO meetings(meeting_url,start_time) VALUES($1,NOW()) RETURNING id", url)
            mid = await create()
            owners = await asyncio.gather(join_guard.try_own(url), join_guard.try_own(url + "?invite=2"))
            assert sum(x is not None for x in owners) == 1
            owner = next(x for x in owners if x is not None)
            assert await models.claim_meeting_for_recording(mid, url)
            assert not await models.claim_meeting_for_recording(mid, url)
            assert await join_guard.try_own(url) is None  # first browser still belongs to another worker
            await models.finish_join_failure(mid, "Временный сбой", True)
            await owner.close()
            assert (await models.get_meeting(mid))["status"] == "pending"
            assert await models.claim_meeting_for_recording(mid, url)
            await models.finish_join_failure(mid, "Нет ответа", True)
            row = await models.get_meeting(mid)
            assert (row["status"], row["join_attempts"], row["error_message"]) == ("error", 2, "Подключение: Нет ответа")
            assert not await models.claim_meeting_for_recording(mid, url)
            owner_id = await pool.fetchval("INSERT INTO users(email) VALUES ('owner@example.test') RETURNING id")
            reader_id = await pool.fetchval("INSERT INTO users(email) VALUES ('reader@example.test') RETURNING id")
            await pool.execute("UPDATE meetings SET visible_to_all=TRUE, recorder_user_id=$2 WHERE id=$1", mid, owner_id)
            assert await models.user_can_access_meeting(owner_id, "owner@example.test", mid)
            assert not await models.user_can_access_meeting(reader_id, "reader@example.test", mid)
            assert not await models.get_upcoming_meetings_for_user(reader_id, False)
            await pool.execute("INSERT INTO meeting_access_grants(user_id,meeting_id) VALUES ($1,$2)", reader_id, mid)
            assert await models.user_can_access_meeting(reader_id, "reader@example.test", mid)
            [visible] = await models.get_upcoming_meetings_for_user(reader_id, False)
            assert visible["id"] == mid and visible["error_message"] == row["error_message"]
            for mode in ("admitted", "expired", "expired_between_ticks", "recording"):
                mid = await create()
                assert await models.claim_meeting_for_recording(mid, url)
                if mode == "admitted":
                    await pool.execute("UPDATE meetings SET join_confirmed=true WHERE id=$1", mid)
                if mode == "recording":
                    await models.update_meeting_status(mid, "recording")
                    assert not await models.claim_meeting_for_recording(await create(), url)
                if mode == "expired":
                    await pool.execute("UPDATE meetings SET scheduled_end=NOW() WHERE id=$1", mid)
                await models.finish_join_failure(mid, "Сбой", True)
                if mode == "expired_between_ticks":
                    await pool.execute("UPDATE meetings SET scheduled_end=NOW() WHERE id=$1", mid)
                    assert not await models.claim_meeting_for_recording(mid, url)
                    await models.join_recovery_candidates()
                assert (await models.get_meeting(mid))["status"] == ("recording" if mode == "recording" else "error")
            print("PASS: single room owner, bounded retry, calendar expiry and failure visibility for authorized users only")
    finally:
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()


if __name__ == "__main__":
    asyncio.run(run())
