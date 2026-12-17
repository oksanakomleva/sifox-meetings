"""MCP staging contract; e2e/mcp_local.py exercises actual PostgreSQL permissions."""
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import mcp
from auth import mcp as oauth


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(oauth.config, "BASE_URL", "https://stage.example.test")
    app = FastAPI()
    app.include_router(mcp.router)
    app.include_router(oauth.router)
    return TestClient(app)


def rpc(client, method, params=None, **kw):
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method,
                                    "params": params or {}}, **kw)


def test_discovery(client):
    assert client.get("/.well-known/oauth-protected-resource/mcp").json()["resource"] == oauth.resource()
    assert client.get("/.well-known/oauth-authorization-server").json()["code_challenge_methods_supported"] == ["S256"]
    assert client.get("/mcp").status_code == 405
    assert rpc(client, "initialize").json()["result"]["capabilities"] == {"tools": {"listChanged": False}}
    tools = rpc(client, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in tools} == {"search_meetings", "get_protocol", "get_transcript_excerpt"}
    assert all(t["annotations"]["readOnlyHint"] and t["securitySchemes"][0]["type"] == "oauth2" for t in tools)
    assert rpc(client, "tools/call", headers={"origin": "https://bad.invalid"}).status_code == 403
    client.cookies.set("session", "session")
    r = rpc(client, "tools/call", headers={"X-Test-Api-Key": "test"})
    assert r.status_code == 401 and "resource_metadata" in r.headers["www-authenticate"]


@pytest.mark.parametrize("name, args", [
    ("search_meetings", {"user_id": 123}), ("search_meetings", {"limit": 21}),
    ("search_meetings", {"start_from": "2017-01-01"}),
    ("search_meetings", {"start_from": "2026-01-01T00:00:00Z", "start_to": "2017-01-01T00:00:00Z"}),
    ("get_protocol", {"meeting_id": "invalid"}),
    ("get_transcript_excerpt", {"meeting_id": str(uuid4()), "size": 1501}),
])
def test_rejected_arguments(client, monkeypatch, name, args):
    monkeypatch.setattr(oauth, "principal", AsyncMock(return_value={"id": 1, "email": "tester@example.test"}))
    response = rpc(client, "tools/call", {"name": name, "arguments": args})
    assert response.json()["result"]["content"][0]["text"] == "Invalid arguments"


def test_redirect_preview_and_consent(client, monkeypatch):
    bad = {"redirect_uris": [oauth.REDIRECT + ".bad"]}
    assert client.post("/oauth/register", json=bad).status_code == 400
    cid = client.post("/oauth/register", json={"redirect_uris": [oauth.REDIRECT]}).json()["client_id"]
    params = dict(client_id=cid, response_type="code", code_challenge="A"*43,
                  code_challenge_method="S256", state="test", resource=oauth.resource(), redirect_uri=oauth.REDIRECT)
    for field in ("client_id", "redirect_uri", "resource", "scope", "code_challenge_method"):
        assert client.get("/oauth/authorize", params={**params, field: "invalid"}).status_code == 400
    client.cookies.set("session", "test")
    session = {"is_active": True, "is_preview": True}
    monkeypatch.setattr(oauth.models, "get_session", AsyncMock(return_value=session), raising=False)
    assert "ticket" not in client.get("/oauth/authorize", params=params).text
    session.update(is_preview=False, is_active=False)
    assert "ticket" not in client.get("/oauth/authorize", params=params).text
    assert client.post("/oauth/authorize", data={"decision": "allow"}).status_code == 400
