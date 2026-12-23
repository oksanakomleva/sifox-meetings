"""MCP contract; e2e/mcp_local.py exercises actual PostgreSQL permissions."""
import time
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from authlib.jose import jwt
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from api import mcp
from auth import deps, mcp as oauth

BASE = "https://stage.example.test"
TOKEN, SECRET = "t" * 43, "s" * 43
USER = {"id": 1, "email": "tester@example.test"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(oauth.config, "BASE_URL", BASE)
    monkeypatch.setattr(oauth.config, "MCP_AGA_TOKEN", TOKEN)
    monkeypatch.setattr(oauth.config, "MCP_AGA_JWT_SECRET", SECRET)
    app = FastAPI()
    app.include_router(mcp.router)
    app.include_router(oauth.router)
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def pool(monkeypatch):
    fake = AsyncMock()
    fake.fetchrow.return_value = None
    monkeypatch.setattr(oauth, "get_pool", AsyncMock(return_value=fake))
    return fake


def rpc(client, method, params=None, **kw):
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method,
                                    "params": params or {}}, **kw)


def assertion(secret=SECRET, alg="HS256", **changes):
    now = int(time.time())
    claims = {"iss": "aga", "aud": BASE + "/mcp", "iat": now, "exp": now + 60,
              "email": "Tester@Example.test", **changes}
    return jwt.encode({"alg": alg}, {k: v for k, v in claims.items() if v is not None}, secret).decode()


def aga(user_token=None, token=TOKEN):
    return {"Authorization": "Bearer " + token, **({oauth.USER_HEADER: user_token} if user_token else {})}


def test_discovery(client, pool):
    assert client.get("/.well-known/oauth-protected-resource/mcp").json()["resource"] == oauth.resource()
    for path in ("", "/mcp"):
        meta = client.get("/.well-known/oauth-authorization-server" + path).json()
        assert meta["code_challenge_methods_supported"] == ["S256"]
        assert "refresh_token" in meta["grant_types_supported"]
    assert client.get("/.well-known/openid-configuration").status_code == 404
    assert client.get("/mcp").status_code == 405


@pytest.mark.parametrize("method", ["initialize", "tools/list", "tools/call"])
def test_agents_are_asked_to_sign_in(client, pool, method):
    client.cookies.set("session", "session")
    r = rpc(client, method, headers={"X-Test-Api-Key": "test"})
    assert r.status_code == 401 and "resource_metadata" in r.headers["www-authenticate"]
    assert "invalid_token" not in r.headers["www-authenticate"]
    r = rpc(client, method, headers={"Authorization": "Bearer " + "x" * 43})
    assert r.status_code == 401 and "invalid_token" in r.headers["www-authenticate"]


def test_personal_access_lists_tools_from_any_origin(client, pool):
    pool.fetchrow.return_value = {**USER, "kind": "token"}
    headers = {"Authorization": "Bearer pcl_" + "x" * 43, "Origin": "vscode-file://vscode-app"}
    assert rpc(client, "initialize", headers=headers).json()["result"]["capabilities"] == {
        "tools": {"listChanged": False}}
    tools = rpc(client, "tools/list", headers=headers).json()["result"]["tools"]
    assert {t["name"] for t in tools} == {"search_meetings", "get_protocol", "get_transcript_excerpt"}
    assert all(t["annotations"]["readOnlyHint"] and t["securitySchemes"][0]["type"] == "oauth2" for t in tools)


@pytest.mark.parametrize("name, args", [
    ("search_meetings", {"user_id": 123}), ("search_meetings", {"limit": 21}),
    ("search_meetings", {"start_from": "2017-01-01"}),
    ("search_meetings", {"start_from": "2026-01-01T00:00:00Z", "start_to": "2017-01-01T00:00:00Z"}),
    ("get_protocol", {"meeting_id": "invalid"}),
    ("get_transcript_excerpt", {"meeting_id": str(uuid4()), "size": 1501}),
])
def test_rejected_arguments(client, monkeypatch, name, args):
    monkeypatch.setattr(oauth, "authenticate", AsyncMock(return_value=("token", USER)))
    response = rpc(client, "tools/call", {"name": name, "arguments": args})
    assert response.json()["result"]["content"][0]["text"] == "Invalid arguments"


# ── aga ──────────────────────────────────────────────────────────────────────

SEARCH = {"name": "search_meetings", "arguments": {}}


