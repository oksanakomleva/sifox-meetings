"""MCP access: personal OAuth for any agent, personal tokens, aga gateway.

Personal: the user approves an agent in the browser (dynamic registration, S256,
rotating refresh token) or creates a token on the "MCP" page.
aga: a shared service token plus a short-lived HS256 JWT naming the end user.
"""
import base64
import hashlib
import hmac
import html
import re
import secrets
from urllib.parse import parse_qsl, urlencode, urlsplit

from authlib.jose import JsonWebToken
from authlib.jose.errors import JoseError
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer

from config import config
from database import models
from database.connection import get_pool

router = APIRouter(include_in_schema=False)
CHATGPT_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
# Pinned public client metadata: never fetch arbitrary client-supplied URLs.
CHATGPT_CLIENT = "https://chatgpt.com/oauth/client.json"
SCOPE = "meetings:read"
USER_HEADER = "X-Protocaller-User"
SERVICE_ISSUER = "aga"
SERVICE_JWT_MAX_SECONDS = 300
CLOCK_SKEW_SECONDS = 30
ACCESS_SECONDS = 3600
CONNECTION_DAYS = 90  # extended by every refresh
TOKEN_PREFIX = "pcl_"
MAX_TOKENS = 20
RETURN_COOKIE = "mcp_return"  # consent request waiting for sign-in
RETURN_SECONDS = 600
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
# Native agents use their own schemes (cursor://, vscode://); these never belong to one.
BLOCKED_SCHEMES = {"javascript", "data", "vbscript", "file", "blob", "about", "filesystem",
                   "view-source", "ftp", "ws", "wss", "mailto", "tel", "intent"}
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
        CREATE TABLE IF NOT EXISTS mcp_access (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            kind TEXT NOT NULL CHECK (kind IN ('oauth', 'token')),
            name TEXT NOT NULL,
            client_id TEXT,
            redirect_uri TEXT,
            code_digest TEXT UNIQUE,
            challenge TEXT,
            token_digest TEXT UNIQUE,
            token_expires_at TIMESTAMPTZ,
            refresh_digest TEXT UNIQUE,
            spent_refresh_digest TEXT,
            refreshed_at TIMESTAMPTZ,
            expires_at TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_used_at TIMESTAMPTZ
        );
        -- Personal tokens end after this many days without use.
        ALTER TABLE mcp_access ADD COLUMN IF NOT EXISTS idle_days INTEGER;
        UPDATE mcp_access
        SET idle_days = greatest(1, round(extract(epoch FROM expires_at - created_at) / 86400)::int)
        WHERE kind = 'token' AND idle_days IS NULL;
        CREATE INDEX IF NOT EXISTS mcp_access_user ON mcp_access(user_id);
        CREATE INDEX IF NOT EXISTS mcp_access_spent ON mcp_access(spent_refresh_digest);
    """)


# ── Discovery ────────────────────────────────────────────────────────────────

@router.get("/.well-known/oauth-protected-resource/mcp")
@router.get("/.well-known/oauth-protected-resource")
async def protected_resource():
    return {"resource": resource(), "authorization_servers": [issuer()],
            "scopes_supported": [SCOPE], "bearer_methods_supported": ["header"]}


@router.get("/.well-known/oauth-authorization-server/mcp")
@router.get("/.well-known/oauth-authorization-server")
async def metadata():
    return {"issuer": issuer(), "authorization_endpoint": issuer() + "/oauth/authorize",
            "token_endpoint": issuer() + "/oauth/token",
            "registration_endpoint": issuer() + "/oauth/register",
            # URL client IDs would make us fetch client-supplied URLs; agents register instead.
            "client_id_metadata_document_supported": False,
            "authorization_response_iss_parameter_supported": True,
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "response_types_supported": ["code"],
            "token_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256"], "scopes_supported": [SCOPE]}


@router.get("/.well-known/{path:path}")
async def unknown_metadata(path: str):
    # Otherwise the SPA fallback answers 200 with HTML and breaks agents' discovery.
    return JSONResponse({"error": "not_found"}, 404)


# ── Personal OAuth ───────────────────────────────────────────────────────────

def signer(purpose):
    return URLSafeTimedSerializer(config.SECRET_KEY, salt="mcp-" + purpose,
                                  signer_kwargs={"digest_method": hashlib.sha256})


def allowed_redirect(uri):
    """HTTPS, loopback HTTP, or a native application's own scheme."""
    if (not isinstance(uri, str) or not re.fullmatch(r"[\x21-\x7e]{1,500}", uri)
            or re.search(r"[\\#<>\"]", uri)):
        return False
    try:
        parts = urlsplit(uri)
        parts.port
    except ValueError:
        return False
    if "@" in parts.netloc or not re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", uri):
        return False
    if parts.scheme == "https":
        return bool(parts.hostname)
    if parts.scheme == "http":
        return parts.hostname in LOOPBACK
    return parts.scheme not in BLOCKED_SCHEMES


