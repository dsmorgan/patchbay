"""Authentication for the web UI.

Three modes (PATCHBAY_AUTH): none (default), password (one shared secret),
oidc (authorization-code flow against a generic OAuth2/OIDC provider).
patchbay is read-only, so this is a gate, not an identity system: no user
table, no roles. Sessions are HMAC-signed cookies; the signing secret is
auto-generated and persisted in the DB unless PATCHBAY_SESSION_SECRET is set.
Each session carries a fingerprint of the auth settings it was issued under,
so changing the mode, the password, or the OIDC provider ends it, and so
does Sign out everywhere, which replaces the stored session generation. Each
also carries its issue time, so a shorter lifetime ends the older ones at
once (#531).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import math
import secrets
import sqlite3
import time
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from . import access, db, mcp_token, setup_restore, wizard
from .config import Settings

PBKDF2_ITERATIONS = 260_000
SESSION_COOKIE = "patchbay_session"
STATE_COOKIE = "patchbay_oidc_state"

# paths reachable without a session (login flow itself, the /healthz probe,
# and static assets). The Host allowlist still applies to every one of them.
PUBLIC_PATHS = {"/login", "/logout", "/auth/oidc/login", "/auth/oidc/callback",
                "/healthz"}
PUBLIC_PREFIXES = ("/static/",)

# Hosts every deployment answers to whatever PATCHBAY_ALLOWED_HOSTS says:
# local use, and a healthcheck that probes the container from inside.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# The sign-in page shows only these messages, chosen by a code in ?error=.
# Free text from the query string would let any link put words on the page.
LOGIN_ERRORS = {
    "password": "Wrong password.",
    "busy": "Too many sign-in attempts. Try again in a minute.",
    "incomplete": "Sign-in wasn't completed.",
    "idp": "The identity provider is unreachable.",
    "noclaim": "The identity provider's response had no identity claim.",
    "unverified": "The identity provider hasn't verified this email address.",
    "denied": "This account isn't on the allowed list.",
}

# Notes, not errors, by code for the same reason: what just happened.
LOGIN_NOTES = {
    "everywhere": "Every sign-in has ended, this one too. Sign in again.",
}

# The setup page shows only these messages, by code, for the same reason.
SETUP_ERRORS = {
    "code": "That setup code is wrong.",
    "busy": "Too many attempts. Try again in a minute.",
    "mismatch": "The two passwords differ.",
    "short": f"The password needs at least {access.MIN_LENGTH} characters.",
    "long": f"The password can have at most {access.MAX_LENGTH} characters.",
}

# Brute-force brake for password sign-in: a failed attempt answers after
# LOGIN_DELAY seconds, and attempts start at most one per LOGIN_DELAY across
# the process. Both waits are awaited, never slept, so the rest of the UI
# stays responsive. Attempts that would queue longer than LOGIN_QUEUE_MAX
# are turned away without hashing.
LOGIN_DELAY = 0.6
LOGIN_QUEUE_MAX = 10.0
_login_next_slot = 0.0

# The largest sign-in or setup form, read before anyone is signed in. Room for
# the longest password in two fields, each character percent-encoded, and for
# the longest address to go back to after sign-in.
AUTH_FORM_MAX = 64 * 1024
FORM_TOO_LARGE = "The form is too large."

log = logging.getLogger(__name__)


# --- password hashing --------------------------------------------------------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iters, salt_hex, digest_hex = stored.split("$")
        if scheme != "pbkdf2":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, AttributeError):
        return False


def check_password(settings: Settings, candidate: str) -> bool:
    if settings.password_hash:
        return verify_password(candidate, settings.password_hash)
    if settings.password_plain:
        return hmac.compare_digest(candidate.encode(), settings.password_plain.encode())
    return False


# --- signed session tokens ---------------------------------------------------

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


_secret_cache: dict[str, bytes] = {}


def session_secret(settings: Settings) -> bytes:
    """The signing secret: explicit env value, else one generated once and
    persisted in the DB so sessions survive restarts with zero config."""
    if settings.session_secret:
        return settings.session_secret.encode()
    cached = _secret_cache.get(settings.db_path)
    if cached:
        return cached
    with db.connect(settings.db_path) as conn:
        db.init(conn)
        row = conn.execute(
            "SELECT value FROM app_state WHERE key = 'session_secret'").fetchone()
        if row:
            secret = row["value"].encode()
        else:
            generated = secrets.token_hex(32)
            # a concurrent first request may have raced us there — theirs wins
            conn.execute(
                "INSERT INTO app_state (key, value) VALUES ('session_secret', ?) "
                "ON CONFLICT(key) DO NOTHING", (generated,))
            secret = conn.execute(
                "SELECT value FROM app_state WHERE key = 'session_secret'"
            ).fetchone()["value"].encode()
    _secret_cache[settings.db_path] = secret
    return secret


def make_token(secret: bytes, identity: str, hours: float,
               kind: str = "session", fp: str | None = None) -> str:
    """kind domain-separates token types: the OIDC state cookie is handed to
    UNAUTHENTICATED visitors, so a state token must never verify as a session
    token (same secret, so the type has to live in the signed claims).
    fp, when given, is the auth-settings fingerprint the token is bound to."""
    now = time.time()
    claims = {"sub": identity, "use": kind, "iat": int(now),
              "exp": int(now + hours * 3600)}
    if fp is not None:
        claims["fp"] = fp
    return _sign(secret, claims)


def _sign(secret: bytes, claims: dict) -> str:
    payload = _b64(json.dumps(claims).encode())
    sig = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def read_token(secret: bytes, token: str | None,
               kind: str = "session", fp: str | None = None) -> str | None:
    """Return the identity if the token is genuine, unexpired, of the
    expected kind, and (when fp is given) issued under that fingerprint,
    else None."""
    claims = read_claims(secret, token, kind, fp)
    return None if claims is None else claims["sub"]


def read_claims(secret: bytes, token: str | None,
                kind: str = "session", fp: str | None = None) -> dict | None:
    """read_token's checks, returning all the claims; the identity in "sub"
    is a str."""
    if not token or "." not in token:
        return None
    payload, _, sig = token.rpartition(".")
    expect = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    # bytes, not str: compare_digest raises TypeError on a non-ASCII str,
    # and a cookie is whatever the client sent
    if not hmac.compare_digest(sig.encode(), expect.encode()):
        return None
    try:
        claims = json.loads(_unb64(payload))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(claims, dict):
        return None
    exp = claims.get("exp", 0)
    if not _is_time(exp) or exp < time.time() or claims.get("use") != kind:
        return None
    if fp is not None and claims.get("fp") != fp:
        return None
    return claims if isinstance(claims.get("sub"), str) else None


def _is_time(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


# How far ahead of this clock a session's issue time may be: a clock that
# stepped back a little since must not sign everyone out, and one that ran
# far ahead must not leave tokens that outlive the lifetime once it's fixed.
CLOCK_SLACK_S = 300


def session_current(claims: dict, hours: float, now: float | None = None,
                    not_before: float = 0) -> bool:
    """Whether a session is within the sign-in lifetime in force now (#531),
    not only its own expiry, so a shorter lifetime ends older sessions at
    once, and was issued after `not_before`, the cutoff that shortening the
    lifetime on Settings stores, so raising it again revives none of them.
    A session issued before 0.44.0 has no issue time: its own expiry, which
    read_claims checked, is its limit, until a cutoff exists, which it can't
    be shown to meet."""
    if "iat" not in claims:
        return not not_before
    iat = claims["iat"]
    now = time.time() if now is None else now
    return (_is_time(iat) and iat >= not_before and iat <= now + CLOCK_SLACK_S
            and now - iat < hours * 3600)


def auth_fingerprint(settings: Settings, secret: bytes) -> str:
    """A digest of the settings that decide who may sign in. A session
    minted under other settings no longer verifies, so changing the mode,
    rotating the password, or pointing at another OIDC provider or claim
    signs everyone out. Keyed with the session secret: the token payload is
    readable by whoever holds the cookie, and a plain hash of a plain-text
    password would be a free offline guessing target. The OIDC allowlist is
    left out on purpose: authenticated_identity re-checks it per request,
    so removing someone ends their session while adding someone ends none.
    So is the lifetime: authenticated_identity checks each session's age
    against it instead, so changing it signs out no one within it."""
    material = [settings.auth_mode]
    if settings.auth_mode == "password":
        material += [settings.password_hash or "", settings.password_plain or ""]
    elif settings.auth_mode == "oidc":
        material += [settings.oidc_auth_url or "", settings.oidc_token_url or "",
                     settings.oidc_userinfo_url or "", settings.oidc_client_id or "",
                     settings.oidc_identity_path]
    # Sign out everywhere (#531): only once it has run, so that sessions from
    # before it existed keep their fingerprint
    if settings.session_generation:
        material.append({"generation": settings.session_generation})
    return hmac.new(secret, b"auth-fingerprint\0" + json.dumps(material).encode(),
                    hashlib.sha256).hexdigest()[:32]


def session_token(settings: Settings, identity: str) -> str:
    """A session cookie value for identity under the current auth settings."""
    secret = session_secret(settings)
    return make_token(secret, identity, settings.session_hours,
                      fp=auth_fingerprint(settings, secret))


def _cookie_secure(request: Request) -> bool:
    return (request.headers.get("x-forwarded-proto", request.url.scheme)) == "https"


def served_over_https(request: Request, settings: Settings) -> bool:
    """Whether this request reached patchbay over HTTPS: its own TLS, or a
    proxy that says so. For warnings only: a client can send the header."""
    return (settings.tls_mode == "direct" or request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https")


def set_session(response: Response, request: Request, settings: Settings,
                identity: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        session_token(settings, identity),
        max_age=int(settings.session_hours * 3600),
        httponly=True, samesite="lax", secure=_cookie_secure(request))


# --- request gate ------------------------------------------------------------

def route_path(request: Request) -> str:
    """The path the router matches: the request path without the ASGI
    root_path (uvicorn --root-path, or a parent app's Mount). Starlette's
    request.url.path keeps the prefix, so a gate that read it would judge
    /pb/mcp as some other page while the router served /mcp."""
    path = request.scope["path"]
    root = request.scope.get("root_path", "")
    if root and path.startswith(root) and (len(path) == len(root)
                                           or path[len(root)] == "/"):
        return path[len(root):] or "/"
    return path


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def authenticated_identity(request: Request, settings: Settings) -> str | None:
    if settings.auth_mode == "none":
        return "-"
    secret = session_secret(settings)
    if settings.session_unknown:
        return None     # the generation can't be read: no cookie can be judged
    claims = read_claims(secret, request.cookies.get(SESSION_COOKIE),
                         fp=auth_fingerprint(settings, secret))
    if claims is None or not session_current(claims, settings.session_hours,
                                             not_before=settings.session_not_before):
        return None
    identity = claims["sub"]
    if settings.auth_mode == "oidc" and not oidc_allowed(settings, identity):
        return None  # removed from the allowlist since signing in
    return identity


def _split_host(value: str) -> tuple[str, str | None]:
    """(host, port or None) from a Host-style value, lowercased, trailing
    dot dropped. Handles [v6]:port; a bare v6 literal has no port."""
    v = value.strip().lower()
    if v.startswith("["):
        host, _, rest = v[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    elif v.count(":") == 1:
        host, _, port = v.partition(":")
    else:
        host, port = v, ""
    return host.rstrip("."), port or None


def host_allowed(settings: Settings, value: str) -> bool:
    """Whether a Host (or X-Forwarded-Host) value names this deployment.
    An allowlist entry without a port matches any port; one with :80 or
    :443 also matches a Host without a port, since browsers leave the
    scheme's default port out of the header."""
    host, port = _split_host(value)
    if not host:
        return False
    if host in LOOPBACK_HOSTS:
        return True
    for entry in settings.allowed_hosts or ():
        want_host, want_port = _split_host(entry)
        if host == want_host and (
                want_port in (None, port)
                or (port is None and want_port in ("80", "443"))):
            return True
    return False


def forbid_framing(response: Response) -> None:
    """No page of patchbay belongs in someone else's frame: an open (auth
    none) instance framed by another site could be clicked through."""
    response.headers["X-Frame-Options"] = "DENY"
    csp = response.headers.get("content-security-policy")
    if not csp:
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    elif "frame-ancestors" not in csp:
        response.headers["Content-Security-Policy"] = f"{csp}; frame-ancestors 'none'"


# The MCP endpoint (ADR-0004): its own gate, a static bearer token instead
# of the session cookie. The cookie never opens it, and the token opens
# nothing else.
MCP_PATH = "/mcp"


def is_mcp(path: str) -> bool:
    return path == MCP_PATH or path.startswith(MCP_PATH + "/")


def mcp_token_source(settings: Settings) -> str | None:
    """Which token opens /mcp: "env" while PATCHBAY_MCP_TOKEN is set, which
    wins over a stored token (ADR-0005 amendment), else "stored" for the one
    created on Settings, else None. Reads the database on each request, so a
    new or revoked token applies at once."""
    if settings.mcp_token:
        return "env"
    return "stored" if mcp_token.stored(settings.db_path) else None


def bearer_ok(settings: Settings, header: str | None) -> bool:
    """Whether an Authorization header carries the MCP token, compared in
    constant time like check_password. False when no token is set."""
    if not header:
        return False
    scheme, _, candidate = header.strip().partition(" ")
    if scheme.lower() != "bearer":
        return False
    candidate = candidate.strip()
    if settings.mcp_token:
        return hmac.compare_digest(candidate.encode(), settings.mcp_token.encode())
    held = mcp_token.stored(settings.db_path)
    return held is not None and mcp_token.matches(candidate, held[0])


def refuse(request: Request, text: str, status: int,
           headers: dict[str, str] | None = None) -> Response:
    """A refusal in the shape the caller reads: text for a page load or a form
    post (the browser shows it), JSON `{"detail": ...}` for the script-driven
    POSTs, which read the body with r.json()."""
    form = request.headers.get("content-type", "").startswith(
        ("application/x-www-form-urlencoded", "multipart/form-data"))
    if request.method in ("GET", "HEAD") or form:
        return PlainTextResponse(text, status_code=status, headers=headers)
    return JSONResponse({"detail": text}, status_code=status, headers=headers)


def mcp_gate(request: Request, settings: Settings) -> Response | None:
    """404 while no token is set, so an install that never turned the
    endpoint on shows no sign of it; 401 for a missing or wrong token. Never
    logs the header."""
    if mcp_token_source(settings) is None:
        return Response("Not Found", status_code=404)
    if not bearer_ok(settings, request.headers.get("authorization")):
        return Response("authentication required", status_code=401,
                        headers={"WWW-Authenticate": 'Bearer realm="patchbay"'})
    request.state.auth = "mcp"
    return None


def same_site(request: Request) -> bool:
    """A browser form post carries Origin or Sec-Fetch-Site. The global check
    in `gate` lets a post with neither through, which suits a script on a
    trusted network, and not a route that sets a secret."""
    return bool(request.headers.get("origin")) \
        or request.headers.get("sec-fetch-site") in ("same-origin", "none")


SETUP_PATH = "/setup"
SETUP_RESTORE_PATH = "/setup/restore"   # restore from a backup instead (#360)
SETUP_CODE_PATH = "/setup/restore/code"     # its first step: the setup code alone (#684)


def setup_gate(request: Request, path: str) -> Response | None:
    """Setup mode serves the setup page, its restore, its assets, and
    /healthz, and nothing else: every other page leads to the setup page, and
    /mcp doesn't answer."""
    if path in (SETUP_PATH, SETUP_RESTORE_PATH, SETUP_CODE_PATH, "/healthz") or path.startswith("/static/"):
        request.state.auth = None
        return None
    if is_mcp(path):
        return Response("Not Found", status_code=404)
    if request.method in ("GET", "HEAD"):
        return RedirectResponse(SETUP_PATH, status_code=303)
    return Response("patchbay is waiting for its first password: open /setup",
                    status_code=403)


# Fixed text: it never repeats what the request sent
CROSS_ORIGIN = (
    "cross-origin request rejected: the address in the browser isn't the one that reached "
    "patchbay. Behind a reverse proxy, make the proxy pass on the browser's host name, with "
    "its port if the address has one, in the Host header (in nginx: proxy_set_header Host "
    "$http_host;) or in X-Forwarded-Host.")


def gate(request: Request, settings: Settings) -> Response | None:
    """Middleware body: None = let the request through (request.state.auth is
    set for templates), a Response = intercept with it."""
    # with an allowlist, every host the request names must be on it: Host,
    # and each X-Forwarded-Host hop. Checking only the forwarded one would let
    # a page served from a rebound name set the header itself.
    if settings.allowed_hosts is not None:
        named = [request.headers.get("host", "")] + [
            h for v in request.headers.getlist("x-forwarded-host")
            for h in v.split(",") if h.strip()]
        if not all(host_allowed(settings, h) for h in named):
            return Response("host not allowed", status_code=400)
    # cross-origin writes are rejected in every auth mode: patchbay has no
    # cross-site API consumers, and this closes CSRF (layout reset, poll
    # triggers) even when the UI runs open on a trusted LAN
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        # behind a proxy the browser's Origin carries the PUBLIC host, which
        # arrives in X-Forwarded-Host, not Host — compare against whichever
        # the deployment presents. Each proxy adds a value after the ones it
        # got, so the first is the name in the browser. No page can send that
        # header to another site: a browser asks first, and patchbay never agrees
        forwarded = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
        host = forwarded or request.headers.get("host")
        if origin and (not host or urlsplit(origin).netloc != host):
            return refuse(request, CROSS_ORIGIN, 403)
    path = route_path(request)
    if settings.signin_unreadable and path != "/healthz" and not path.startswith("/static/"):
        # the database holds the answer to "is sign-in on?", and this
        # process has never read it: neither open nor a sign-in page
        return refuse(request, access.unreadable_text(settings.db_path), 503,
                      {"Retry-After": "5"})
    if settings.setup:
        return setup_gate(request, path)
    # /mcp answers to its token in every auth mode, never to the cookie
    if is_mcp(path):
        return mcp_gate(request, settings)
    if settings.auth_mode == "none" or is_public(path):
        request.state.auth = None
        return None
    identity = authenticated_identity(request, settings)
    if identity:
        request.state.auth = identity
        return None
    if path in (SETUP_PATH, SETUP_RESTORE_PATH, SETUP_CODE_PATH):
        # a setup form that another tab left open, after setup is done: on to the
        # home page, which leads to the sign-in page. Nothing runs
        return RedirectResponse("/", status_code=303)
    if settings.session_unknown and request.cookies.get(SESSION_COOKIE):
        # a sign-in that can't be judged yet: wait, rather than ask for
        # another one, which would be judged by a guess
        return refuse(request, access.unreadable_text(settings.db_path), 503,
                      {"Retry-After": "5"})
    if request.method == "GET":
        nxt = quote(str(request.url.path) +
                    (f"?{request.url.query}" if request.url.query else ""))
        return RedirectResponse(f"/login?next={nxt}", status_code=303)
    return Response("authentication required", status_code=401)


def safe_next(raw: str | None) -> str:
    r"""Only same-site relative paths — anything else is an open redirect.
    Rejects // and /\ (browsers normalize backslash to slash)."""
    if raw and raw.startswith("/") and not (len(raw) > 1 and raw[1] in "/\\"):
        return raw
    return "/"


# --- OIDC helpers ------------------------------------------------------------

def redirect_url(request: Request, settings: Settings) -> str:
    if settings.oidc_redirect_url:
        return settings.oidc_redirect_url
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("host", request.url.netloc)
    return f"{scheme}://{host}/auth/oidc/callback"


def claim_path(data: dict, path: str):
    cur = data
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _decode_jwt_claims(token: str) -> dict:
    """Claims of a JWT received directly from the token endpoint over TLS —
    the direct-channel response needs no signature check to be trusted."""
    try:
        return json.loads(_unb64(token.split(".")[1]))
    except (IndexError, ValueError, json.JSONDecodeError):
        return {}


# The back-channel (token and userinfo) uses PATCHBAY_TLS_VERIFY like every
# other outbound call; with it off, the provider's answers are unchecked
OIDC_TLS_WARNING = (
    "PATCHBAY_AUTH=oidc with PATCHBAY_TLS_VERIFY off: sign-in trusts the "
    "identity provider's answers without checking its certificate. Set "
    "PATCHBAY_TLS_VERIFY to 1 or to a CA bundle path.")


def oidc_tls_unverified(settings: Settings) -> bool:
    return settings.auth_mode == "oidc" and settings.tls_verify is False


OIDC_ANYONE_WARNING = (
    "PATCHBAY_AUTH=oidc with no PATCHBAY_OIDC_ALLOWED: every account at the "
    "identity provider can sign in. Set PATCHBAY_OIDC_ALLOWED to the "
    "identities to let in.")


def oidc_anyone(settings: Settings) -> bool:
    return settings.auth_mode == "oidc" and not settings.oidc_allowed


class OIDCRejected(Exception):
    """The provider answered, but its answer can't sign anyone in. code is
    a LOGIN_ERRORS key."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def email_verified(claims: dict) -> bool:
    """The provider vouches for the email claim. A missing claim is not a
    yes. Some providers send the string "true" rather than a boolean."""
    v = claims.get("email_verified")
    return v is True or (isinstance(v, str) and v.strip().lower() == "true")


def oidc_exchange(request: Request, settings: Settings, code: str) -> str:
    """Exchange the auth code; return the identity claim. Raises
    OIDCRejected when there is none, or when it is an email address the
    provider has not marked verified (an unverified email is whatever the
    account holder typed, so it can't be matched against the allowlist)."""
    verify = settings.tls_verify
    with httpx.Client(timeout=15, verify=verify) as client:
        token_resp = client.post(settings.oidc_token_url, data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_url(request, settings),
            "client_id": settings.oidc_client_id,
            "client_secret": settings.oidc_client_secret,
        }, headers={"Accept": "application/json"})
        token_resp.raise_for_status()
        tokens = token_resp.json()
        claims: dict = {}
        if settings.oidc_userinfo_url and tokens.get("access_token"):
            ui = client.get(settings.oidc_userinfo_url, headers={
                "Authorization": f"Bearer {tokens['access_token']}",
                "Accept": "application/json"})
            ui.raise_for_status()
            claims = ui.json()
        elif tokens.get("id_token"):
            claims = _decode_jwt_claims(tokens["id_token"])
    identity = claim_path(claims, settings.oidc_identity_path)
    if not (isinstance(identity, str) and identity):
        raise OIDCRejected("noclaim")
    if settings.oidc_identity_path.strip() == "email" and not email_verified(claims):
        raise OIDCRejected("unverified")
    return identity


def oidc_allowed(settings: Settings, identity: str) -> bool:
    return not settings.oidc_allowed or identity.lower() in settings.oidc_allowed


# --- routes ------------------------------------------------------------------

async def login_slot() -> bool:
    """Wait for this password attempt's turn; False when the queue is too
    long to join. Single-threaded asyncio makes the read-and-reserve of
    the next slot atomic: nothing awaits between them."""
    global _login_next_slot
    now = time.monotonic()
    start = max(now, _login_next_slot)
    if start - now > LOGIN_QUEUE_MAX:
        return False
    _login_next_slot = start + LOGIN_DELAY
    if start > now:
        await asyncio.sleep(start - now)
    return True


async def _read_upload(request: Request, upload) -> None:
    """Feed the request's body to `upload` as it arrives, within the waits of
    setup_restore: the code part within CODE_WAIT, then the rest within
    READ_WAIT, and never IDLE seconds without a byte. Raises Refused (and
    WrongCode) at the first problem, and feeds it no more."""
    def too_slow() -> setup_restore.Refused:
        # without a right code, a stall is a wrong code: the same answer, as late
        return (setup_restore.Refused("The upload stalled or took too long. Try again.")
                if upload.verified else setup_restore.WrongCode())
    started = time.monotonic()
    chunks = request.stream().__aiter__()
    while True:
        limit = setup_restore.READ_WAIT if upload.verified else setup_restore.CODE_WAIT
        left = started + limit - time.monotonic()
        if left <= 0:
            raise too_slow()
        try:
            chunk = await asyncio.wait_for(chunks.__anext__(), min(setup_restore.IDLE, left))
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError:
            raise too_slow() from None
        if chunk:
            upload.received += len(chunk)
            await run_in_threadpool(upload.feed, chunk)


async def _bounded(request: Request, limit: int) -> bytes | None:
    """The request's body, or None for one larger than `limit`: by its
    Content-Length, and while it arrives for one that doesn't say. No more of
    it than that is kept."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        return None
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            return None
    return bytes(body)


async def _read_form(request: Request) -> dict[str, str] | None:
    """The sign-in or setup form, or None for one over AUTH_FORM_MAX. Raises
    ClientDisconnect for one that doesn't all arrive."""
    body = await _bounded(request, AUTH_FORM_MAX)
    if body is None:
        return None
    # a body that isn't UTF-8 is a wrong password, not a server error
    return {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}


async def _read_code_form(request: Request) -> str:
    """The setup code from the restore's first form, or WrongCode for a form
    that is too large or too slow."""
    try:
        body = await asyncio.wait_for(_bounded(request, setup_restore.CODE_FORM_MAX),
                                      setup_restore.CODE_WAIT)
    except asyncio.TimeoutError:
        raise setup_restore.WrongCode() from None
    if body is None:
        raise setup_restore.WrongCode()
    return parse_qs(body.decode("utf-8", "replace")).get("code", [""])[0]


class Refusal(Response):
    """A page that refuses an upload before it has arrived, and ends the
    connection. Closing a connection with bytes unread resets it, and a reset
    throws away what the browser hasn't received yet (#684). So this sends the
    whole page, then reads the upload and throws it away, and only then ends
    the response. It holds a connection, and no thread, lock, or file.

    The limits are setup_restore's: DISCARD_* without a right code, and with
    one (`verified`), those of the upload itself."""
    reading = 0     # refusals without a right code that read now, in this process

    def __init__(self, page: Response, verified: bool) -> None:
        super().__init__(page.body, page.status_code, dict(page.headers))
        self.headers["Connection"] = "close"
        self.verified = verified

    async def __call__(self, scope, receive, send) -> None:
        async def unfinished(message) -> None:
            if message["type"] == "http.response.body":
                message = {**message, "more_body": True}
            await send(message)
        await super().__call__(scope, receive, unfinished)
        if self.verified:
            await self._discard(receive, setup_restore.BODY_MAX, setup_restore.READ_WAIT,
                                setup_restore.IDLE)
        elif Refusal.reading < setup_restore.DISCARD_ATONCE:
            Refusal.reading += 1
            try:
                await self._discard(receive, setup_restore.DISCARD_MAX, setup_restore.DISCARD_WAIT,
                                    setup_restore.DISCARD_IDLE)
            finally:
                Refusal.reading -= 1
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    @staticmethod
    async def _discard(receive, size: int, wait: float, idle: float) -> None:
        until = time.monotonic() + wait
        while size > 0 and (left := until - time.monotonic()) > 0:
            try:
                message = await asyncio.wait_for(receive(), min(idle, left))
            except asyncio.TimeoutError:
                return
            size -= len(message.get("body", b""))
            if message["type"] != "http.request" or not message.get("more_body"):
                return


def _setup_redirect(error: str) -> Response:
    resp = RedirectResponse(f"{SETUP_PATH}?error={error}", status_code=303)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def build_router(templates, get_settings) -> APIRouter:
    """Login/logout/OIDC routes. get_settings is a callable so the web app
    controls settings lifetime (fresh per request keeps tests simple)."""
    router = APIRouter()

    def setup_response(request: Request, status: int = 200, **context) -> Response:
        resp = templates.TemplateResponse(request, "setup.html", {
            "min_length": access.MIN_LENGTH, "plain_http": not _cookie_secure(request),
            "backup_max_gib": setup_restore.BACKUP_MAX // 1024 ** 3, **context},
            status_code=status)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def login_response(request: Request, settings: Settings, next_path: str,
                       error: str | None, note: str | None = None, status: int = 200) -> Response:
        return templates.TemplateResponse(request, "login.html", {
            "mode": settings.auth_mode, "next": next_path, "error": error, "note": note},
            status_code=status)

    @router.get(SETUP_RESTORE_PATH)
    @router.get(SETUP_CODE_PATH)
    def setup_restore_page():
        """The restore's forms post here. Opened as an address, such as after
        a reload or from the history, they lead back to the setup page."""
        return RedirectResponse(SETUP_PATH, status_code=303)

    @router.get(SETUP_PATH, response_class=HTMLResponse)
    def setup_page(request: Request, error: str | None = None):
        settings = get_settings()
        if not settings.setup:
            return RedirectResponse("/", status_code=303)
        return setup_response(request, error=SETUP_ERRORS.get(error or ""))

    @router.post(SETUP_CODE_PATH)
    async def setup_restore_code(request: Request):
        """The restore's first step (#684): whether the setup code is right,
        before anything is uploaded. The answer has the form for the files,
        which sends the code again. Nothing is saved, and the brake is the
        same as for the upload and the password."""
        settings = await run_in_threadpool(get_settings)
        if not settings.setup:       # a second tab: on to the app, or its sign-in
            return RedirectResponse("/", status_code=303)
        if not same_site(request):
            return Response("The request doesn't say where it came from.", status_code=403)
        code = None
        with contextlib.suppress(setup_restore.WrongCode):
            code = await _read_code_form(request)
        if not await login_slot():
            page = setup_response(request, 429, restore_error=SETUP_ERRORS["busy"])
        elif code and await run_in_threadpool(setup_restore.code_ok, settings.db_path, code):
            return setup_response(request, restore_code=code)
        else:
            await asyncio.sleep(LOGIN_DELAY)
            page = setup_response(request, 403, restore_error=SETUP_ERRORS["code"])
        return page if code is not None else Refusal(page, False)

    @router.post(SETUP_RESTORE_PATH)
    async def setup_restore_submit(request: Request):
        """Restore from a backup instead of a first password (#360): the code,
        the backup, and the key file, read as they arrive (setup_restore)."""
        settings = await run_in_threadpool(get_settings)
        if not settings.setup:       # a second tab: on to the app, or its sign-in
            return RedirectResponse("/", status_code=303)
        if not same_site(request):
            return Response("The request doesn't say where it came from.", status_code=403)

        upload = None

        def refused(status: int, text: str, close: bool = False) -> Response:
            verified = upload is not None and upload.verified
            resp = setup_response(request, status, restore_error=text,
                                  restore_code=upload.code if verified else None)
            # with `close`, the upload may still be on its way. One that has
            # all arrived leaves nothing to read, and the connection may stay
            arrived = upload is not None and upload.received >= upload.length
            return Refusal(resp, verified) if close and not arrived else resp
        try:
            length = int(request.headers.get("content-length", ""))
        except ValueError:
            return refused(411, "The upload didn't say how large it is. Try again.", True)
        if length > setup_restore.BODY_MAX:
            return refused(413, f"The backup is larger than {setup_restore.BACKUP_MAX // 1024 ** 3} "
                                "GiB. Restore it from the host with `patchbay restore` instead.",
                           True)
        # the brake that sign-in has: an attempt waits for its turn, and a
        # wrong code answers late
        if not await login_slot():
            return refused(429, SETUP_ERRORS["busy"], True)
        try:
            try:
                upload = setup_restore.Upload(
                    settings.db_path, request.headers.get("content-type", ""), length,
                    lambda code: setup_restore.code_ok(settings.db_path, code))
                await _read_upload(request, upload)
                await run_in_threadpool(upload.finish)
            except setup_restore.WrongCode:
                await asyncio.sleep(LOGIN_DELAY)
                return refused(403, SETUP_ERRORS["code"], True)
            except setup_restore.Refused as e:
                return refused(400, str(e), True)
            # a right code and the whole upload: only now one swap at a time
            if not setup_restore.BUSY.acquire(blocking=False):
                return refused(409, "Another restore or setup is running. Try again in a minute.")
            try:
                from .config import environment
                done = await run_in_threadpool(setup_restore.run, settings, upload,
                                               environment())
            except setup_restore.Refused as e:
                return refused(409, str(e))
            except (OSError, sqlite3.Error) as e:
                log.warning("setup: the restore stopped: %s", e)
                busy = isinstance(e, sqlite3.OperationalError) and db.is_busy(e)
                return refused(503 if busy else 500,
                               f"The restore stopped ({e}). Try again, or restore from the "
                               "host with `patchbay restore`.")
            finally:
                setup_restore.BUSY.release()
        finally:
            if upload is not None:
                await run_in_threadpool(upload.discard)
        # the database is the backup now: what this process remembers of the
        # one it replaced goes
        access.forget()
        _secret_cache.pop(settings.db_path, None)
        log.info("setup: restored a backup (from release %s)", done.recorded or "unrecorded")
        return setup_response(request, restored=done)

    @router.post(SETUP_PATH)
    async def setup_submit(request: Request):
        settings = await run_in_threadpool(get_settings)
        if not settings.setup:       # a second tab: on to the app, or its sign-in
            return RedirectResponse("/", status_code=303)
        if not same_site(request):
            return Response("The request doesn't say where it came from.", status_code=403)
        try:
            form = await _read_form(request)
        except ClientDisconnect:    # a closed tab: no turn at the brake
            return Response(status_code=400)
        if form is None:
            return setup_response(request, 413, error=FORM_TOO_LARGE)
        # the brake that sign-in has: an attempt waits for its turn, and a
        # wrong one answers late
        if not await login_slot():
            return _setup_redirect("busy")
        password = form.get("password", "")
        problem = ("short" if len(password) < access.MIN_LENGTH
                   else "long" if len(password) > access.MAX_LENGTH
                   else "mismatch" if password != form.get("again") else None)
        if problem:
            # answered here, so the code stays in the form (#700). Never a password
            return setup_response(request, 400, error=SETUP_ERRORS[problem],
                                  code=form.get("code", ""))

        def store() -> str | bool | None:
            """Where to go next once the password is set, False for a wrong
            code, None while a restore runs."""
            if not setup_restore.BUSY.acquire(blocking=False):
                return None         # a restore is replacing the database
            try:
                with db.connect(settings.db_path) as conn:
                    if not access.set_password(conn, "setup", hash_password(password),
                                               code=form.get("code", "")):
                        return False
                    # a new install goes on to the setup wizard (#358)
                    try:
                        return wizard.BASE if wizard.pending(conn) else "/"
                    except sqlite3.Error:
                        return "/"
            finally:
                setup_restore.BUSY.release()
        stored = await run_in_threadpool(store)
        if stored is None:
            return _setup_redirect("busy")
        if not stored:
            await asyncio.sleep(LOGIN_DELAY)
            return _setup_redirect("code")
        # sign-in is on from here: this browser is signed in under the new
        # password, so it doesn't land on a sign-in page it just set up
        fresh = await run_in_threadpool(get_settings)
        resp = RedirectResponse(stored, status_code=303)
        await run_in_threadpool(set_session, resp, request, fresh, "operator")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @router.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str | None = None, error: str | None = None,
                   note: str | None = None):
        settings = get_settings()
        if settings.auth_mode == "none":
            return RedirectResponse("/", status_code=303)
        if authenticated_identity(request, settings):
            return RedirectResponse(safe_next(next), status_code=303)
        return login_response(request, settings, safe_next(next), LOGIN_ERRORS.get(error or ""),
                              LOGIN_NOTES.get(note or ""))

    @router.post("/login")
    async def login_submit(request: Request):
        # async for the awaited throttle; the settings read (env file and
        # SQLite) and the session secret run in worker threads (#109)
        settings = await run_in_threadpool(get_settings)
        if settings.auth_mode != "password":
            return Response("password login not enabled", status_code=403)
        # one tiny urlencoded form — parse it directly rather than pulling in
        # python-multipart for starlette's form() machinery
        try:
            form = await _read_form(request)
        except ClientDisconnect:    # a closed tab: no turn at the brake
            return Response(status_code=400)
        if form is None:
            return login_response(request, settings, "/", FORM_TOO_LARGE, status=413)
        nxt = quote(safe_next(form.get("next") or "/"))
        if not await login_slot():
            return RedirectResponse(f"/login?error=busy&next={nxt}", status_code=303)
        # PBKDF2 is CPU work: off the event loop, or every page waits on it
        if not await run_in_threadpool(check_password, settings,
                                       form.get("password", "")):
            await asyncio.sleep(LOGIN_DELAY)  # blunt the brute force
            return RedirectResponse(
                f"/login?error=password&next={nxt}", status_code=303)
        resp = RedirectResponse(safe_next(form.get("next") or "/"),
                                status_code=303)
        await run_in_threadpool(set_session, resp, request, settings, "operator")
        return resp

    @router.get("/logout")
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    @router.get("/auth/oidc/login")
    def oidc_login(request: Request, next: str | None = None):
        settings = get_settings()
        if settings.auth_mode != "oidc":
            return Response("oidc login not enabled", status_code=403)
        state = secrets.token_urlsafe(24)
        params = urlencode({
            "response_type": "code",
            "client_id": settings.oidc_client_id,
            "redirect_uri": redirect_url(request, settings),
            "scope": settings.oidc_scopes,
            "state": state,
        })
        resp = RedirectResponse(f"{settings.oidc_auth_url}?{params}",
                                status_code=303)
        # state + post-login destination ride one short-lived signed cookie
        resp.set_cookie(
            STATE_COOKIE,
            make_token(session_secret(settings),
                       json.dumps({"state": state, "next": safe_next(next)}),
                       hours=0.17, kind="oidc-state"),
            max_age=600, httponly=True, samesite="lax",
            secure=_cookie_secure(request))
        return resp

    @router.get("/auth/oidc/callback")
    def oidc_callback(request: Request, code: str | None = None,
                      state: str | None = None, error: str | None = None):
        settings = get_settings()
        if settings.auth_mode != "oidc":
            return Response("oidc login not enabled", status_code=403)
        stored = read_token(session_secret(settings),
                            request.cookies.get(STATE_COOKIE), kind="oidc-state")
        try:
            expected = json.loads(stored) if stored else None
        except (ValueError, TypeError):
            expected = None
        if error or not code or not expected or expected.get("state") != state:
            # the provider's own error text stays off the page (it arrives
            # in the query string, so anyone can write it)
            return RedirectResponse("/login?error=incomplete", status_code=303)
        try:
            identity = oidc_exchange(request, settings, code)
        except httpx.HTTPError:
            return RedirectResponse("/login?error=idp", status_code=303)
        except OIDCRejected as e:
            return RedirectResponse(f"/login?error={e.code}", status_code=303)
        if not oidc_allowed(settings, identity):
            log.warning("OIDC sign-in refused: %r is not on PATCHBAY_OIDC_ALLOWED",
                        identity)
            return RedirectResponse("/login?error=denied", status_code=303)
        resp = RedirectResponse(expected.get("next") or "/", status_code=303)
        resp.delete_cookie(STATE_COOKIE)
        set_session(resp, request, settings, identity)
        return resp

    return router