def test_aga_acts_only_as_the_signed_user(client, pool, monkeypatch):
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(mcp.models, "get_meetings_for_user", search, raising=False)
    pool.fetchrow.return_value = {"id": 7, "email": "tester@example.test"}
    r = rpc(client, "tools/call", SEARCH, headers=aga(assertion()))
    assert r.json()["result"]["isError"] is False
    assert pool.fetchrow.await_args.args[1] == "tester@example.test"
    assert search.await_args.args[0] == 7


def test_aga_token_alone_reads_nothing(client, pool):
    assert len(rpc(client, "tools/list", headers=aga()).json()["result"]["tools"]) == 3
    r = rpc(client, "tools/call", SEARCH, headers=aga())
    assert r.status_code == 401 and r.json()["error"] == "invalid_user_token"
    pool.fetchrow.assert_not_awaited()


def test_aga_unknown_user_gets_a_readable_answer(client, pool):
    result = rpc(client, "tools/call", SEARCH, headers=aga(assertion())).json()["result"]
    assert result["isError"] and "no active Protocaller account" in result["content"][0]["text"]


@pytest.mark.parametrize("bad", [
    lambda: assertion(secret="z" * 43), lambda: assertion(alg="HS512"), lambda: "a.b.c", lambda: "junk",
    lambda: assertion(iss="other"), lambda: assertion(aud="https://other.example/mcp"),
    lambda: assertion(exp=int(time.time()) - 120), lambda: assertion(exp=int(time.time()) + 3600),
    lambda: assertion(iat=int(time.time()) + 3600, exp=int(time.time()) + 3660),
    lambda: assertion(exp=None), lambda: assertion(iat=None), lambda: assertion(email=None),
    lambda: assertion(email=["a@b.c"]), lambda: assertion(iss=None), lambda: assertion(aud=None),
    lambda: "eyJhbGciOiJub25lIn0.e30.",
])
def test_aga_rejects_bad_assertions(client, pool, bad):
    r = rpc(client, "tools/call", SEARCH, headers=aga(bad()))
    assert r.status_code == 401 and r.json()["error"] == "invalid_user_token"
    pool.fetchrow.assert_not_awaited()


@pytest.mark.parametrize("token, secret", [("", ""), (TOKEN, ""), ("", SECRET), (TOKEN, TOKEN), ("short", SECRET)])
def test_aga_is_off_unless_fully_configured(client, pool, monkeypatch, token, secret):
    monkeypatch.setattr(oauth.config, "MCP_AGA_TOKEN", token)
    monkeypatch.setattr(oauth.config, "MCP_AGA_JWT_SECRET", secret)
    assert rpc(client, "tools/call", SEARCH, headers=aga(assertion())).status_code == 401
    assert rpc(client, "tools/list", headers=aga()).status_code == 401


# ── Personal OAuth ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("uri, ok", [
    ("https://claude.ai/api/mcp/auth_callback", True), ("http://127.0.0.1:33418/", True),
    ("http://localhost:8080/callback", True), ("http://[::1]:1/cb", True),
    ("cursor://anysphere.cursor-retrieval/oauth/callback", True),
    ("http://evil.example/cb", False), ("javascript:alert(1)", False), ("data:text/html,x", False),
    ("https://user@evil.example/", False), ("https://a.example/#x", False), ("https:///x", False),
    ("https://a.example/\\evil", False), ("//evil.example", False), ("https://a.example:x/", False),
    ("https://a.example/ x", False), ("", False), (None, False),
])
def test_redirect_policy(uri, ok):
    assert oauth.allowed_redirect(uri) is ok


def request_for(client, redirect, **changes):
    reg = client.post("/oauth/register", json={"redirect_uris": [redirect], "client_name": "<b>Agent</b>",
                                              "token_endpoint_auth_method": "client_secret_post"})
    assert reg.status_code == 201 and reg.json()["token_endpoint_auth_method"] == "none"
    params = dict(client_id=reg.json()["client_id"], response_type="code", code_challenge="A" * 43,
                  code_challenge_method="S256", state="test", resource=oauth.resource(), redirect_uri=redirect)
    params.update(changes)
    return {k: v for k, v in params.items() if v is not None}


