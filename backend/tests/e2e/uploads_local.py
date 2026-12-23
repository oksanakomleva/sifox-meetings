"""Exercise the real upload SQL and completed-meeting access rules, loopback PostgreSQL only."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import uuid

import asyncpg

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
DSN = "postgresql://mcp_local@127.0.0.1:58429/postgres"
os.environ.update(DATABASE_URL=DSN, SECRET_KEY="local", APP_ENV="staging", GOOGLE_CLIENT_ID="local",
                  GOOGLE_CLIENT_SECRET="local", ENCRYPTION_KEY="local", OPENAI_API_KEY="local",
                  AUDIO_DIR=tempfile.mkdtemp())
from fastapi import HTTPException
from database import connection, models
from services import uploads, web_uploads

MP4 = b"\0\0\0\x20ftypisom" + b"\0" * 3000


async def run():
    admin = await asyncpg.connect(DSN)
    schema = "upload_test_" + uuid.uuid4().hex
    await admin.execute(f"CREATE SCHEMA {schema}")
    try:
        async with asyncpg.create_pool(DSN, min_size=1, max_size=4,
                                       server_settings={"search_path": schema}) as pool:
            connection._pool = pool
            await pool.execute((ROOT / "database/schema.sql").read_text("utf-8"))
            owner, other, guest = [await pool.fetchval(
                "INSERT INTO users(google_id,email,name) VALUES($1,$2,$1) RETURNING id",
                name, f"{name}@example.test") for name in ("owner", "other", "guest")]

            async def process(meeting_id, path, *, discard_if_empty):
                assert path.suffix == ".mp4" and discard_if_empty
            uploads._process_upload = process

            async def upload():
                mid = (await web_uploads.start(owner, filename="a.mp4", size_bytes=len(MP4), title="Файл"))["meeting_id"]
                await web_uploads.append(mid, owner, offset=0, chunk=MP4)
                await web_uploads.finish(mid, owner, total_bytes=len(MP4))
                return mid

            mid = await upload()
            assert not [m for m in await models.get_pending_meetings_to_start() if str(m["id"]) == mid]
            assert [u["processing"] for u in await web_uploads.recent(owner)] == [True]
            assert await web_uploads.recent(other) == []
            assert await models.get_user_uploaded_audio_bytes(owner) == len(MP4)
            for user in (other, guest):
                assert not await models.user_can_access_meeting(user, f"x{user}@example.test", mid)
                assert await models.get_upcoming_meetings_for_user(user, False) == []

            await models.save_meeting_audio(mid, f"{mid}.mp3", 50)
            await pool.execute("UPDATE meetings SET status='done', summary='s' WHERE id=$1", uuid.UUID(mid))
            await pool.execute("INSERT INTO meeting_access_grants(meeting_id,user_id,granted_by) VALUES($1,$2,$3)",
                               uuid.UUID(mid), guest, owner)
            visible = {user: [str(m["id"]) for m in await models.get_meetings_for_user(user)]
                       for user in (owner, other, guest)}
            assert visible == {owner: [mid], other: [], guest: [mid]}
            assert await models.user_can_access_meeting(owner, "owner@example.test", mid)
            assert not await models.user_can_access_meeting(other, "other@example.test", mid)
            assert await web_uploads.recent(owner) == []
            assert await models.get_user_uploaded_audio_bytes(owner) == 50

            # A silent file is deleted, so it must not use up the quota.
            silent = await upload()
            await models.mark_no_show(silent)
            assert await models.get_user_uploaded_audio_bytes(owner) == 50
            assert "речь" in (await web_uploads.recent(owner))[0]["error"]

            stuck = [(await web_uploads.start(owner, filename="a.mp4", size_bytes=5000, title=None))["meeting_id"]
                     for _ in range(3)]
            for _ in range(2):
                try:
                    await web_uploads.start(owner, filename="a.mp4", size_bytes=5000, title=None)
                    raise AssertionError("the parallel upload limit was not applied")
                except HTTPException as exc:
                    assert exc.status_code == 429
            await pool.execute("UPDATE meetings SET updated_at=NOW()-interval '31 minutes' WHERE id=ANY($1::uuid[])", stuck)
            await web_uploads.append(stuck[0], owner, offset=0, chunk=MP4)  # still alive
            await web_uploads.start(owner, filename="a.mp4", size_bytes=5000, title=None)
            left = [str(r["id"]) for r in await pool.fetch("SELECT id FROM meetings WHERE status='uploading'")]
            assert len(left) == 2 and stuck[0] in left
            assert not await models.delete_unfinished_upload(stuck[0], other)
            assert not await models.delete_unfinished_upload(mid, owner)
            print("OK: upload SQL, quota and access rules")
    finally:
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()


asyncio.run(run())
