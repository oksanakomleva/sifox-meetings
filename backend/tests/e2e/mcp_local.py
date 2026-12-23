"""Default: standalone with an empty local PostgreSQL database.
--staging: on Railway staging only, transaction-local tables, always rollback.
"""
import asyncio
from contextlib import asynccontextmanager
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
from urllib.parse import parse_qs, urlsplit

import asyncpg
from authlib.jose import jwt
from fastapi import FastAPI
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
STAGE = "--staging" in sys.argv
BASE = "https://stage.example.test"
AGENT = "https://agent.example/callback"
if STAGE:
    if (os.getenv("APP_ENV") != "staging" or os.getenv("RAILWAY_ENVIRONMENT_NAME") != "staging"
            or os.getenv("RAILWAY_SERVICE_ID") != "329e3909-f993-478f-86e1-833952c5f683"
            or not (urlsplit(os.environ["DATABASE_URL"]).hostname or "").endswith(".railway.internal")):
        raise RuntimeError("Not the isolated Railway staging instance")
    stage_db = os.environ["DATABASE_URL"]
os.environ.update(APP_ENV="staging", BASE_URL=BASE, SECRET_KEY=secrets.token_hex(32),
                  DATABASE_URL="postgresql://mcp_local@127.0.0.1:58429/postgres",
                  ENCRYPTION_KEY="local", GOOGLE_CLIENT_ID="local",
                  GOOGLE_CLIENT_SECRET="local", OPENAI_API_KEY="local",
                  MCP_AGA_TOKEN=secrets.token_urlsafe(32), MCP_AGA_JWT_SECRET=secrets.token_urlsafe(32))
from api import mcp
from auth import mcp as oauth
from database import connection, models


async def connect(client, sid, use_cimd):
    client.cookies.clear()
    client.cookies.set("session", sid)
    redirect = oauth.CHATGPT_REDIRECT if use_cimd else AGENT
    reg = await client.post("/oauth/register", json={"redirect_uris": [redirect], "client_name": "Agent"})
    assert reg.status_code == 201
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = dict(client_id=oauth.CHATGPT_CLIENT if use_cimd else reg.json()["client_id"],
                  resource=oauth.resource(), redirect_uri=redirect)
    page = await client.get("/oauth/authorize", params=dict(
        params, state="test", code_challenge=challenge, code_challenge_method="S256",
        response_type="code", scope=oauth.SCOPE))
    ticket = re.search('name="ticket" value="([^"]+)"', page.text)[1]
    consent = await client.post("/oauth/authorize", data={"decision": "allow", "ticket": ticket},
                                headers={"Origin": BASE})
    assert consent.headers["location"].startswith(redirect + "?")
    args = parse_qs(urlsplit(consent.headers["location"]).query)
    assert args["iss"] == [BASE] and args["state"] == ["test"]
    data = dict(params, code=args["code"][0], grant_type="authorization_code", code_verifier=verifier)
    for invalid in (dict(code_verifier="x"*43), dict(resource="https://other.example/mcp"),
                    dict(redirect_uri="https://other.example/"), dict(client_id="other")):
        assert (await client.post("/oauth/token", data={**data, **invalid})).status_code == 400
    response = await client.post("/oauth/token", data=data)
    assert response.status_code == 200
    assert (await client.post("/oauth/token", data=data)).status_code == 400
    return dict(response.json(), client_id=params["client_id"])


def bearer(token):
    return {"Authorization": "Bearer " + token}


def aga(email):
    now = int(time.time())
    claims = dict(iss="aga", aud=oauth.resource(), iat=now, exp=now + 60, email=email)
    return {**bearer(oauth.config.MCP_AGA_TOKEN), oauth.USER_HEADER: jwt.encode(
        {"alg": "HS256"}, claims, oauth.config.MCP_AGA_JWT_SECRET).decode()}