def test_any_agent_can_ask_but_not_change_its_redirect(client, monkeypatch):
    assert client.post("/oauth/register", json={"redirect_uris": ["http://evil.example"]}).status_code == 400
    session = {"id": "s", "user_id": 1, "email": "tester@example.test", "is_active": True, "is_preview": False}
    monkeypatch.setattr(oauth.models, "get_session", AsyncMock(return_value=session), raising=False)
    client.cookies.set("session", "s")
    params = request_for(client, "https://agent.example/cb")
    for field in ("client_id", "resource", "scope", "code_challenge_method", "response_type"):
        assert client.get("/oauth/authorize", params={**params, field: "invalid"}).status_code == 400
    assert client.get("/oauth/authorize", params={**params, "redirect_uri": "https://evil.example/cb"}).status_code == 400
    page = client.get("/oauth/authorize", params=params).text
    assert "agent.example" in page and "&lt;b&gt;Agent" in page and "<b>Agent" not in page
    # Older agents omit resource/state; native ones choose a port at run time.
    loopback = request_for(client, "http://127.0.0.1/cb", resource=None, state=None)
    page = client.get("/oauth/authorize", params={**loopback, "redirect_uri": "http://127.0.0.1:5123/cb"})
    assert page.status_code == 200 and "ticket" in page.text
    assert client.get("/oauth/authorize", params={**loopback, "redirect_uri": "http://127.0.0.1:5123/other"}).status_code == 400


def test_pilot_chatgpt_clients_keep_working(client):
    legacy = oauth.signer("client").dumps("legacy-nonce")
    for cid in (legacy, oauth.CHATGPT_CLIENT):
        assert oauth.client_info(cid) == ("ChatGPT", [oauth.CHATGPT_REDIRECT])


def test_consent_needs_live_session_and_same_origin(client, pool, monkeypatch):
    params = request_for(client, "https://agent.example/cb?x=1")
    client.cookies.set("session", "s")
    session = {"id": "s", "user_id": 1, "email": "tester@example.test", "is_active": True, "is_preview": True}
    monkeypatch.setattr(oauth.models, "get_session", AsyncMock(return_value=session), raising=False)
    assert "ticket" not in client.get("/oauth/authorize", params=params).text
    session.update(is_preview=False, is_active=False)
    assert "ticket" not in client.get("/oauth/authorize", params=params).text
    session.update(is_active=True)
    page = client.get("/oauth/authorize", params=params).text
    ticket = page.split('name="ticket" value="')[1].split('"')[0]
    assert client.post("/oauth/authorize", data={"decision": "allow", "ticket": ticket}).status_code == 400
    denied = client.post("/oauth/authorize", data={"decision": "deny", "ticket": ticket}, headers={"Origin": BASE})
    query = parse_qs(urlsplit(denied.headers["location"]).query)
    assert query == {"x": ["1"], "iss": [BASE], "state": ["test"], "error": ["access_denied"]}
    pool.execute.assert_not_awaited()


def test_sign_in_returns_to_consent(client, monkeypatch):
    app = client.app

    @app.get("/")
    async def home(request: Request):
        return await oauth.resume(request) or PlainTextResponse("home")

    client = TestClient(app, base_url=BASE, follow_redirects=False)
    get_session = AsyncMock(return_value=None)
    monkeypatch.setattr(oauth.models, "get_session", get_session, raising=False)
    params = request_for(client, "https://agent.example/cb?x=1&y=%D1%8B", state='a;b"c, d+e%')
    assert client.get("/").text == "home"
    bad = client.get("/oauth/authorize", params={**params, "redirect_uri": "https://evil.example/cb"})
    assert bad.status_code == 400 and oauth.RETURN_COOKIE not in client.cookies

    signed_out = client.get("/oauth/authorize", params=params)
    assert (signed_out.status_code, signed_out.headers["location"]) == (303, "/login")
    assert "HttpOnly" in signed_out.headers["set-cookie"] and "Secure" in signed_out.headers["set-cookie"]
    assert client.get("/").text == "home"  # still signed out, keep waiting

    session = {"id": "s", "user_id": 1, "email": "tester@example.test", "is_active": True, "is_preview": False}
    get_session.return_value = session
    client.cookies.set("session", "s")
    back = client.get("/")
    assert back.status_code == 303
    target = urlsplit(back.headers["location"])
    assert (target.netloc, target.path) == ("", "/oauth/authorize")
    assert parse_qs(target.query) == {k: [v] for k, v in params.items()}
    assert "ticket" in client.get(back.headers["location"]).text
    assert client.get("/").text == "home"  # used once

    client.cookies.set("preview", "p")
    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200 and "/api/auth/exit-preview" in page.text
    assert client.get("/").text == "home"
    client.cookies.delete("preview")
    assert client.get("/").status_code == 303


def test_preview_cannot_manage_access(client, pool):
    client.app.dependency_overrides[deps.get_current_user] = lambda: {"user_id": 1, "is_preview": True}
    assert client.get("/api/mcp/connections").status_code == 403
    assert client.post("/api/mcp/tokens", json={"name": "x"}).status_code == 403
    assert client.delete("/api/mcp/connections/1").status_code == 403
