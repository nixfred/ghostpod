"""
Orchestrator: per-session terminal containers (ephemeral or persistent).

Flow for each browser connection:
  1. Browser loads GET / -> redirected to /login if not authenticated
  2. User submits login form -> POST /login verifies credentials, sets
     a signed session cookie, redirects to /
  3. Browser JS calls GET /token -> returns empty token (no ttyd auth)
  4. Browser JS opens WebSocket at /ws
  5. Orchestrator spawns (or reattaches to) a session container
  6. Bidirectionally proxies WebSocket frames between browser and container
  7. On disconnect (either side), stops/removes ephemeral containers or holds
     persistent containers until idle timeout
"""

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import random
import secrets
import struct
import time
import uuid
import zlib

import aiohttp
from aiohttp import web
import bcrypt
import docker
import docker.errors

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

SESSION_IMAGE   = os.getenv("SESSION_IMAGE",   "ghostpod-session:latest")
SESSION_NETWORK = os.getenv("SESSION_NETWORK", "ghostpod-sessions")
TTYD_PORT       = 7681
STATIC_DIR      = os.path.join(os.path.dirname(__file__), "static")

SSH_KEYS_HOST_DIR = os.getenv("SSH_KEYS_HOST_DIR", "").strip()

# Persistent sessions (opt-in). Off by default: ghostpod is ephemeral by design,
# and a container that outlives its connection also outlives the moment its
# mounted SSH identity was needed. Worth it on a phone, where iOS suspends any
# backgrounded tab and closes the WebSocket, which otherwise destroys the shell
# every time you glance at another app.
PERSIST_SESSIONS = os.getenv("PERSIST_SESSIONS", "").strip().lower() in ("1", "true", "yes")
def _parse_idle_timeout() -> int:
    raw = os.getenv("SESSION_IDLE_TIMEOUT", "").strip()
    if not raw:
        return 14400
    try:
        val = int(raw)
    except ValueError:
        log.warning(f"Invalid SESSION_IDLE_TIMEOUT={raw!r} — defaulting to 14400s")
        return 14400
    if val < 60:
        log.warning(f"SESSION_IDLE_TIMEOUT={val} is too low — clamping to 60s")
        return 60
    return val


def _parse_max_sessions() -> int:
    raw = os.getenv("MAX_SESSIONS", "").strip()
    if not raw:
        return 20
    try:
        val = int(raw)
    except ValueError:
        log.warning(f"Invalid MAX_SESSIONS={raw!r} — defaulting to 20")
        return 20
    if val < 1:
        log.warning(f"MAX_SESSIONS={val} is too low — clamping to 1")
        return 1
    return val


# How long a disconnected session is held before it is reaped, in seconds.
SESSION_IDLE_TIMEOUT = _parse_idle_timeout()  # default 4 hours
MAX_SESSIONS = _parse_max_sessions()
PERSIST_COOKIE = "gp_persist"
REAP_INTERVAL  = 60
WS_HEARTBEAT   = 30.0

# container name -> unix time it was last disconnected; _active_counts tracks how
# many live WebSocket connections are currently attached so overlapping mobile
# reconnects cannot prematurely clear active status or race container creation.
_last_seen: dict[str, float] = {}
_active_counts: dict[str, int] = {}
_session_locks: dict[str, asyncio.Lock] = {}
_container_hostnames: dict[str, str] = {}
_session_subnets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []


class TooManySessionsError(RuntimeError):
    """Raised when active/held session containers hit MAX_SESSIONS."""

ADMIN_USER          = os.getenv("ADMIN_USER", "")
ADMIN_PASSWORD_HASH = os.getenv("ADMIN_PASSWORD_HASH", "")
SESSION_COOKIE      = "st_session"
SESSION_TTL         = 86400  # 24 hours

_raw_secret = os.getenv("SECRET_KEY", "")
if not _raw_secret:
    _raw_secret = secrets.token_hex(32)
    log.warning("SECRET_KEY not set — sessions will not survive restarts")
SECRET_KEY = _raw_secret

docker_client = None


def _get_docker_client():
    global docker_client
    if docker_client is None:
        docker_client = docker.from_env()
    return docker_client


def _lock_for(name: str) -> asyncio.Lock:
    lock = _session_locks.get(name)
    if lock is None:
        lock = asyncio.Lock()
        _session_locks[name] = lock
    return lock


# ── Minimal embedded PNG icon (eliminates iOS/browser 404 log spam) ────────────

