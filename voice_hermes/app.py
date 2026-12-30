"""aiohttp application: auth, API, WebSocket, static UI."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time

from aiohttp import web

from . import accounts
from . import security as sec
from .backend import Backend, BackendError, GatewayBackend
from .call import VoiceCall
from .recovery import Lease
from .preview import LocalPreview
from .progress import TaskFeed
from .config import APP_DIR, Config
from .live import LiveCall, LiveProvider, LiveStatusStore, LiveStore, WsProvider, readiness
from .quick import QUICK_LABEL, QUICK_NAME, QUICK_PROFILE, QuickStore
from .quick_memory import PolicyError, QuickMemory, load_policy
from .tts import EdgeTts

log = logging.getLogger("voice_hermes")

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; media-src 'self' blob:; "
       "connect-src 'self'; worker-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


def _json(data, status=200, **kw):
    return web.json_response(data, status=status, **kw)


def create_app(config: Config, backend: Backend | None = None, tts=None, live_provider: LiveProvider | None = None, *, preview=None) -> web.Application:
    cfg = config
    db = accounts.AccountDB(cfg.state_dir)
    auth = sec.AuthStore(cfg.session_ttl, db=db, remember_ttl=cfg.remember_ttl,
                         max_sessions=cfg.max_sessions, max_remembered=cfg.max_remembered)
    hash_slots = asyncio.Semaphore(2)  # bound concurrent scrypt jobs (each uses ~128 MiB and a thread)
    dummy_hash = accounts.hash_password("not-a-real-password", cfg.scrypt_n)  # equalises timing for unknown users
    api_limiter = sec.RateLimiter(cfg.api_rate, 60.0)
    sockets: dict = {}  # auth sid -> websockets (handshaking or in a call)
    created: dict = {}  # (auth sid, profile) -> conversation ids this sign-in created (listed only after a prompt)
    from .talk import Room
    saved_quick = QuickStore(cfg.state_dir)
    qstore = Room() if cfg.talk_only else saved_quick
    lstore = LiveStore(cfg.state_dir)  # GPT-Live trial: its own conversation, history, gateway session and usage ledger
    lstatus = LiveStatusStore(cfg.state_dir)
    live_calls: set = set()  # every Live call from construction (so Clear/logout reach a call still connecting)
    live = {"epoch": 0}
    live_clear_lock = asyncio.Lock()
    # Quick Call coordination (one owner => one quick conversation). `epoch` changes on every quick start and every
    # clear: work begun under an older epoch (a slow open, a stale socket) finds it changed and discards itself.
    q = {"epoch": 0, "cleared": 0, "call": None, "done": None}  # "cleared": epoch of the latest clear
    clear_lock = asyncio.Lock()  # a clear runs alone; quick starts wait for it before reading the current id

    @web.middleware
    async def guard(request: web.Request, handler):
        if not sec.host_allowed(request.headers.get("Host"), cfg.allowed_hosts):
            return _json({"error": "bad host"}, 421)
        try:
            resp = await handler(request)
        except web.HTTPException as exc:
            resp = _json({"error": exc.reason}, exc.status)
        resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Permissions-Policy"] = "microphone=(self), camera=(), geolocation=()"
        return resp

    def session_of(request: web.Request):
        return auth.get(request.cookies.get(sec.COOKIE))

    def require_api(request: web.Request, mutating: bool = False):
        s = session_of(request)
        if s is None:
            raise web.HTTPUnauthorized(reason="sign in required")
        if not api_limiter.allow(s.limiter_key):
            raise web.HTTPTooManyRequests(reason="rate limited")
        if mutating:
            if not sec.origin_allowed(request.headers.get("Origin"), cfg.allowed_origins):
                raise web.HTTPForbidden(reason="bad origin")
            import hmac
            if not hmac.compare_digest(request.headers.get("X-CSRF-Token", "").encode(), s.csrf.encode()):
                raise web.HTTPForbidden(reason="bad csrf token")
        return s

    async def health(request):
        return _json({"ok": True})

    async def api_session(request):
        s = session_of(request)
        if s:
            return _json({"authenticated": True, "csrf": s.csrf, "remember": s.remember})
        # setup_required lets the UI say the one-time local setup is pending; there is no public enrollment route.
        return _json({"authenticated": False, "setup_required": not db.has_owner()})

    async def run_hash(fn, *args):
        async with hash_slots:
            return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

    async def login(request):
        if not sec.origin_allowed(request.headers.get("Origin"), cfg.allowed_origins):
            raise web.HTTPForbidden(reason="bad origin")
        if request.content_length is not None and request.content_length > 4096:
            raise web.HTTPRequestEntityTooLarge(max_size=4096, actual_size=request.content_length)
        peer = "peer:" + (request.remote or "?")
        keys = (peer, "peer:*")
        if any(db.throttle_blocked(k, cfg.login_attempts, cfg.login_window) for k in keys):
            raise web.HTTPTooManyRequests(reason="too many attempts; try again later")
        try:
            body = await request.json()
            username, password, remember = body["username"], body["password"], body.get("remember", False)
            if (not isinstance(username, str) or not isinstance(password, str) or not isinstance(remember, bool)
                    or len(username) > 64 or len(password) > 256):
                raise ValueError
            password.encode("utf-8")  # reject malformed JSON Unicode before dispatching a hash job
        except (ValueError, KeyError, TypeError, AttributeError):
            raise web.HTTPBadRequest(reason="invalid request")
        # Count the attempt BEFORE the slow hash so a burst of parallel guesses cannot out-run the limit.
        for k in keys:
            db.throttle_hit(k, cfg.login_window)
        owner = db.owner()
        user = accounts.normalize_username(username)
        stored = owner[1] if owner else dummy_hash
        ok = await run_hash(accounts.verify_password, password, stored)
        if not (owner and user and ok and user == owner[0]):
            raise web.HTTPUnauthorized(reason="Invalid username or password")
        db.throttle_clear(*keys)
        old = session_of(request)
        if old:
            auth.revoke(old.sid)
        s = auth.create(remember)
        resp = _json({"authenticated": True, "csrf": s.csrf, "remember": s.remember})
        # Normal sign-in: a browser-session cookie (no Max-Age). Remembered: persistent cookie matching the server expiry.
        extra = {"max_age": int(cfg.remember_ttl)} if remember else {}
        resp.set_cookie(sec.COOKIE, s.sid, httponly=True, secure=cfg.secure_cookie, samesite="Strict", path="/", **extra)
        return resp

    async def logout(request):
        s = require_api(request, mutating=True)
        auth.revoke(s.sid)
        for key in [k for k in created if k[0] == s.sid]:
            created.pop(key, None)
        # Revocation must reach live calls too: close every socket bound to this auth session.
        for call in [c for c in request.app["calls"] if c.auth_sid == s.sid]:
            await call.terminate("signed_out")
        for ws_ in list(sockets.get(s.sid, ())):
            try:
                await ws_.close()
            except Exception:
                pass
        resp = _json({"ok": True})
        resp.del_cookie(sec.COOKIE, path="/")
        return resp

    async def profile_names() -> list:
        return [p["name"] for p in await backend.list_profiles()]

    async def api_profiles(request):
        require_api(request)
        try:
            profiles = [dict(p, label=QUICK_NAME) if p.get("name") == QUICK_PROFILE else p
                        for p in await backend.list_profiles()]  # display only: the profile stays "default"
            return _json({"profiles": profiles, "task_feed": True})
        except BackendError as exc:
            log.warning("backend error: %s", exc)
            return _json({"error": "backend unavailable"}, 502)


    async def api_quick(request):
        require_api(request)
        memory = qmem.status() if qmem is not None else qmem_state  # a word only: never a profile, path or fact
        return _json({"label": quick_label, "name": QUICK_NAME, **({"talk_only": True} if cfg.talk_only else {}),
                      **({"memory": memory} if memory != "off" else {}),
                      "has_conversation": qstore.current() is not None})

    async def released(call, done) -> bool:
        """Wait until the call's handler is done AND its backend session is really closed (the shielded cleanup can
        outlive the handler). True if released in time."""
        try:
            if done is not None:
                await asyncio.wait_for(done.wait(), 15)
            if call is not None:
                await asyncio.wait_for(call.cleaned.wait(), 15)
            return True
        except asyncio.TimeoutError:
            return False

    async def end_quick_call() -> None:
        """Terminate the live quick call (if any) and wait until its gateway worker is released."""
        call, done = q["call"], q["done"]
        if call is not None:
            await call.terminate("quick_cleared")
        if not await released(call, done):
            log.warning("quick call did not release in time")

    async def api_quick_clear(request):
        require_api(request, mutating=True)
        q["epoch"] += 1  # any quick start still opening a conversation is now stale and will discard it
        q["cleared"] = q["epoch"]
        if qmem is not None:
            qmem.drop_waiting()  # preferences already stored stay (disclosed in Settings)
        async with clear_lock:  # overlapping clears run one at a time; starts after this one wait for it
            # Snapshot the exact conversation being cleared. Starts that began before are stale (epoch) and starts
            # that begin now wait on this lock, so nothing can change `current` until we are done: only THAT id is
            # retired, never a newer conversation that appears while the old call is being ended.
            target = qstore.current()
            try:
                await end_quick_call()
            finally:
                if target is not None:
                    qstore.retire(target)
        return _json({"ok": True, "cleared": target is not None})

    leases=set()
    reservations=set()

    async def serve_call(call,hello,mode,done=None):
        original=call.ws
        lease=Lease(call,mode) if hello.get('recover') is True else None
        if lease:
            call.ws=lease
            leases.add(lease)
            reservations.discard((call.auth_sid,original))
        app['calls'].add(call)

        async def own():
            try:
                await call.run()
            finally:
                app['calls'].discard(call)
                if lease:
                    leases.discard(lease)
                    await lease.close()
                if done:
                    if q['call'] is call:q['call']=q['done']=None
                    done.set()
        if not lease:return await own()
        released=lease.released
        lease.task=asyncio.create_task(own())
        lease.task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        try:await released.wait()
        finally:lease.detach(original)

    async def abandon(request):
        s=require_api(request,mutating=True)
        try:body=await request.json()
        except ValueError:raise web.HTTPBadRequest()
        if isinstance(body,dict):
            for lease in list(leases):
                if lease.matches(s.sid,body.get('mode'),body.get('resume')):
                    await lease.call.terminate('ended')
        return _json({'ok':True})

    async def ws_quick(request, s, ws, hello):
        """Quick Call: always the real default profile and its own conversation; every selector is ignored."""
        q["epoch"] += 1
        my = q["epoch"]
        old_call, old_done = q["call"], q["done"]
        if old_call is not None:  # a newer start supersedes the older one, and waits for its worker to be released
            await old_call.terminate("superseded")
            if not await released(old_call, old_done):
                log.warning("superseded quick call did not release in time")
        async with clear_lock:  # a clear in progress finishes (and retires its conversation) before we read the current id
            pass
        if q["epoch"] != my:  # a clear or a newer start arrived while we waited: we are stale, open nothing
            if not ws.closed:
                reason = "quick_cleared" if q["cleared"] > my else "superseded"
                await ws.send_json({"type": "closed", "reason": reason})
            return
        requested = qstore.current()  # never taken from the browser
        sess = None
        try:
            try:
                if cfg.talk_only:
                    sess = await qstore.open(cfg)
                else:
                    sess = await backend.open(QUICK_PROFILE, requested, quick=True)
            except BackendError as exc:
                log.warning("quick open failed: %s", exc)
                busy = "busy on another surface" in str(exc)
                await ws.send_json({"type": "error", "message": (
                    "Quick Call is busy on another surface; try again when it is idle." if busy
                    else "Quick Call could not start.")})
                return
            if q["epoch"] != my or auth.get(s.sid) is None or ws.closed:
                # Cleared, superseded or signed out while opening: discard. A conversation THIS start created is retired
                # so it can never become anyone's quick conversation; a resumed one is only released.
                if requested is None and sess.session_id and qstore.current() != sess.session_id:
                    qstore.retire(sess.session_id)
                reason = "signed_out" if auth.get(s.sid) is None else ("quick_cleared" if q["cleared"] > my else "superseded")
                if not ws.closed:
                    await ws.send_json({"type": "closed", "reason": reason})
                return
            if sess.session_id and qstore.current() != sess.session_id:
                qstore.set_current(sess.session_id)
            if qmem is not None:  # conversation engine only; reads and writes happen in the background
                sess.memory = qmem.bind(lambda: auth.get(s.sid) is not None)
            call = VoiceCall(ws, cfg, sess, tts_impl, preview=preview, auth_ok=lambda: auth.get(s.sid) is not None, auth_sid=s.sid,
                             ready_extra={"mode": "quick", "label": quick_label})
            sess = None  # ownership passes to the call, which closes it
            done = asyncio.Event()
            q["call"], q["done"] = call, done
            await serve_call(call,hello,'quick',done)
        finally:
            if sess is not None:
                await sess.close()

    async def api_live(request):
        require_api(request)
        return _json(readiness(cfg, lstore, lstatus))

    async def api_live_clear(request):
        require_api(request, mutating=True)
        live["epoch"] += 1  # any Live start still connecting is now stale and discards itself
        async with live_clear_lock:  # starts arriving meanwhile are refused, so only THIS conversation is retired
            target = lstore.current_id()
            calls = list(live_calls)
            try:
                for c in calls:
                    await c.terminate("live_cleared")
                for c in calls:
                    try:
                        await asyncio.wait_for(c.cleaned.wait(), cfg.live_close_timeout + cfg.live_open_release + 15)
                    except asyncio.TimeoutError:
                        log.warning("live call did not release in time")
            finally:
                if target is not None:
                    lstore.retire(target)
        return _json({"ok": True, "cleared": target is not None})

    _releases: set = set()

    async def _release_when_cleaned(call, app):
        try:
            await asyncio.wait_for(call.cleaned.wait(), cfg.live_close_timeout + cfg.live_open_release
                                   + cfg.live_backend_close_timeout + cfg.live_task_cancel_timeout + 30)
        except asyncio.TimeoutError:
            log.warning("live call cleanup did not finish; releasing its slot anyway")
        finally:
            live_calls.discard(call)
            app["calls"].discard(call)

    async def ws_live(request, s, ws):
        """GPT-Live trial: server-owned relay. Every selector from the browser is ignored; no fallback to another engine."""
        async def refuse(code, message):
            await ws.send_json({"type": "error", "message": message, "code": code})
            await ws.send_json({"type": "closed", "reason": "live_unavailable", "code": code})

        # Everything up to registering the call is synchronous, so the concurrency cap and Clear cannot be raced.
        info = readiness(cfg, lstore, lstatus)
        if not info["available"]:
            return await refuse(info["state"], " ".join(x for x in (info["message"], info["detail"]) if x))
        if live_clear_lock.locked():
            return await refuse("live_clearing", "Live is being cleared. Try again in a moment.")
        if len(live_calls) >= cfg.live_max_concurrent:
            return await refuse("live_busy", "Live is already running. End that call first.")
        my = live["epoch"]
        conv_id = lstore.ensure()
        max_seconds = min(cfg.live_max_seconds, cfg.live_daily_seconds - lstore.used_today())
        call = LiveCall(ws, cfg, provider_impl, backend, lstore, lstatus, conv_id,
                        auth_ok=lambda: auth.get(s.sid) is not None, auth_sid=s.sid,
                        epoch_ok=lambda: live["epoch"] == my, max_seconds=max_seconds)
        live_calls.add(call)
        request.app["calls"].add(call)
        try:
            reason = await call.run()
        finally:
            if call.cleaned.is_set():
                live_calls.discard(call)
                request.app["calls"].discard(call)
            else:
                # The handler was cancelled while the call still owns a provider session / Hermes worker: the slot (and the
                # call's registration, which Clear / shutdown use) is released only when its cleanup has finished.
                release = asyncio.ensure_future(_release_when_cleaned(call, request.app))
                _releases.add(release)
                release.add_done_callback(_releases.discard)
        log.info("live call ended: %s final=%s", reason, call.final)

    async def checked_profile(request: web.Request) -> str:
        name = request.match_info["profile"]
        if not sec.PROFILE_RE.match(name) or name not in await profile_names():
            raise web.HTTPNotFound(reason="unknown profile")
        return name

    async def api_tasks(request):
        session = require_api(request)
        if 'Origin' in request.headers and not sec.origin_allowed(request.headers['Origin'], cfg.allowed_origins):
            raise web.HTTPForbidden(reason='bad origin')
        if request.query_string:
            raise web.HTTPBadRequest(reason='unexpected parameters')
        try:
            name = await checked_profile(request)
            tasks = await asyncio.to_thread(lambda: TaskFeed(cfg, name).list())
        except (BackendError, OSError, ValueError, sqlite3.Error):
            return _json({'error': 'task status unavailable'}, 503)
        if auth.get(session.sid) is None:
            raise web.HTTPUnauthorized(reason='sign in required')
        return _json({'profile': name, 'tasks': tasks, 'now': int(time.time())})

    async def api_sessions(request):
        require_api(request)
        name = await checked_profile(request)
        try:
            hidden = saved_quick.hidden_ids() | lstore.hidden_gateway_ids()  # Quick's and Live's own conversations are never topics
            return _json({"profile": name, "sessions": [r for r in await backend.list_sessions(name)
                                                        if r.get("id") not in hidden]})
        except BackendError as exc:
            log.warning("backend error: %s", exc)
            return _json({"error": "backend unavailable"}, 502)

    async def ws_voice(request: web.Request):
        s = session_of(request)
        if s is None:
            raise web.HTTPUnauthorized(reason="sign in required")
        if not sec.origin_allowed(request.headers.get("Origin"), cfg.allowed_origins):
            raise web.HTTPForbidden(reason="bad origin")
        if not api_limiter.allow(s.limiter_key):
            raise web.HTTPTooManyRequests(reason="rate limited")
        if len(sockets.get(s.sid, ())) >= cfg.max_calls_per_identity:
            raise web.HTTPTooManyRequests(reason="too many concurrent calls for this sign-in")
        ws = web.WebSocketResponse(max_msg_size=cfg.max_ws_message, heartbeat=None)
        sockets.setdefault(s.sid, set()).add(ws)  # registered before any await so the cap cannot be raced
        sess = None
        reserved=False
        try:
            await ws.prepare(request)
            try:
                hello = await asyncio.wait_for(ws.receive_json(), 10)
            except (asyncio.TimeoutError, ValueError, TypeError):
                await ws.send_json({"type": "error", "message": "hello expected"})
                return ws
            import hmac
            if (not isinstance(hello, dict) or hello.get("type") != "hello"
                    or not hmac.compare_digest(str(hello.get("csrf", "")).encode("utf-8", "surrogatepass"), s.csrf.encode())):
                await ws.send_json({"type": "error", "message": "bad csrf token"})
                return ws
            mode = hello.get("mode")
            if mode not in (None, "normal", "quick", "live"):
                await ws.send_json({"type": "error", "message": "unknown call mode"})
                return ws
            if 'resume' in hello:
                if not any(k in hello for k in ('profile','session_id')) and mode in ('quick','normal'):
                    for lease in list(leases):
                        if not lease.matches(s.sid,mode,hello['resume']):continue
                        released=await lease.rejoin(ws,s.sid,mode,hello)
                        if released is not None:
                            try:await released.wait()
                            finally:lease.detach(ws)
                            return ws
                await ws.send_json(dict(type='closed',reason='resume_failed'))
                return ws
            # Count logical calls even if their network transport has disappeared.
            if sum(sid==s.sid for sid,_ in reservations)+sum(x.call.auth_sid==s.sid for x in leases)>=cfg.max_calls_per_identity:
                await ws.send_json(dict(type='closed',reason='call_limit'))
                return ws
            reserved=True
            reservations.add((s.sid,ws))
            if mode == "quick":
                await ws_quick(request, s, ws, hello)
                return ws
            if mode == "live":
                await ws_live(request, s, ws)
                return ws
            profile, sid = hello.get("profile"), hello.get("session_id")
            if not isinstance(profile, str) or not sec.PROFILE_RE.match(profile) or profile not in await profile_names():
                await ws.send_json({"type": "error", "message": "unknown profile"})
                return ws
            if sid is not None:
                # Cross-profile isolation: the id must be one of THIS profile's own stored conversations.
                known = {row.get("id") for row in await backend.list_sessions(profile)}
                known |= created.get((s.sid, profile), set())  # a conversation THIS sign-in just created
                if (not isinstance(sid, str) or not sec.SESSION_ID_RE.match(sid) or sid not in known
                        or saved_quick.is_quick(sid) or lstore.is_live_gateway(sid)):  # Quick's/Live's own conversations are not topics
                    await ws.send_json({"type": "error", "message": "unknown conversation for this profile"})
                    return ws
            try:
                sess = await backend.open(profile, sid)
            except BackendError as exc:
                await ws.send_json({"type": "error", "message": ("this conversation is busy on another surface; try again when it is idle"
                                                       if "busy on another surface" in str(exc) else "could not open conversation")})
                log.warning("open failed: %s", exc)
                return ws
            if auth.get(s.sid) is None:  # signed out / expired while the conversation was opening
                await ws.send_json({"type": "closed", "reason": "signed_out"})
                return ws
            if sid is None and sess.session_id:
                bucket = created.setdefault((s.sid, profile), set())
                if len(bucket) < 100:
                    bucket.add(sess.session_id)
            call = VoiceCall(ws, cfg, sess, tts_impl, preview=preview, auth_ok=lambda: auth.get(s.sid) is not None, auth_sid=s.sid)
            sess = None  # ownership passes to the call, which closes it
            await serve_call(call,hello,'normal')
        finally:
            if sess is not None:
                await sess.close()
            if reserved:reservations.discard((s.sid,ws))
            socks = sockets.get(s.sid)
            if socks is not None:
                socks.discard(ws)
                if not socks:
                    sockets.pop(s.sid, None)
            if not ws.closed:
                await ws.close()
        return ws

    async def index(request):
        return web.FileResponse(cfg.static_dir / "index.html")

    tts_impl = tts or EdgeTts(cfg.tts_voice)
    provider_impl = live_provider or WsProvider(cfg.live_url)
    if preview is None:
        from .preview import PYTHON as preview_python
        preview = LocalPreview(enabled=backend is None and bool(preview_python))
    backend = backend or GatewayBackend(cfg)
    qmem, qmem_state = None, "off"
    if cfg.quick_memory is not None:
        try:
            if not cfg.talk_only:
                raise PolicyError("the conversation engine is required")
            policy = load_policy(cfg.quick_memory, APP_DIR)
            if policy is not None:
                qmem = QuickMemory(policy, backend.quick_memory, lambda: accounts.owner_scope(cfg.state_dir))
        except PolicyError as exc:
            qmem_state = "unavailable"
            log.warning("quick memory disabled: %s", exc)
    # "Read-only" only while memory is off; "No actions" only for the engine that cannot act.
    memory_off = qmem is None and qmem_state == "off"
    quick_label = QUICK_LABEL + ((' · Read-only' if memory_off else ' · No actions') if cfg.talk_only else '')
    app =web.Application(middlewares=[guard], client_max_size=64 * 1024)
    app.cleanup_ctx.append(preview.lifecycle)
    app["calls"] = set()
    app["config"] = cfg
    app.router.add_get("/healthz", health)
    app.router.add_get("/api/session", api_session)
    app.router.add_post("/api/login", login)
    app.router.add_post("/api/logout", logout)
    app.router.add_post("/api/voice/end", abandon)
    app.router.add_get("/api/quick", api_quick)
    app.router.add_post("/api/quick/clear", api_quick_clear)
    app.router.add_get("/api/live", api_live)
    app.router.add_post("/api/live/clear", api_live_clear)
    app["live_calls"] = live_calls

    async def on_shutdown(_app):
        """Server stop: end every Live call so the provider session gets session.close (bounded) before exit."""
        active=list(leases)
        await asyncio.gather(*(x.close() for x in active),return_exceptions=True)
        await asyncio.gather(*(x.task for x in active),return_exceptions=True)
        calls = list(live_calls)
        for c in calls:
            await c.terminate("server_shutdown")
        await asyncio.gather(*(asyncio.wait_for(c.cleaned.wait(), cfg.live_close_timeout + cfg.live_open_release + 10) for c in calls),
                             return_exceptions=True)
        if qmem is not None:
            await qmem.close()
    app.on_shutdown.append(on_shutdown)
    app.router.add_get("/api/profiles", api_profiles)
    app.router.add_get("/api/profiles/{profile}/sessions", api_sessions)
    app.router.add_get("/api/profiles/{profile}/tasks", api_tasks)
    app.router.add_get("/ws/voice", ws_voice)
    app.router.add_get("/", index)
    app.router.add_static("/static/", cfg.static_dir, follow_symlinks=False)
    return app