def redirect_matches(uri, registered):
    if uri in registered:
        return True
    # RFC 8252: a native application picks its loopback port at run time.
    parts = urlsplit(uri)
    if parts.scheme != "http" or parts.hostname not in LOOPBACK:
        return False
    return any((r.scheme, r.hostname, r.path, r.query) == (parts.scheme, parts.hostname, parts.path, parts.query)
               for r in map(urlsplit, registered))


@router.post("/oauth/register")
async def register(request: Request):
    # Stateless: the signed client ID carries the metadata, so anonymous calls write nothing.
    try:
        data = await request.json()
    except (ValueError, RecursionError):
        return error()
    uris = data.get("redirect_uris") if isinstance(data, dict) else None
    if (not isinstance(uris, list) or not 1 <= len(uris) <= 10
            or not all(allowed_redirect(uri) for uri in uris) or sum(map(len, uris)) > 1500):
        return error("invalid_redirect_uri")
    name = data.get("client_name")
    name = " ".join(name.split())[:80] if isinstance(name, str) else ""
    client = signer("client").dumps({"n": secrets.token_urlsafe(9), "r": uris, "a": name})
    # Clients asking for a secret are downgraded to public, as RFC 7591 permits.
    return JSONResponse({"client_id": client, "client_name": name, "redirect_uris": uris,
                         "token_endpoint_auth_method": "none", "scope": SCOPE,
                         "grant_types": ["authorization_code", "refresh_token"],
                         "response_types": ["code"]}, 201, headers=PRIVATE)


def client_info(client_id):
    """(self-declared name, redirect URIs) or None."""
    if client_id == CHATGPT_CLIENT:
        return "ChatGPT", [CHATGPT_REDIRECT]
    try:
        data = signer("client").loads(client_id or "")
    except BadSignature:
        return None
    if isinstance(data, str):  # registered during the ChatGPT-only pilot
        return "ChatGPT", [CHATGPT_REDIRECT]
    return data["a"], data["r"]


def resource_ok(value):
    # Agents on older MCP revisions omit the parameter; the token is bound to us anyway.
    return value is None or value.rstrip("/") == resource()


def scope_ok(value):
    scopes = set((value or SCOPE).split())
    return SCOPE in scopes and scopes <= {SCOPE, "offline_access"}


def valid_request(q):
    client = client_info(q.get("client_id"))
    uri = q.get("redirect_uri", "")
    return bool(client and allowed_redirect(uri) and redirect_matches(uri, client[1])
                and q.get("response_type") == "code"
                and resource_ok(q.get("resource")) and scope_ok(q.get("scope"))
                and q.get("code_challenge_method") == "S256"
                and re.fullmatch(r"[A-Za-z0-9_-]{43}", q.get("code_challenge", ""))
                and len(q.get("state", "")) <= 2048)


async def browser_session(request):
    sid = request.cookies.get("session")
    if sid and not request.cookies.get("preview"):
        session = await models.get_session(sid)
        if session and session.get("is_active") and not session.get("is_preview"):
            return session
    return None


def sign_in_first(request):
    """Send a signed-out user to the login page, remembering this consent request."""
    if request.cookies.get("preview"):
        return HTMLResponse("""<!doctype html><html lang=ru><meta charset=utf-8>
            <meta name="viewport" content="width=device-width,initial-scale=1">
            <h2>Протоколлер</h2>
            <p>Сейчас включён режим предпросмотра, в нём подключать агентов нельзя.
            <a href="/api/auth/exit-preview">Выйти из него и продолжить</a></p></html>""", headers=PRIVATE)
    return RedirectResponse("/login", 303, headers=PRIVATE)


def remember(request, response):
    query = urlencode(request.query_params.multi_items())
    if len(query) <= 3800:  # browsers drop cookies over 4 KB; the user then just retries
        response.set_cookie(RETURN_COOKIE, query, max_age=RETURN_SECONDS, path="/", httponly=True,
                            samesite="lax", secure=issuer().startswith("https"))
    return response


async def resume(request):
    """Every sign-in ends at "/": continue the remembered consent request from there."""
    query = request.cookies.get(RETURN_COOKIE)
    if not query or not await browser_session(request):
        return None
    response = RedirectResponse("/oauth/authorize?" + query, 303, headers=PRIVATE)
    response.delete_cookie(RETURN_COOKIE, path="/")
    return response


