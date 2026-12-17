"""Staging-only OAuth bridge: existing Sifox login, ChatGPT public client, S256."""
import base64
import hashlib
import html
import re
import secrets
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer

from config import config
from database import models
from database.connection import get_pool

router = APIRouter(include_in_schema=False)
REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
# Pinned public client metadata: never fetch arbitrary client-supplied URLs.
CHATGPT_CLIENT = "https://chatgpt.com/oauth/client.json"
SCOPE = "meetings:read"
PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "same-origin",
           "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"}


def issuer():
    return config.BASE_URL.rstrip("/")


def resource():
    return issuer() + "/mcp"


def digest(value: str):
    return hashlib.sha256(value.encode()).hexdigest()


def error(name="invalid_request"):
    return JSONResponse({"error": name}, 400, headers=PRIVATE)


async def init_grants():
    pool = await get_pool()
    await pool.execute("""
        CREATE TABLE IF NOT EXISTS mcp_grants (
            digest TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            client_id TEXT NOT NULL,
            audience TEXT NOT NULL,
            challenge TEXT,
            expires_at TIMESTAMPTZ NOT NULL
        );
        CREATE INDEX IF NOT EXISTS mcp_grants_session ON mcp_grants(session_id);
    """)


@router.get("/.well-known/oauth-protected-resource/mcp")
@router.get("/.well-known/oauth-protected-resource")
async def protected_resource():
    return {"resource": resource(), "authorization_servers": [issuer()],
            "scopes_supported": [SCOPE], "bearer_methods_supported": ["header"]}


@router.get("/.well-known/oauth-authorization-server")
async def metadata():
    return {"issuer": issuer(), "authorization_endpoint": issuer() + "/oauth/authorize",
            "token_endpoint": issuer() + "/oauth/token",
            "registration_endpoint": issuer() + "/oauth/register",
            "client_id_metadata_document_supported": True,
            "authorization_response_iss_parameter_supported": True,
            "grant_types_supported": ["authorization_code"], "response_types_supported": ["code"],
            "token_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256"], "scopes_supported": [SCOPE]}


def signer(purpose):
    return URLSafeTimedSerializer(config.SECRET_KEY, salt="mcp-" + purpose,
                                  signer_kwargs={"digest_method": hashlib.sha256})


@router.post("/oauth/register")
async def register(request: Request):
    # No client-controlled callbacks, logos, names, URLs or DB writes.
    try:
        data = await request.json()
    except (ValueError, RecursionError):
        return error()
    if not isinstance(data, dict) or data.get("redirect_uris") != [REDIRECT]:
        return error("invalid_redirect_uri")
    if data.get("token_endpoint_auth_method", "none") != "none":
        return error("invalid_client_metadata")
    client = signer("client").dumps(secrets.token_urlsafe(16))
    return JSONResponse({"client_id": client, "redirect_uris": [REDIRECT],
                         "token_endpoint_auth_method": "none", "scope": SCOPE,
                         "grant_types": ["authorization_code"], "response_types": ["code"]},
                        201, headers=PRIVATE)


def valid_request(q):
    try:
        if q.get("client_id") != CHATGPT_CLIENT:
            signer("client").loads(q.get("client_id", ""))
    except BadSignature:
        return False
    return (q.get("redirect_uri") == REDIRECT and q.get("response_type") == "code"
            and q.get("resource") == resource() and q.get("scope", SCOPE) == SCOPE
            and q.get("code_challenge_method") == "S256"
            and re.fullmatch(r"[A-Za-z0-9_-]{43}", q.get("code_challenge", ""))
            and 0 < len(q.get("state", "")) <= 2048)


async def browser_session(request):
    sid = request.cookies.get("session")
    if sid and not request.cookies.get("preview"):
        session = await models.get_session(sid)
        if session and session.get("is_active") and not session.get("is_preview"):
            return session
    return None