def _build_icon_png(size: int = 180) -> bytes:
    """Generate a dark Catppuccin Mocha terminal PNG icon with a `>_` glyph."""
    bg = (30, 30, 46)       # #1e1e2e
    border = (49, 50, 68)   # #313244
    fg = (137, 180, 250)    # #89b4fa
    accent = (203, 166, 247)  # #cba6f7

    # 9x9 bitmap for ">_" prompt centered in the icon
    glyph = [
        "100000000",
        "010000000",
        "001000000",
        "010000000",
        "100002222",
    ]
    gh, gw = len(glyph), len(glyph[0])
    scale = max(1, size // 14)
    ox = (size - gw * scale) // 2
    oy = (size - gh * scale) // 2
    pad = max(2, size // 24)

    rows = []
    for y in range(size):
        row = bytearray([0])  # filter byte = None
        for x in range(size):
            if x < pad or x >= size - pad or y < pad or y >= size - pad:
                c = border
            else:
                gx = (x - ox) // scale
                gy = (y - oy) // scale
                if ox <= x < ox + gw * scale and oy <= y < oy + gh * scale:
                    ch = glyph[gy][gx]
                    c = fg if ch == "1" else (accent if ch == "2" else bg)
                else:
                    c = bg
            row.extend(c)
        rows.append(bytes(row))

    raw = b"".join(rows)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, level=9))
        + _chunk(b"IEND", b"")
    )


_ICON_PNG = _build_icon_png(180)
_FAVICON_PNG = _build_icon_png(32)


# ── Word lists for friendly session names ──────────────────────────────────────

_ADJECTIVES = [
    "autumn", "bold", "calm", "deft", "eager", "fleet", "grand", "happy",
    "ivory", "jolly", "keen", "lofty", "misty", "noble", "ocean", "polar",
    "quiet", "rapid", "solar", "teal", "ultra", "vivid", "warm", "xenon",
    "young", "zesty", "amber", "brisk", "crisp", "dusty", "early", "faint",
    "glowy", "hazy", "inky", "jade", "kinetic", "lunar", "mellow", "neon",
]

_NOUNS = [
    "badger", "falcon", "heron", "ibis", "jaguar", "kestrel", "lynx",
    "marmot", "narwhal", "osprey", "puffin", "quail", "rabbit", "salmon",
    "thrush", "viper", "walrus", "xerus", "yak", "zebu", "condor", "dingo",
    "egret", "finch", "gibbon", "hyena", "impala", "jackal", "kodiak",
    "lemur", "magpie", "numbat", "ocelot", "petrel", "quokka", "raven",
]


def _random_name() -> str:
    return f"{random.choice(_ADJECTIVES)}-{random.choice(_NOUNS)}"


# ── Auth ───────────────────────────────────────────────────────────────────────