def destination(uri):
    parts = urlsplit(uri)
    if parts.scheme == "https":
        return "сайт " + parts.netloc
    if parts.scheme == "http":
        return "программа на этом компьютере"
    return f"приложение {parts.scheme}://"


@router.get("/oauth/authorize")
async def authorize(request: Request):
    q = request.query_params
    if len(q.multi_items()) != len(q) or not valid_request(q):
        return error()
    session = await browser_session(request)
    if not session:
        return remember(request, sign_in_first(request))
    name = client_info(q["client_id"])[0] or "ИИ-агент"
    ticket = signer("consent").dumps([digest(session["id"]), q["client_id"], q["redirect_uri"],
                                      q["code_challenge"], q.get("state", "")])
    return HTMLResponse(f"""<!doctype html><html lang=ru><meta charset=utf-8>
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <h2>Подключить «{html.escape(name)}» к Протоколлеру?</h2>
        <p>{html.escape(urlsplit(issuer()).netloc)} · {html.escape(session["email"])}</p>
        <p>Доступ получит: <b>{html.escape(destination(q["redirect_uri"]))}</b>.
        Название агент указал сам, поэтому проверьте этот адрес. Разрешайте,
        только если вы сами начали подключение.</p>
        <p>Агент сможет искать доступные вам завершённые встречи, читать протоколы
        и фрагменты расшифровок. Без записи и изменений.</p>
        <p>Доступ продлевается, пока агентом пользуются, и отключается после
        {CONNECTION_DAYS} дней без использования. Отключить его раньше можно
        в Протоколлере на странице «MCP». Выход из аккаунта его не отключает.</p>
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
        fingerprint, client, redirect, challenge, state = signer("consent").loads(
            data.get("ticket", ""), max_age=300)
    except (BadSignature, ValueError):
        return error()
    if not session or fingerprint != digest(session["id"]):
        return error()
    result = {"iss": issuer(), **({"state": state} if state else {})}
    if data.get("decision") != "allow":
        result["error"] = "access_denied"
    else:
        code = secrets.token_urlsafe(32)
        pool = await get_pool()
        await pool.execute("DELETE FROM mcp_access WHERE expires_at <= NOW()")
        await pool.execute("""
            INSERT INTO mcp_access (user_id, kind, name, client_id, redirect_uri,
                                    code_digest, challenge, expires_at)
            VALUES ($1, 'oauth', $2, $3, $4, $5, $6, NOW() + interval '90 seconds')
        """, session["user_id"], client_info(client)[0] or "ИИ-агент", client, redirect,
            digest(code), challenge)
        result["code"] = code
    joiner = "&" if urlsplit(redirect).query else "?"
    return RedirectResponse(redirect + joiner + urlencode(result), 303, headers=PRIVATE)


@router.post("/oauth/token")
async def exchange(request: Request):
    data = await form(request)
    if not resource_ok(data.get("resource")) or not scope_ok(data.get("scope")):
        return error()
    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    pool = await get_pool()
    if data.get("grant_type") == "authorization_code":
        verifier = data.get("code_verifier", "")
        if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
            return error()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        # Consume exactly once, including when two requests race.
        valid = await pool.fetchval("""
            UPDATE mcp_access a
            SET code_digest = NULL, challenge = NULL, token_digest = $1, refresh_digest = $2,
                token_expires_at = NOW() + $3 * interval '1 second',
                expires_at = NOW() + $4 * interval '1 day'
            FROM users u
            WHERE a.code_digest = $5 AND a.challenge = $6 AND a.client_id = $7
              AND ($8::text IS NULL OR a.redirect_uri = $8)
              AND a.expires_at > NOW() AND u.id = a.user_id AND u.is_active RETURNING TRUE
        """, digest(access), digest(refresh), ACCESS_SECONDS, CONNECTION_DAYS,
            digest(data.get("code", "")), challenge, data.get("client_id"), data.get("redirect_uri"))
    elif data.get("grant_type") == "refresh_token":
        old = digest(data.get("refresh_token", ""))
        valid = await pool.fetchval("""
            UPDATE mcp_access a
            SET token_digest = $1, refresh_digest = $2, spent_refresh_digest = a.refresh_digest,
                refreshed_at = NOW(), token_expires_at = NOW() + $3 * interval '1 second',
                expires_at = NOW() + $4 * interval '1 day'
            FROM users u
            WHERE a.refresh_digest = $5 AND a.client_id = $6
              AND a.expires_at > NOW() AND u.id = a.user_id AND u.is_active RETURNING TRUE
        """, digest(access), digest(refresh), ACCESS_SECONDS, CONNECTION_DAYS, old, data.get("client_id"))
        if not valid:
            # A spent token coming back means it leaked: end the connection. The first
            # minute is spared because parallel agent processes race to refresh.
            await pool.execute("""
                DELETE FROM mcp_access WHERE spent_refresh_digest = $1
                AND refreshed_at < NOW() - interval '1 minute'
            """, old)
    else:
        return error("unsupported_grant_type")
    if not valid:
        return error("invalid_grant")
    return JSONResponse({"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_SECONDS,
                         "refresh_token": refresh, "scope": SCOPE}, headers=PRIVATE)


# ── Connections page: personal tokens and revocation ─────────────────────────

async def list_connections(user_id):
    pool = await get_pool()
    return await pool.fetch("""
        SELECT id, kind, name, created_at, last_used_at, expires_at FROM mcp_access
        WHERE user_id = $1 AND token_digest IS NOT NULL AND expires_at > NOW()
        ORDER BY created_at DESC, id DESC
    """, user_id)


async def create_token(user_id, name, days):
    """The plain token is returned once; only its digest is stored."""
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    pool = await get_pool()
    row = await pool.fetchrow("""
        INSERT INTO mcp_access (user_id, kind, name, token_digest, idle_days, token_expires_at, expires_at)
        SELECT $1, 'token', $2, $3, $4::int, NOW() + $4 * interval '1 day', NOW() + $4 * interval '1 day'
        WHERE (SELECT count(*) FROM mcp_access
               WHERE user_id = $1 AND kind = 'token' AND expires_at > NOW()) < $5
        RETURNING id, kind, name, created_at, last_used_at, expires_at
    """, user_id, name, digest(token), days, MAX_TOKENS)
    return (token, row) if row else None


async def revoke_connection(user_id, connection_id):
    pool = await get_pool()
    return await pool.fetchval(
        "DELETE FROM mcp_access WHERE id = $1 AND user_id = $2 RETURNING TRUE", connection_id, user_id)


# ── Who is calling /mcp ──────────────────────────────────────────────────────

class BadUserToken(Exception):
    """The gateway is genuine, but the end user it names cannot be trusted."""


def service_enabled():
    token, secret = config.MCP_AGA_TOKEN, config.MCP_AGA_JWT_SECRET
    return len(token) >= 32 and len(secret) >= 32 and token != secret


def service_email(assertion):
    try:
        claims = JsonWebToken(["HS256"]).decode(assertion, config.MCP_AGA_JWT_SECRET, claims_options={
            "iss": {"essential": True, "value": SERVICE_ISSUER},
            "aud": {"essential": True, "value": resource()},
            "iat": {"essential": True}, "exp": {"essential": True}, "email": {"essential": True},
        })
        claims.validate(leeway=CLOCK_SKEW_SECONDS)
        lifetime = claims["exp"] - claims["iat"]
        email = claims["email"].strip().lower()
    except (JoseError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise BadUserToken(f"{USER_HEADER} rejected: {getattr(exc, 'error', None) or 'malformed token'}") from None
    if not 0 < lifetime <= SERVICE_JWT_MAX_SECONDS:
        raise BadUserToken(f"{USER_HEADER} rejected: exp must be at most {SERVICE_JWT_MAX_SECONDS}s after iat")
    return email


async def authenticate(request):
    """(channel, user), or None without valid credentials.

    channel "aga" may come with user None: no such active account.
    """
    headers = request.headers.getlist("authorization")
    match = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{32,128})", headers[0], re.I) if len(headers) == 1 else None
    if not match:
        return None
    pool = await get_pool()
    if service_enabled() and hmac.compare_digest(match[1], config.MCP_AGA_TOKEN):
        assertions = request.headers.getlist(USER_HEADER)
        if len(assertions) != 1:
            raise BadUserToken(f"{USER_HEADER} header is required: the service token alone names no user")
        return "aga", await pool.fetchrow(
            "SELECT id, email FROM users WHERE email = $1 AND is_active", service_email(assertions[0]))
    # Use extends a personal token; OAuth connections are extended by their refresh.
    user = await pool.fetchrow("""
        UPDATE mcp_access a
        SET last_used_at = NOW(),
            token_expires_at = CASE WHEN a.kind = 'token'
                THEN NOW() + a.idle_days * interval '1 day' ELSE a.token_expires_at END,
            expires_at = CASE WHEN a.kind = 'token'
                THEN NOW() + a.idle_days * interval '1 day' ELSE a.expires_at END
        FROM users u
        WHERE a.token_digest = $1 AND a.token_expires_at > NOW() AND a.expires_at > NOW()
          AND u.id = a.user_id AND u.is_active
        RETURNING u.id, u.email, a.kind
    """, digest(match[1]))
    return (user["kind"], user) if user else None