@router.get("/oauth/authorize")
async def authorize(request: Request):
    q = request.query_params
    if len(q.multi_items()) != len(q) or not valid_request(q):
        return error()
    session = await browser_session(request)
    if not session:
        return HTMLResponse("""<!doctype html><html lang=ru><meta charset=utf-8>
            <h2>Протоколлер · staging</h2>
            <p>Выйдите из режима предпросмотра и <a href="/login" target="_blank"
            rel="noopener noreferrer">войдите в Протоколлер</a> в новой вкладке.</p>
            Затем вернитесь сюда и обновите страницу.</html>""", headers=PRIVATE)
    ticket = signer("consent").dumps([digest(session["id"]), q["client_id"],
                                      q["code_challenge"], q["state"]])
    return HTMLResponse(f"""<!doctype html><html lang=ru><meta charset=utf-8>
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <h2>Подключить Протоколлер к ChatGPT?</h2>
        <p>Staging · {html.escape(session["email"])}</p>
        <p>На час разрешить ChatGPT искать доступные вам завершённые встречи,
        читать протоколы и фрагменты расшифровок. Без записи и изменений.
        Выход из этого аккаунта прервёт доступ.</p>
        <form method="post" action="/oauth/authorize">
        <input type="hidden" name="ticket" value="{html.escape(ticket)}">
        <button name="decision" value="allow">Разрешить чтение</button>
        <button name="decision" value="deny">Отказать</button></form></html>""", headers=PRIVATE)


async def form(request):
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        return {}
    try:
        items = parse_qsl((await request.body()).decode(), max_num_fields=20, keep_blank_values=True)
    except ValueError:
        return {}
    return dict(items) if len(items) == len(dict(items)) else {}


@router.post("/oauth/authorize")
async def consent(request: Request):
    if request.headers.get("origin") != issuer():
        return error()
    session = await browser_session(request)
    data = await form(request)
    try:
        fingerprint, client, challenge, state = signer("consent").loads(data.get("ticket", ""), max_age=300)
    except BadSignature:
        return error()
    if not session or fingerprint != digest(session["id"]):
        return error()
    result = {"iss": issuer(), "state": state}
    if data.get("decision") != "allow":
        result["error"] = "access_denied"
    else:
        code = secrets.token_urlsafe(32)
        pool = await get_pool()
        await pool.execute("DELETE FROM mcp_grants WHERE expires_at <= NOW()")
        await pool.execute("""
            INSERT INTO mcp_grants (digest, session_id, client_id, audience, challenge, expires_at)
            VALUES ($1, $2, $3, $4, $5, NOW() + interval '90 seconds')
        """, digest(code), session["id"], client, resource(), challenge)
        result["code"] = code
    return RedirectResponse(REDIRECT + "?" + urlencode(result), 303, headers=PRIVATE)


@router.post("/oauth/token")
async def exchange(request: Request):
    data = await form(request)
    verifier = data.get("code_verifier", "")
    if (data.get("grant_type") != "authorization_code" or data.get("redirect_uri") != REDIRECT
            or data.get("resource") != resource() or data.get("scope", SCOPE) != SCOPE
            or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)):
        return error()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    token = secrets.token_urlsafe(32)
    pool = await get_pool()
    # Consume exactly once, including when two requests race.
    valid = await pool.fetchval("""
        UPDATE mcp_grants g SET digest = $1, challenge = NULL, expires_at = NOW() + interval '1 hour'
        FROM sessions s JOIN users u ON u.id = s.user_id
        WHERE g.digest = $2 AND g.challenge = $3 AND g.client_id = $4 AND g.audience = $5
          AND s.id = g.session_id AND NOT s.is_preview AND u.is_active
          AND s.expires_at > NOW() AND g.expires_at > NOW() RETURNING TRUE
    """, digest(token), digest(data.get("code", "")), challenge, data.get("client_id"), resource())
    if not valid:
        return error("invalid_grant")
    return JSONResponse({"access_token": token, "token_type": "Bearer", "expires_in": 3600,
                         "scope": SCOPE}, headers=PRIVATE)


async def principal(request):
    headers = request.headers.getlist("authorization")
    match = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{43})", headers[0], re.I) if len(headers) == 1 else None
    if not match:
        return None
    pool = await get_pool()
    return await pool.fetchrow("""
        SELECT u.id, u.email FROM mcp_grants g
        JOIN sessions s ON s.id = g.session_id JOIN users u ON u.id = s.user_id
        WHERE g.digest = $1 AND g.challenge IS NULL AND g.audience = $2
          AND g.expires_at > NOW() AND s.expires_at > NOW() AND NOT s.is_preview AND u.is_active
    """, digest(match[1]), resource())