async def scenario(pool):
    if not STAGE:
        await oauth.init_grants()
    app = FastAPI()
    app.include_router(oauth.router)
    app.include_router(mcp.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
        headers, ids, sessions, grants = [], [], [], []
        for index in range(2):
            uid = await pool.fetchval("INSERT INTO users(id,email,is_admin) VALUES ($1,$2,$3) RETURNING id",
                                      101+index, f"user{index}@example.test", index == 1)
            sessions.append(await models.create_session(uid, 1))
            grants.append(await connect(client, sessions[-1], use_cimd=index == 0))
            headers.append(bearer(grants[-1]["access_token"]))
            mid = await pool.fetchval("""
                INSERT INTO meetings(meeting_url,title,start_time,status,recorder_user_id,summary,transcript)
                VALUES ($1,$2,'2017-10-02 16:00+00','done',$3,$4,$5) RETURNING id
            """, f"https://test.invalid/{index}", f"private {index}", uid,
                f"protocol {index}", "x"*3000 + f"unique-{index}" + "z"*3000)
            ids.append(str(mid))
        pending = await pool.fetchval("""
            INSERT INTO meetings(meeting_url,title,status,visible_to_all)
            VALUES ('pending','pending','recording',TRUE) RETURNING id
        """)

        async def call(index, name, **arguments):
            response = await client.post("/mcp", headers=headers[index], json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments}})
            if response.status_code == 401:
                return "unauthorized"
            result = response.json()["result"]
            text = result["content"][0]["text"]
            return text if result["isError"] else json.loads(text)

        async def isolated():
            for i in range(2):
                other = 1-i
                owned = await call(i, "search_meetings", start_to="2018-01-01T00:00:00Z")
                assert [row["meeting_id"] for row in owned["meetings"]] == [ids[i]]
                assert not (await call(i, "search_meetings", query=f"unique-{other}"))["meetings"]
                assert (await call(i, "get_protocol", meeting_id=ids[i]))["protocol"] == f"protocol {i}"
                part = await call(i, "get_transcript_excerpt", meeting_id=ids[i], query=f"unique-{i}")
                assert len(part["excerpt"]) == 800 and f"unique-{i}" in part["excerpt"]
                for name in ("get_protocol", "get_transcript_excerpt"):
                    for mid in (ids[other], str(pending), "00000000-0000-0000-0000-000000000000"):
                        assert await call(i, name, meeting_id=mid) == "Meeting not found"

        await isolated()
        oauth_headers = list(headers)
        headers[:] = [aga("USER0@example.test"), aga("user1@example.test")]
        await isolated()
        headers[:] = [bearer((await oauth.create_token(101 + i, f"token {i}", 30))[0]) for i in range(2)]
        await isolated()
        token_headers, headers[:] = list(headers), oauth_headers
        await pool.execute("INSERT INTO meeting_access_grants(user_id,meeting_id) VALUES ($1,$2)", uid, ids[0])
        assert (await call(1, "get_protocol", meeting_id=ids[0]))["protocol"] == "protocol 0"
        await pool.execute("DELETE FROM meeting_access_grants WHERE user_id=$1 AND meeting_id=$2", uid, ids[0])
        assert await call(1, "get_protocol", meeting_id=ids[0]) == "Meeting not found"

        # Refresh rotates; a spent token is refused, and once stale it ends the connection.
        async def refresh(grant):
            return await client.post("/oauth/token", data=dict(
                grant_type="refresh_token", refresh_token=grant["refresh_token"], client_id=grant["client_id"]))
        assert (await refresh({**grants[0], "client_id": "other"})).status_code == 400
        renewed = await refresh(grants[0])
        assert renewed.status_code == 200
        assert await call(0, "search_meetings") == "unauthorized"
        headers[0] = bearer(renewed.json()["access_token"])
        assert (await refresh(grants[0])).status_code == 400
        assert "meetings" in await call(0, "search_meetings")
        await pool.execute("UPDATE mcp_access SET refreshed_at = NOW() - interval '1 hour' WHERE user_id = 101")
        assert (await refresh(grants[0])).status_code == 400
        assert await call(0, "search_meetings") == "unauthorized"

        # Personal tokens outlive the web session, belong to one user and are revocable.
        headers[0] = token_headers[0]
        await models.delete_session(sessions[0])
        assert "meetings" in await call(0, "search_meetings")
        [mine] = await oauth.list_connections(101)
        assert mine["name"] == "token 0" and mine["last_used_at"]
        # Use extends a token by its own idle period; an expired one stays dead.
        await pool.execute("""UPDATE mcp_access SET expires_at = NOW() + interval '1 hour',
                              token_expires_at = NOW() + interval '1 hour' WHERE id = $1""", mine["id"])
        assert "meetings" in await call(0, "search_meetings")
        assert await pool.fetchval("""SELECT expires_at > NOW() + interval '29 days'
            AND expires_at < NOW() + interval '31 days' AND token_expires_at = expires_at
            FROM mcp_access WHERE id = $1""", mine["id"])
        idle = await oauth.create_token(101, "idle", 30)
        await pool.execute("""UPDATE mcp_access SET expires_at = NOW() - interval '1 second',
                              token_expires_at = NOW() - interval '1 second' WHERE id = $1""", idle[1]["id"])
        headers[0] = bearer(idle[0])
        assert await call(0, "search_meetings") == "unauthorized"
        headers[0] = token_headers[0]
        if not STAGE:  # tokens made before idle_days existed get it on the next start
            await pool.execute("ALTER TABLE mcp_access DROP COLUMN idle_days")
            await oauth.init_grants()
            assert await pool.fetchval("SELECT idle_days FROM mcp_access WHERE id = $1", mine["id"]) == 30
            assert "meetings" in await call(0, "search_meetings")
        assert not await oauth.revoke_connection(102, mine["id"])
        assert await oauth.revoke_connection(101, mine["id"])
        assert await call(0, "search_meetings") == "unauthorized"
        for i in range(oauth.MAX_TOKENS):
            assert await oauth.create_token(101, f"n{i}", 30)
        assert await oauth.create_token(101, "extra", 30) is None

        # Blocking the account closes every channel.
        await pool.execute("UPDATE users SET is_active=FALSE WHERE is_admin")
        for blocked in (oauth_headers[1], token_headers[1]):
            headers[1] = blocked
            assert await call(1, "search_meetings") == "unauthorized"
        headers[1] = aga("user1@example.test")
        assert "no active Protocaller account" in await call(1, "search_meetings")
        assert not await pool.fetchval("SELECT count(*) FROM mcp_access WHERE token_digest LIKE 'pcl_%'")
        print("PASS: OAuth, aga and personal tokens; isolation, 2017 search, PKCE, refresh, revoke, block")