_LOGIN_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>ghostpod</title>
  <link rel="icon" type="image/png" href="/favicon.ico">
  <link rel="apple-touch-icon" href="/apple-touch-icon.png">
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{background:#1e1e2e;color:#cdd6f4;font-family:monospace;
          display:flex;align-items:center;justify-content:center;min-height:100vh}}
    .card{{background:#181825;border:1px solid #313244;border-radius:8px;
           padding:2rem;width:100%;max-width:360px}}
    h1{{font-size:1.1rem;color:#cba4f7;margin-bottom:1.5rem;letter-spacing:.05em}}
    h1 span{{color:#89b4fa}}
    label{{display:block;font-size:.75rem;color:#6c7086;margin-bottom:.4rem;
           text-transform:uppercase;letter-spacing:.08em}}
    input{{width:100%;background:#313244;border:1px solid #45475a;border-radius:4px;
           color:#cdd6f4;font-family:monospace;font-size:.9rem;
           padding:.6rem .75rem;margin-bottom:1rem;outline:none}}
    input:focus{{border-color:#89b4fa}}
    button{{width:100%;background:#89b4fa;color:#1e1e2e;border:none;
            border-radius:4px;font-family:monospace;font-size:.9rem;font-weight:700;
            padding:.65rem;cursor:pointer;margin-top:.5rem}}
    button:hover{{background:#b4befe}}
    .error{{background:#45475a;border-left:3px solid #f38ba8;color:#f38ba8;
            font-size:.8rem;padding:.5rem .75rem;margin-bottom:1rem;
            border-radius:0 4px 4px 0}}
  </style>
</head>
<body>
  <div class="card">
    <h1>ghost<span>pod</span></h1>
    {error}
    <form method="post" action="/login">
      <label for="u">username</label>
      <input id="u" name="username" type="text" autocomplete="username" autofocus>
      <label for="p">password</label>
      <input id="p" name="password" type="password" autocomplete="current-password">
      <button type="submit">connect &#8594;</button>
    </form>
  </div>
</body>
</html>"""

_ERROR_BLOCK = '<div class="error">invalid credentials</div>'


def _auth_required() -> bool:
    return bool(ADMIN_USER and ADMIN_PASSWORD_HASH)


def _is_https(request: web.Request) -> bool:
    return request.secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"


_LOGIN_WINDOW_SEC = 300
_LOGIN_MAX_FAILS = 10
_login_failures: dict[str, list[float]] = {}


def _client_ip(request: web.Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    return forwarded.split(",")[0].strip() or (request.remote or "unknown")


def _login_rate_limited(ip: str) -> bool:
    now = time.monotonic()
    cutoff = now - _LOGIN_WINDOW_SEC
    recent = [t for t in _login_failures.get(ip, []) if t > cutoff]
    if recent:
        _login_failures[ip] = recent
    else:
        _login_failures.pop(ip, None)
    return len(recent) >= _LOGIN_MAX_FAILS


def _record_login_failure(ip: str) -> None:
    now = time.monotonic()
    cutoff = now - _LOGIN_WINDOW_SEC
    recent = [t for t in _login_failures.get(ip, []) if t > cutoff]
    recent.append(now)
    _login_failures[ip] = recent


def _make_token() -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"u": ADMIN_USER, "exp": time.time() + SESSION_TTL}).encode()
    ).decode().rstrip("=")
    sig = hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _valid_token(token: str) -> bool:
    try:
        payload, sig = token.rsplit(".", 1)
        expected = hmac.new(
            SECRET_KEY.encode(), payload.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        padding = "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload + padding))
        if not hmac.compare_digest(
            str(data.get("u", "")).encode("utf-8"),
            ADMIN_USER.encode("utf-8"),
        ):
            return False
        return data["exp"] > time.time()
    except Exception:
        return False


def _check_password(password: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), ADMIN_PASSWORD_HASH.encode())
    except Exception:
        return False


def _authenticated(request: web.Request) -> bool:
    if not _auth_required():
        return True
    return _valid_token(request.cookies.get(SESSION_COOKIE, ""))


def _login_redirect() -> web.Response:
    return web.HTTPFound("/login")


# ── Network setup ──────────────────────────────────────────────────────────────

def _refresh_session_subnets(network) -> None:
    """Record the Docker bridge CIDR(s) for SESSION_NETWORK so session containers
    cannot reach orchestrator:8080 over the shared bridge."""
    _session_subnets.clear()
    ipam = (network.attrs or {}).get("IPAM") or {}
    for cfg in ipam.get("Config") or []:
        subnet = cfg.get("Subnet")
        if not subnet:
            continue
        try:
            _session_subnets.append(ipaddress.ip_network(subnet, strict=False))
        except ValueError:
            continue
    if _session_subnets:
        log.info(f"Session network subnets guarded: {', '.join(str(s) for s in _session_subnets)}")


def ensure_session_network():
    client = _get_docker_client()
    try:
        net = client.networks.get(SESSION_NETWORK)
        log.info(f"Session network '{SESSION_NETWORK}' already exists")
    except docker.errors.NotFound:
        net = client.networks.create(SESSION_NETWORK, driver="bridge")
        log.info(f"Created session network '{SESSION_NETWORK}'")
    _refresh_session_subnets(net)


# ── WebSocket proxy ────────────────────────────────────────────────────────────

def _container_credential(container) -> aiohttp.BasicAuth | None:
    """Extract per-container ttyd BasicAuth credential from container env, if set."""
    env_list = (container.attrs or {}).get("Config", {}).get("Env") or []
    for entry in env_list:
        if entry.startswith("TTYD_CREDENTIAL="):
            val = entry.split("=", 1)[1]
            if ":" in val:
                user, pwd = val.split(":", 1)
                return aiohttp.BasicAuth(user, pwd)
    return None


async def wait_for_ttyd(
    ip: str,
    timeout: float = 30.0,
    auth: aiohttp.BasicAuth | None = None,
) -> bool:
    if not ip:
        return False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    async with aiohttp.ClientSession() as session:
        while loop.time() < deadline:
            try:
                async with session.get(
                    f"http://{ip}:{TTYD_PORT}/",
                    auth=auth,
                    timeout=aiohttp.ClientTimeout(total=1.0),
                ) as resp:
                    if resp.status == 200:
                        return True
            except Exception:
                await asyncio.sleep(0.15)
    return False


async def proxy_websockets(
    ws_browser: web.WebSocketResponse,
    ws_ttyd: aiohttp.ClientWebSocketResponse,
):
    async def forward(src, dst, label: str):
        try:
            async for msg in src:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await dst.send_str(msg.data)
                elif msg.type == aiohttp.WSMsgType.BINARY:
                    await dst.send_bytes(msg.data)
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                    log.info(f"[proxy] {label} closed")
                    break
        except Exception as exc:
            log.warning(f"[proxy] {label} error: {exc}")

    tasks = [
        asyncio.create_task(forward(ws_browser, ws_ttyd, "browser→ttyd")),
        asyncio.create_task(forward(ws_ttyd, ws_browser, "ttyd→browser")),
    ]
    _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# ── Route handlers ─────────────────────────────────────────────────────────────

async def handle_healthz(request: web.Request) -> web.Response:
    return web.Response(
        content_type="application/json",
        text=json.dumps({"ok": True}),
    )


async def handle_favicon(request: web.Request) -> web.Response:
    return web.Response(
        body=_FAVICON_PNG,
        content_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def handle_touch_icon(request: web.Request) -> web.Response:
    return web.Response(
        body=_ICON_PNG,
        content_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def handle_login_get(request: web.Request) -> web.Response:
    if not _auth_required():
        raise web.HTTPFound("/")
    return web.Response(
        content_type="text/html",
        text=_LOGIN_PAGE.format(error=""),
    )


async def handle_login_post(request: web.Request) -> web.Response:
    if not _auth_required():
        raise web.HTTPFound("/")
    ip = _client_ip(request)
    if _login_rate_limited(ip):
        log.warning(f"[auth] Rate limited login attempt from {ip}")
        return web.Response(
            content_type="text/html",
            text=_LOGIN_PAGE.format(error='<div class="error">too many attempts — try again shortly</div>'),
            status=429,
        )

    data = await request.post()
    username = str(data.get("username", ""))
    password = str(data.get("password", ""))

    user_ok = hmac.compare_digest(username.encode("utf-8"), ADMIN_USER.encode("utf-8"))
    if user_ok and _check_password(password):
        _login_failures.pop(ip, None)
        response = web.HTTPFound("/")
        response.set_cookie(
            SESSION_COOKIE,
            _make_token(),
            max_age=SESSION_TTL,
            httponly=True,
            secure=_is_https(request),
            samesite="Lax",
        )
        return response

    _record_login_failure(ip)
    return web.Response(
        content_type="text/html",
        text=_LOGIN_PAGE.format(error=_ERROR_BLOCK),
        status=401,
    )


def _set_persist_cookie(request: web.Request, response: web.StreamResponse, value: str) -> None:
    response.set_cookie(
        PERSIST_COOKIE,
        value,
        max_age=60 * 60 * 24 * 365,
        httponly=True,
        secure=_is_https(request),
        samesite="Lax",
    )


def _issue_persist_cookie(request: web.Request, response: web.StreamResponse) -> None:
    """Give this browser the handle that ties it back to its own held session.

    Issued on /, /token, and (if still missing) on the /ws HTTP 101 upgrade,
    so a single cookie value always owns the persistent container.

    Uses SameSite=Lax (not Strict) so tapping a link to ghostpod from another
    app, bookmark, or dashboard still sends the existing cookie instead of
    triggering a fresh cookie that abandons the running container.
    """
    if PERSIST_SESSIONS and PERSIST_COOKIE not in request.cookies:
        _set_persist_cookie(request, response, secrets.token_hex(16))


async def handle_index(request: web.Request) -> web.FileResponse:
    if not _authenticated(request):
        raise _login_redirect()
    response = web.FileResponse(os.path.join(STATIC_DIR, "index.html"))
    response.headers["Cache-Control"] = "no-cache"
    _issue_persist_cookie(request, response)
    return response


async def handle_token(request: web.Request) -> web.Response:
    if not _authenticated(request):
        raise web.HTTPUnauthorized()
    response = web.Response(
        content_type="application/json",
        text=json.dumps({"token": ""}),
    )
    # Never cache this: it is the one request a restored tab reliably makes, and
    # it is where the session cookie gets issued.
    response.headers["Cache-Control"] = "no-store"
    _issue_persist_cookie(request, response)
    return response


async def handle_session_info(request: web.Request) -> web.Response:
    if not _authenticated(request):
        raise web.HTTPUnauthorized()
    pod_name = ""
    if PERSIST_SESSIONS:
        cookie_val = request.cookies.get(PERSIST_COOKIE, "")
        if cookie_val:
            cname = _persist_name_for_cookie(cookie_val)
            pod_name = _container_hostnames.get(cname, "")
            if not pod_name:
                loop = asyncio.get_running_loop()
                try:
                    c = await loop.run_in_executor(None, lambda: _get_docker_client().containers.get(cname))
                    pod_name = (c.attrs or {}).get("Config", {}).get("Hostname", "") or ""
                    if pod_name:
                        _container_hostnames[cname] = pod_name
                except Exception:
                    pod_name = ""
    return web.Response(
        content_type="application/json",
        text=json.dumps({
            "persist": PERSIST_SESSIONS,
            "name": pod_name,
            "idle_timeout": SESSION_IDLE_TIMEOUT,
        }),
        headers={"Cache-Control": "no-store"},
    )


async def handle_session_reset(request: web.Request) -> web.Response:
    if not _authenticated(request):
        raise web.HTTPUnauthorized()
    recreated = False
    response = web.Response(
        content_type="application/json",
        text=json.dumps({"ok": True, "recreated": False}),
        headers={"Cache-Control": "no-store"},
    )
    if PERSIST_SESSIONS:
        cookie_val = request.cookies.get(PERSIST_COOKIE, "")
        if cookie_val:
            cname = _persist_name_for_cookie(cookie_val)
            loop = asyncio.get_running_loop()
            client = _get_docker_client()
            async with _lock_for(cname):
                try:
                    victim = await loop.run_in_executor(None, lambda: client.containers.get(cname))
                    await loop.run_in_executor(None, lambda: victim.remove(force=True))
                    log.info(f"[reset] Removed held container {cname} on user request")
                except docker.errors.NotFound:
                    pass
                except Exception as exc:
                    log.warning(f"[reset] Could not remove {cname}: {exc}")
                _last_seen.pop(cname, None)
                _active_counts.pop(cname, None)
                _container_hostnames.pop(cname, None)
        _set_persist_cookie(request, response, secrets.token_hex(16))
        recreated = True
        response.text = json.dumps({"ok": True, "recreated": recreated})
    return response


def _persist_name_for_cookie(cookie_val: str) -> str:
    """Derive a stable Docker container name from the persist cookie value."""
    digest = hashlib.sha256(f"{SECRET_KEY}:cookie:{cookie_val}".encode()).hexdigest()[:16]
    return f"gp-{digest}"


async def reap_idle_sessions(app: web.Application) -> None:
    """Remove persistent containers that nobody has come back to."""
    loop = asyncio.get_running_loop()
    client = _get_docker_client()
    while True:
        await asyncio.sleep(REAP_INTERVAL)
        now = time.time()
        for name, last in list(_last_seen.items()):
            if _active_counts.get(name, 0) > 0 or now - last <= SESSION_IDLE_TIMEOUT:
                continue
            lock = _lock_for(name)
            async with lock:
                # Re-check under the lock so a concurrent reattach cannot be reaped.
                current_last = _last_seen.get(name)
                if current_last is None or _active_counts.get(name, 0) > 0:
                    continue
                if time.time() - current_last <= SESSION_IDLE_TIMEOUT:
                    continue
                idle_min = int((time.time() - current_last) / 60)
                try:
                    victim = await loop.run_in_executor(None, lambda n=name: client.containers.get(n))
                    await loop.run_in_executor(None, lambda v=victim: v.remove(force=True))
                    log.info(f"[reaper] Removed {name}, idle {idle_min}m")
                except docker.errors.NotFound:
                    log.info(f"[reaper] {name} already gone")
                except Exception as exc:
                    log.warning(f"[reaper] Could not remove {name}: {exc}")
                    continue
                _last_seen.pop(name, None)
                _container_hostnames.pop(name, None)

        # Prune idle locks for sessions that no longer exist.
        for name, lock in list(_session_locks.items()):
            if name not in _last_seen and name not in _active_counts and not lock.locked():
                _session_locks.pop(name, None)


async def reconcile_sessions(app: web.Application) -> None:
    """Reconcile leftover session containers at startup.

    Persistent ones are adopted: their real idle time is unknown, so the clock
    starts now, since holding a session slightly too long beats reaping a shell
    somebody is about to return to.

    Ephemeral ones are removed. Any that exist at startup are orphans by
    definition: the orchestrator that was proxying them is gone, so nothing will
    ever run their teardown. Left alone they linger indefinitely with the session
    SSH identity still mounted.
    """
    loop = asyncio.get_running_loop()
    client = _get_docker_client()
    try:
        found = await loop.run_in_executor(
            None,
            lambda: client.containers.list(all=True, filters={"label": "ghostpod.session"}),
        )
    except Exception as exc:
        log.warning(f"Could not list existing sessions: {exc}")
        return

    adopted, orphans = [], []
    for c in found:
        if c.labels.get("ghostpod.persist") == "1":
            if PERSIST_SESSIONS:
                _last_seen[c.name] = time.time()
                hn = (c.attrs or {}).get("Config", {}).get("Hostname", "")
                if hn:
                    _container_hostnames[c.name] = hn
                adopted.append(c.name)
            else:
                orphans.append(c)  # persistence was turned off; do not strand it
        else:
            orphans.append(c)

    if adopted:
        log.info(f"Adopted {len(adopted)} persistent session(s): {', '.join(adopted)}")
    for c in orphans:
        try:
            await loop.run_in_executor(None, lambda c=c: c.remove(force=True))
            log.info(f"[reconcile] Removed orphaned session container {c.name}")
        except Exception as exc:
            log.warning(f"[reconcile] Could not remove {c.name}: {exc}")


def _container_ip(container) -> str:
    networks = container.attrs.get("NetworkSettings", {}).get("Networks", {})
    net = networks.get(SESSION_NETWORK) or {}
    return net.get("IPAddress", "")


async def _get_or_create_container(loop, name: str | None, session_id: str):
    """Reuse this browser's container when persisting, otherwise make a fresh one.

    Returns (container, reused). Caller must hold `_lock_for(name)` when `name` is set.
    """
    client = _get_docker_client()
    if name:
        try:
            existing = await loop.run_in_executor(None, lambda: client.containers.get(name))
            status = existing.status
            if status == "paused":
                log.info(f"[{session_id}] Unpausing held container {name}")
                await loop.run_in_executor(None, existing.unpause)
            elif status in ("dead", "removing"):
                log.warning(f"[{session_id}] Removing unhealthy held container {name} (status={status})")
                await loop.run_in_executor(None, lambda: existing.remove(force=True))
                existing = None
            elif status != "running":
                log.info(f"[{session_id}] Restarting held container {name} (was {status})")
                try:
                    await loop.run_in_executor(None, existing.start)
                except docker.errors.APIError as exc:
                    log.warning(f"[{session_id}] Could not restart {name}: {exc}; recreating")
                    await loop.run_in_executor(None, lambda: existing.remove(force=True))
                    existing = None

            if existing is not None:
                await loop.run_in_executor(None, existing.reload)
                if existing.status == "running" and _container_ip(existing):
                    return existing, True
                log.warning(f"[{session_id}] Held container {name} has no IP or stopped; recreating")
                await loop.run_in_executor(None, lambda: existing.remove(force=True))
        except docker.errors.NotFound:
            pass

    existing_sessions = await loop.run_in_executor(
        None,
        lambda: client.containers.list(all=True, filters={"label": "ghostpod.session"}),
    )
    if len(existing_sessions) >= MAX_SESSIONS:
        log.warning(f"[{session_id}] Refusing new session: {len(existing_sessions)} >= MAX_SESSIONS ({MAX_SESSIONS})")
        raise TooManySessionsError(f"Session limit reached ({MAX_SESSIONS})")

    session_name = _random_name()
    session_volumes = {}
    if SSH_KEYS_HOST_DIR:
        session_volumes[SSH_KEYS_HOST_DIR] = {"bind": "/tmp/.host-ssh", "mode": "ro"}

    labels = {"ghostpod.session": session_id}
    environment = {
        "TTYD_CREDENTIAL": f"gp:{secrets.token_urlsafe(24)}",
    }
    if name:
        labels["ghostpod.persist"] = "1"
        environment["GHOSTPOD_PERSIST"] = "1"

    try:
        container = await loop.run_in_executor(
            None,
            lambda: client.containers.run(
                SESSION_IMAGE,
                detach=True,
                # A persistent session must survive its own stop, or a VM reboot
                # would delete the shell it exists to preserve.
                remove=not name,
                network=SESSION_NETWORK,
                name=name or f"{session_name}-{session_id}",
                hostname=session_name,
                labels=labels,
                environment=environment,
                # security_opt removed — breaks sudo for non-root user
                cap_drop=["SYS_ADMIN", "NET_ADMIN", "SYS_MODULE", "SYS_RAWIO",
                           "SYS_BOOT", "SYS_PTRACE", "AUDIT_WRITE", "AUDIT_CONTROL",
                           "MAC_ADMIN", "MAC_OVERRIDE", "SYSLOG"],
                mem_limit="512m",
                memswap_limit="512m",
                pids_limit=256,
                volumes=session_volumes,
            ),
        )
        if name:
            _container_hostnames[name] = session_name
        return container, False
    except docker.errors.APIError as exc:
        if name and exc.status_code == 409:
            log.info(f"[{session_id}] Concurrent creation for {name}; attaching to existing")
            existing = await loop.run_in_executor(None, lambda: client.containers.get(name))
            if existing.status == "paused":
                await loop.run_in_executor(None, existing.unpause)
            elif existing.status != "running":
                await loop.run_in_executor(None, existing.start)
            await loop.run_in_executor(None, existing.reload)
            return existing, True
        raise


async def handle_ws(request: web.Request) -> web.StreamResponse:
    if not _authenticated(request):
        raise web.HTTPUnauthorized()

    session_id = str(uuid.uuid4())[:8]
    container = None
    attached = False
    loop = asyncio.get_running_loop()

    persist_name = None
    minted_cookie = None
    if PERSIST_SESSIONS:
        cookie_val = request.cookies.get(PERSIST_COOKIE, "")
        if not cookie_val:
            cookie_val = secrets.token_hex(16)
            minted_cookie = cookie_val
        persist_name = _persist_name_for_cookie(cookie_val)
        how = "minted cookie" if minted_cookie else "cookie"
        log.info(f"[{session_id}] New session (identity via {how} -> {persist_name})")
    else:
        log.info(f"[{session_id}] New session (ephemeral)")

    ws_browser = web.WebSocketResponse(protocols=["tty"], heartbeat=WS_HEARTBEAT)
    if minted_cookie:
        _set_persist_cookie(request, ws_browser, minted_cookie)

    try:
        if persist_name:
            async with _lock_for(persist_name):
                container, reused = await _get_or_create_container(loop, persist_name, session_id)
                _active_counts[persist_name] = _active_counts.get(persist_name, 0) + 1
                attached = True
        else:
            container, reused = await _get_or_create_container(loop, None, session_id)

        if reused:
            log.info(f"[{session_id}] Reattaching to held session {container.name}")
        else:
            log.info(f"[{session_id}] Container {container.short_id} started as '{container.name}'")

        await loop.run_in_executor(None, container.reload)
        container_ip = _container_ip(container)
        ttyd_auth = _container_credential(container)
        if persist_name:
            hn = (container.attrs or {}).get("Config", {}).get("Hostname", "")
            if hn:
                _container_hostnames[persist_name] = hn
        log.info(f"[{session_id}] Container IP: {container_ip}")

        ready = await wait_for_ttyd(container_ip, auth=ttyd_auth)
        if not ready:
            log.error(f"[{session_id}] ttyd did not become ready in time")
            return web.HTTPServiceUnavailable(text="Session container failed to start")

        async with aiohttp.ClientSession() as http_session:
            async with http_session.ws_connect(
                f"ws://{container_ip}:{TTYD_PORT}/ws",
                protocols=["tty"],
                heartbeat=WS_HEARTBEAT,
                auth=ttyd_auth,
            ) as ws_ttyd:
                await ws_browser.prepare(request)
                log.info(f"[{session_id}] Proxying session")
                await proxy_websockets(ws_browser, ws_ttyd)

    except TooManySessionsError as exc:
        log.warning(f"[{session_id}] {exc}")
        if not ws_browser.prepared:
            return web.HTTPServiceUnavailable(text=str(exc))
    except Exception as exc:
        log.error(f"[{session_id}] Unhandled error: {exc}", exc_info=True)
        if ws_browser.prepared and not ws_browser.closed:
            await ws_browser.close(code=1011, message=b"Internal server error")
        elif not ws_browser.prepared:
            return web.HTTPInternalServerError(text="Internal server error")
    finally:
        if persist_name and attached:
            # Leave it running. This is the whole point: the browser went away,
            # the shell did not. The reaper collects it if nobody returns.
            async with _lock_for(persist_name):
                remaining = _active_counts.get(persist_name, 1) - 1
                if remaining <= 0:
                    _active_counts.pop(persist_name, None)
                    _last_seen[persist_name] = time.time()
                    log.info(
                        f"[{session_id}] Holding {persist_name} for reattach "
                        f"(reaped after {SESSION_IDLE_TIMEOUT // 60}m idle)"
                    )
                else:
                    _active_counts[persist_name] = remaining
                    log.info(f"[{session_id}] Detached from {persist_name} ({remaining} client(s) still attached)")
        elif not persist_name and container:
            try:
                await loop.run_in_executor(None, lambda: container.stop(timeout=3))
                log.info(f"[{session_id}] Container stopped")
            except Exception:
                try:
                    await loop.run_in_executor(None, lambda: container.remove(force=True))
                except Exception:
                    pass

    log.info(f"[{session_id}] Session ended")
    return ws_browser


# ── App factory ────────────────────────────────────────────────────────────────

async def _on_startup(app: web.Application) -> None:
    loop = asyncio.get_running_loop()
    client = _get_docker_client()
    try:
        await loop.run_in_executor(None, client.ping)
    except Exception as exc:
        log.error(f"Docker daemon unreachable at startup: {exc}")
        raise RuntimeError(f"Docker daemon unreachable: {exc}") from exc
    try:
        await loop.run_in_executor(None, lambda: client.images.get(SESSION_IMAGE))
    except docker.errors.ImageNotFound as exc:
        log.error(f"Required SESSION_IMAGE '{SESSION_IMAGE}' not found locally")
        raise RuntimeError(f"Missing SESSION_IMAGE '{SESSION_IMAGE}'") from exc
    await reconcile_sessions(app)
    if PERSIST_SESSIONS:
        app["reaper"] = asyncio.create_task(reap_idle_sessions(app))


async def _on_cleanup(app: web.Application) -> None:
    task = app.get("reaper")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _is_session_subnet_peer(remote: str | None) -> bool:
    if not remote or not _session_subnets:
        return False
    try:
        addr = ipaddress.ip_address(remote)
    except ValueError:
        return False
    if addr.is_loopback:
        return False
    return any(addr in net for net in _session_subnets)


@web.middleware
async def _block_session_subnet(request: web.Request, handler):
    if request.path != "/healthz" and _is_session_subnet_peer(request.remote):
        log.warning(f"[security] Blocked request from session subnet peer {request.remote} -> {request.path}")
        raise web.HTTPForbidden(text="Forbidden")
    return await handler(request)


@web.middleware
async def _security_headers(request: web.Request, handler):
    resp = await handler(request)
    if not resp.prepared:
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


def create_app() -> web.Application:
    app = web.Application(middlewares=[_block_session_subnet, _security_headers])
    # Startup reconciliation runs in both modes: orphaned ephemeral containers
    # need collecting whether or not persistence is on.
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    app.router.add_get("/healthz", handle_healthz)
    app.router.add_get("/favicon.ico", handle_favicon)
    app.router.add_get("/apple-touch-icon.png", handle_touch_icon)
    app.router.add_get("/apple-touch-icon-precomposed.png", handle_touch_icon)
    app.router.add_get("/login", handle_login_get)
    app.router.add_post("/login", handle_login_post)
    app.router.add_get("/", handle_index)
    app.router.add_get("/token", handle_token)
    app.router.add_get("/api/session", handle_session_info)
    app.router.add_post("/api/session/reset", handle_session_reset)
    app.router.add_get("/ws", handle_ws)
    return app


if __name__ == "__main__":
    ensure_session_network()
    if _auth_required():
        log.info(f"Auth enabled for user '{ADMIN_USER}'")
    else:
        log.warning("Auth disabled — set ADMIN_USER and ADMIN_PASSWORD_HASH to enable")
    if PERSIST_SESSIONS:
        log.info(f"Persistent sessions ON — held {SESSION_IDLE_TIMEOUT // 60}m after disconnect")
    else:
        log.info("Persistent sessions OFF — every connection gets a fresh container")
    app = create_app()
    web.run_app(app, host="0.0.0.0", port=8080)
