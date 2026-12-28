"""One-time owner enrollment: a SEPARATE loopback-only server, started by the operator on the host.

It is not the reverse-proxied app: it listens on 127.0.0.1:<setup_port> (8798), accepts only the exact Host
``127.0.0.1:<port>`` and Origin ``http://127.0.0.1:<port>``, refuses any proxy-forwarding header, stops itself
after 15 minutes (or right after a successful enrollment), and refuses to start when an owner already exists.
The username/password are typed in the web form; they never appear in a URL, the command line, or logs.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import secrets
from pathlib import Path

from aiohttp import web

from . import accounts
from .config import Config

log = logging.getLogger("voice_hermes.setup")

UI_DIR = Path(__file__).resolve().parent.parent / "setup_ui"
FORWARD_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port", "forwarded",
                   "x-real-ip", "via", "x-original-host", "x-forwarded-server", "x-forwarded-prefix")
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
COOKIE = "vh_setup"
MAX_POSTS = 20  # total enrollment attempts per run


def make_setup_app(cfg: Config, db: accounts.AccountDB, on_done=None, clock=None) -> web.Application:
    host = "127.0.0.1:%d" % cfg.setup_port
    origin = "http://" + host
    state = {"cookie": None, "csrf": None, "posts": 0, "done": False}
    lock = asyncio.Lock()
    slots = asyncio.Semaphore(1)
    assets = {  # fixed allowlist: nothing else on disk is reachable
        "/setup.js": (UI_DIR / "setup.js", "text/javascript"),
        "/auth.js": (cfg.static_dir / "auth.js", "text/javascript"),
        "/app.css": (cfg.static_dir / "app.css", "text/css"),
    }

    @web.middleware
    async def guard(request: web.Request, handler):
        try:
            if request.headers.get("Host") != host or request.remote not in ("127.0.0.1", "::1", None):
                raise web.HTTPMisdirectedRequest(reason="bad host")
            if any(h in request.headers for h in FORWARD_HEADERS):
                raise web.HTTPForbidden(reason="proxied requests are not allowed")
            resp = await handler(request)
        except web.HTTPException as exc:
            resp = web.json_response({"error": exc.reason}, status=exc.status)
        resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    async def index(request):
        state["cookie"], state["csrf"] = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        html = (UI_DIR / "setup.html").read_text().replace("__CSRF__", state["csrf"])
        resp = web.Response(text=html, content_type="text/html")
        resp.set_cookie(COOKIE, state["cookie"], httponly=True, samesite="Strict", path="/", secure=False)
        return resp

    async def asset(request):
        path, ctype = assets[request.path]
        return web.Response(body=path.read_bytes(), content_type=ctype)

    async def enroll(request):
        if request.headers.get("Origin") != origin:
            raise web.HTTPForbidden(reason="bad origin")
        c, t = request.cookies.get(COOKIE, ""), request.headers.get("X-CSRF-Token", "")
        if not (state["cookie"] and state["csrf"] and hmac.compare_digest(c.encode(), state["cookie"].encode())
                and hmac.compare_digest(t.encode(), state["csrf"].encode())):
            raise web.HTTPForbidden(reason="reload the page and try again")
        if request.content_length is not None and request.content_length > 4096:
            raise web.HTTPRequestEntityTooLarge(max_size=4096, actual_size=request.content_length)
        async with lock:
            if state["done"] or db.has_owner():
                raise web.HTTPConflict(reason="This account is already set up.")
            state["posts"] += 1
            if state["posts"] > MAX_POSTS:
                raise web.HTTPTooManyRequests(reason="too many attempts; restart setup")
            try:
                body = await request.json()
                username, password, confirm = body["username"], body["password"], body["confirm"]
                if not all(isinstance(v, str) for v in (username, password, confirm)) or len(username) > 64 or len(confirm) > 256:
                    raise ValueError
                password.encode("utf-8")
                confirm.encode("utf-8")
            except (ValueError, KeyError, TypeError, AttributeError):
                raise web.HTTPBadRequest(reason="invalid request")
            user = accounts.normalize_username(username)
            if user is None:
                raise web.HTTPBadRequest(reason="Username must be 3-32 characters: letters, digits, dot, dash or underscore, starting with a letter or digit.")
            problem = accounts.password_problem(password, user)
            if problem:
                raise web.HTTPBadRequest(reason=problem)
            if not hmac.compare_digest(password.encode(), confirm.encode()):
                raise web.HTTPBadRequest(reason="The passwords do not match.")
            async with slots:
                stored = await asyncio.get_running_loop().run_in_executor(None, accounts.hash_password, password, cfg.scrypt_n)
            try:
                db.create_owner(user, stored)  # single transaction; the CHECK(id=1) key rejects a second owner
            except accounts.OwnerExists:
                raise web.HTTPConflict(reason="This account is already set up.")
            state["done"] = True
        state["cookie"] = state["csrf"] = None
        if on_done:
            on_done()
        log.info("owner enrolled")
        return web.json_response({"ok": True, "username": user, "public_url": cfg.public_url})

    app = web.Application(middlewares=[guard], client_max_size=16 * 1024)
    app.router.add_get("/", index)
    for path in assets:
        app.router.add_get(path, asset)
    app.router.add_post("/api/setup", enroll)
    return app


async def run_setup(cfg: Config, db: accounts.AccountDB | None = None, timeout: float | None = None,
                    done_delay: float = 2.0) -> str:
    """Serve until enrollment succeeds or the timeout passes. Returns "enrolled" or "timeout"."""
    if cfg.setup_port == cfg.port:
        raise RuntimeError("the setup port must differ from the application port")
    db = db or accounts.AccountDB(cfg.state_dir)
    if db.has_owner():
        return "exists"
    stop = asyncio.Event()
    app = make_setup_app(cfg, db, on_done=lambda: asyncio.get_running_loop().call_later(done_delay, stop.set))
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", cfg.setup_port).start()  # loopback only, fixed address
    print("Owner setup is open for %d minutes at http://127.0.0.1:%d  (open it in a browser on this computer)."
          % ((timeout or cfg.setup_timeout) // 60, cfg.setup_port), flush=True)
    try:
        await asyncio.wait_for(stop.wait(), timeout or cfg.setup_timeout)
        return "enrolled"
    except asyncio.TimeoutError:
        return "timeout"
    finally:
        await runner.cleanup()