async def staging_check():
    conn = await asyncpg.connect(stage_db, command_timeout=10)
    tx = conn.transaction()
    try:
        await tx.start()
        await conn.execute("SET LOCAL search_path = pg_temp, pg_catalog")
        for table in ("users", "sessions", "mcp_access", "meetings", "meeting_participants",
                      "calendar_meeting_links", "meeting_access_grants"):
            await conn.execute(f"CREATE TEMP TABLE {table} (LIKE public.{table} INCLUDING DEFAULTS)")

        class PinnedConnection:
            @asynccontextmanager
            async def acquire(self):
                yield conn

            def __getattr__(self, name):
                return getattr(conn, name)

        connection._pool = PinnedConnection()
        await scenario(connection._pool)
    finally:
        await tx.rollback()
        await conn.close()


async def main():
    schema = "mcp_test_" + secrets.token_hex(8)
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    await conn.execute(f"CREATE SCHEMA {schema}")
    try:
        pool = await asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=3,
                                         server_settings={"search_path": schema})
        connection._pool = pool
        try:
            await pool.execute((Path(connection.__file__).parent / "schema.sql").read_text("utf-8"))
            await scenario(pool)
        finally:
            await connection.close_db()
    finally:
        await conn.execute(f"DROP SCHEMA {schema} CASCADE")
        await conn.close()


if __name__ == "__main__":
    asyncio.run(staging_check() if STAGE else main())
