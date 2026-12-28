"""Owner-account authentication lifecycle tests (fixtures only; no live gateway, no real account)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import stat
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiohttp import ClientSession, CookieJar
from aiohttp.test_utils import TestServer
from yarl import URL

from fakes import OWNER_PASSWORD, OWNER_USER, FakeBackend, FakeTts, enroll_owner, make_config
from test_server import Base
from voice_hermes import accounts
from voice_hermes.app import create_app
from voice_hermes.security import AuthStore
from voice_hermes.setup_server import make_setup_app, run_setup


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def all_state_bytes(state_dir: Path) -> bytes:
    return b"".join(p.read_bytes() for p in sorted(state_dir.rglob("*")) if p.is_file())


class LoginTests(Base):
    def token(self) -> str:
        return self.http.cookie_jar.filter_cookies(URL(self.base))["vh_session"].value

    async def restart(self):
        await self.server.close()
        self.server = TestServer(create_app(self.cfg, self.backend, self.tts), port=self.cfg.port)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)

    async def post_login(self, body, **kw):
        return await self.http.post(self.base + "/api/login", json=body, headers={"Origin": self.base}, **kw)

    async def test_valid_login_normal_session_cookie(self):
        r = await self.post_login(self.creds())
        self.assertEqual(r.status, 200)
        cookie = r.headers["Set-Cookie"]
        self.assertNotIn("Max-Age", cookie)  # browser-session cookie
        self.assertNotIn("Expires", cookie)
        self.assertEqual((await self.http.get(self.base + "/api/session")).status, 200)
        self.assertTrue((await (await self.http.get(self.base + "/api/session")).json())["authenticated"])

    async def test_remembered_login_has_persistent_30_day_cookie(self):
        r = await self.post_login(self.creds(remember=True))
        self.assertIn("Max-Age=%d" % (30 * 86400), r.headers["Set-Cookie"])
        self.assertTrue((await r.json())["remember"])

    async def test_username_is_case_insensitive_and_trimmed(self):
        r = await self.post_login(self.creds(username="  OWNER "))
        self.assertEqual(r.status, 200)

    async def test_invalid_credentials_are_generic(self):
        bodies = []
        for creds in (self.creds(password="wrong password value"), self.creds(username="someone-else"),
                      self.creds(username="!!", password="x")):
            r = await self.post_login(creds)
            self.assertEqual(r.status, 401)
            bodies.append(await r.text())
        self.assertEqual(len(set(bodies)), 1)
        self.assertNotIn("password", bodies[0].lower().replace("invalid username or password", ""))
        self.assertNotIn("Set-Cookie", (await self.post_login(self.creds(password="wrong password value"))).headers)

    async def test_body_types_are_checked(self):
        for body in ([], "x", 5, None, {}, {"username": OWNER_USER}, self.creds(password=12345678901234),
                     self.creds(username=["owner"]), self.creds(remember="yes"), self.creds(remember=1),
                     {"token": "abc"}, self.creds(password="\ud800")):
            r = await self.post_login(body)
            self.assertEqual(r.status, 400, body)
        r = await self.http.post(self.base + "/api/login", data=b"{not json", headers={"Origin": self.base})
        self.assertEqual(r.status, 400)
        r = await self.post_login(self.creds(password="x" * 10000))
        self.assertEqual(r.status, 413)

    async def test_session_survives_restart(self):
        csrf = await self.login()
        await self.restart()
        data = await (await self.http.get(self.base + "/api/session")).json()
        self.assertTrue(data["authenticated"])
        self.assertEqual(data["csrf"], csrf)
        self.assertEqual((await self.http.get(self.base + "/api/profiles")).status, 200)

    async def test_only_hashes_on_disk(self):
        await self.login(remember=True)
        raw = self.token()
        blob = all_state_bytes(self.cfg.state_dir)
        self.assertNotIn(raw.encode(), blob)
        self.assertNotIn(OWNER_PASSWORD.encode(), blob)
        self.assertIn(accounts.token_hash(raw).encode(), blob)
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg.state_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg.db_path).st_mode), 0o600)
        for f in self.cfg.state_dir.iterdir():
            self.assertEqual(f.stat().st_mode & 0o077, 0, f.name)

    async def test_throttle_persists_across_restart(self):
        for _ in range(5):
            self.assertEqual((await self.post_login(self.creds(password="wrong password value"))).status, 401)
        await self.restart()
        self.assertEqual((await self.post_login(self.creds())).status, 429)

    async def test_throttle_counts_parallel_guesses(self):
        rs = await asyncio.gather(*[self.post_login(self.creds(password="wrong password %d" % i)) for i in range(12)])
        self.assertLessEqual(sum(1 for r in rs if r.status == 401), 5)
        self.assertGreaterEqual(sum(1 for r in rs if r.status == 429), 7)

    async def test_success_clears_throttle(self):
        for _ in range(4):
            await self.post_login(self.creds(password="wrong password value"))
        self.assertEqual((await self.post_login(self.creds())).status, 200)
        for _ in range(4):
            self.assertEqual((await self.post_login(self.creds(password="wrong password value"))).status, 401)

    async def test_logout_revokes_durably_and_closes_live_socket(self):
        csrf = await self.login()
        raw = self.token()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        r = await self.http.post(self.base + "/api/logout", headers={"Origin": self.base, "X-CSRF-Token": csrf})
        self.assertEqual(r.status, 200)
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "signed_out")
        await self.restart()
        async with ClientSession() as fresh:  # replay the stolen/old cookie after a restart
            r = await fresh.get(self.base + "/api/profiles", headers={"Cookie": "vh_session=" + raw})
            self.assertEqual(r.status, 401)
        self.assertIsNone(AuthStore(1, db=accounts.AccountDB(self.cfg.state_dir)).get(raw))

    async def test_login_replaces_previous_session(self):
        await self.login()
        first = self.token()
        await self.login()
        self.assertNotEqual(first, self.token())
        async with ClientSession() as fresh:
            self.assertEqual((await fresh.get(self.base + "/api/profiles", headers={"Cookie": "vh_session=" + first})).status, 401)

    async def test_bootstrap_login_is_gone(self):
        (self.cfg.state_dir / "bootstrap.json").write_text("stale")
        await self.restart()
        self.assertFalse((self.cfg.state_dir / "bootstrap.json").exists())  # removed at startup, never read
        self.assertEqual((await self.post_login({"token": "stale"})).status, 400)


class StoreExpiryTests(unittest.TestCase):
    def setUp(self):
        self.cfg = make_config()
        self.clock = Clock()
        self.store = AuthStore(12 * 3600, clock=self.clock, remember_ttl=30 * 86400, state_dir=self.cfg.state_dir,
                               max_sessions=6, max_remembered=3)

    def test_normal_expires_at_12h_absolute(self):
        s = self.store.create()
        self.assertFalse(s.remember)
        self.clock.t += 12 * 3600 - 1
        self.assertIsNotNone(self.store.get(s.sid))  # reading does not extend (absolute expiry)
        self.clock.t += 1
        self.assertIsNone(self.store.get(s.sid))

    def test_remembered_expires_at_30d_absolute(self):
        s = self.store.create(remember=True)
        self.clock.t += 29 * 86400
        self.assertTrue(self.store.get(s.sid).remember)
        self.clock.t += 86400
        self.assertIsNone(self.store.get(s.sid))

    def test_remembered_sessions_are_bounded(self):
        made = []
        for _ in range(6):
            self.clock.t += 1
            made.append(self.store.create(remember=True))
        alive = [s for s in made if self.store.get(s.sid)]
        self.assertEqual(alive, made[-3:])

    def test_total_sessions_are_bounded(self):
        made = []
        for _ in range(10):
            self.clock.t += 1
            made.append(self.store.create())
        self.assertEqual(self.store.db.session_count(), 6)
        self.assertIsNone(self.store.get(made[0].sid))
        self.assertIsNotNone(self.store.get(made[-1].sid))

    def test_unknown_and_malformed_sids(self):
        for sid in (None, "", "x" * 1000, 5, "nope"):
            self.assertIsNone(self.store.get(sid))
        self.store.revoke("nope")
        self.store.revoke(None)


class PasswordTests(unittest.TestCase):
    def test_salted_scrypt(self):
        a, b = accounts.hash_password("same password 123", 2 ** 10), accounts.hash_password("same password 123", 2 ** 10)
        self.assertNotEqual(a, b)  # random salt
        self.assertTrue(a.startswith("scrypt$"))
        self.assertNotIn("same password", a)
        self.assertTrue(accounts.verify_password("same password 123", a))
        self.assertFalse(accounts.verify_password("same password 124", a))
        for bad in ("", "scrypt$x", "md5$1$8$1$aa$bb", "scrypt$99999999$8$1$QQ==$QQ=="):
            self.assertFalse(accounts.verify_password("same password 123", bad))

    def test_production_cost_is_meaningful(self):
        from voice_hermes.config import Config
        self.assertGreaterEqual(Config().scrypt_n, 2 ** 17)
        hashed = accounts.hash_password("production-cost-fixture")
        self.assertTrue(accounts.verify_password("production-cost-fixture", hashed))
        self.assertFalse(accounts.verify_password("wrong-fixture", hashed))

    def test_password_and_username_rules(self):
        self.assertIsNotNone(accounts.password_problem("short"))
        self.assertIsNone(accounts.password_problem("x" * 12))
        self.assertIsNone(accounts.password_problem("x" * 128))
        self.assertIsNotNone(accounts.password_problem("x" * 129))
        self.assertIsNotNone(accounts.password_problem(1234567890123))
        self.assertIsNotNone(accounts.password_problem("ownername123", "ownername123"))
        self.assertEqual(accounts.normalize_username(" Owner.1 "), "owner.1")
        for bad in ("ab", "a" * 33, "-abc", "has space", "bad/char", "", None, 5):
            self.assertIsNone(accounts.normalize_username(bad), bad)


class NoPublicEnrollmentBeforeOwner(Base):
    enroll = False

    async def test_setup_required_and_no_login_or_enrollment(self):
        data = await (await self.http.get(self.base + "/api/session")).json()
        self.assertEqual(data, {"authenticated": False, "setup_required": True})
        r = await self.http.post(self.base + "/api/login", json=self.creds(), headers={"Origin": self.base})
        self.assertEqual(r.status, 401)
        await self.assert_no_enrollment_routes()
        self.assertFalse(accounts.AccountDB(self.cfg.state_dir).has_owner())

    async def assert_no_enrollment_routes(self):
        h = {"Origin": self.base}
        body = {"username": "mallory", "password": "mallory-password-1", "confirm": "mallory-password-1"}
        for path in ("/api/setup", "/setup", "/api/enroll", "/api/register", "/api/signup", "/api/account",
                     "/static/setup.html", "/static/setup.js", "/setup.html", "/api/reset"):
            for method in ("get", "post", "put", "delete"):
                r = await getattr(self.http, method)(self.base + path, json=body, headers=h)
                self.assertIn(r.status, (404, 405, 401), (method, path, r.status))
        self.assertFalse(accounts.AccountDB(self.cfg.state_dir).has_owner() and
                         accounts.AccountDB(self.cfg.state_dir).owner()[0] == "mallory")


class NoPublicEnrollmentAfterOwner(NoPublicEnrollmentBeforeOwner):
    enroll = True

    async def test_setup_required_and_no_login_or_enrollment(self):
        data = await (await self.http.get(self.base + "/api/session")).json()
        self.assertEqual(data, {"authenticated": False, "setup_required": False})
        await self.assert_no_enrollment_routes()
        self.assertEqual(accounts.AccountDB(self.cfg.state_dir).owner()[0], OWNER_USER)


class SetupServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg = make_config()
        self.db = accounts.AccountDB(self.cfg.state_dir)
        self.port = self.cfg.setup_port
        self.host = "127.0.0.1:%d" % self.port
        self.origin = "http://" + self.host
        self.done = []
        self.server = TestServer(make_setup_app(self.cfg, self.db, on_done=lambda: self.done.append(1)), port=self.port)
        await self.server.start_server()
        self.http = ClientSession(cookie_jar=CookieJar(unsafe=True))
        self.addAsyncCleanup(self.http.close)
        self.addAsyncCleanup(self.server.close)

    async def page(self):
        r = await self.http.get(self.origin + "/")
        self.assertEqual(r.status, 200)
        html = await r.text()
        return r, re.search(r'name="csrf" content="([^"]+)"', html).group(1)

    def body(self, **over):
        return {"username": "alice", "password": "a long passphrase here", "confirm": "a long passphrase here", **over}

    async def enroll(self, csrf, body=None, headers=None):
        h = {"Origin": self.origin, "X-CSRF-Token": csrf, **(headers or {})}
        return await self.http.post(self.origin + "/api/setup", json=self.body() if body is None else body, headers=h)

    async def test_page_cookie_and_headers(self):
        r, csrf = await self.page()
        c = r.headers["Set-Cookie"]
        for flag in ("HttpOnly", "SameSite=Strict", "vh_setup="):
            self.assertIn(flag, c)
        self.assertIn("no-store", r.headers["Cache-Control"])
        self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])
        self.assertGreaterEqual(len(csrf), 40)
        for path in ("/app.css", "/auth.js", "/setup.js"):
            self.assertEqual((await self.http.get(self.origin + path)).status, 200, path)
        for path in ("/setup.html", "/static/app.js", "/../README.md", "/api/session", "/state/auth.db"):
            self.assertEqual((await self.http.get(self.origin + path)).status, 404, path)

    async def test_enrollment_then_login_on_main_app_without_restart(self):
        main = TestServer(create_app(self.cfg, FakeBackend(), FakeTts()), port=self.cfg.port)
        await main.start_server()
        self.addAsyncCleanup(main.close)
        base = "http://127.0.0.1:%d" % self.cfg.port
        async with ClientSession() as c:
            self.assertEqual((await (await c.get(base + "/api/session")).json())["setup_required"], True)
            _, csrf = await self.page()
            logs = []
            handler = logging.Handler()
            handler.emit = lambda rec: logs.append(rec.getMessage())
            logging.getLogger().addHandler(handler)
            self.addCleanup(logging.getLogger().removeHandler, handler)
            r = await self.enroll(csrf)
            self.assertEqual(r.status, 200, await r.text())
            out = await r.json()
            self.assertEqual(out["username"], "alice")
            self.assertEqual(self.done, [1])
            self.assertNotIn("a long passphrase here", " ".join(logs) + json.dumps(out))
            self.assertNotIn(b"a long passphrase here", all_state_bytes(self.cfg.state_dir))
            self.assertEqual((await (await c.get(base + "/api/session")).json())["setup_required"], False)
            ok = await c.post(base + "/api/login", json={"username": "ALICE", "password": "a long passphrase here"},
                              headers={"Origin": base})
            self.assertEqual(ok.status, 200)

    async def test_host_and_proxy_headers_rejected(self):
        for h in ({"Host": "localhost:%d" % self.port}, {"Host": "127.0.0.1:1"}, {"Host": "voice.example"},
                  {"Host": "127.0.0.1"}):
            self.assertEqual((await self.http.get(self.origin + "/", headers=h)).status, 421, h)
        for name in ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-IP", "Via"):
            self.assertEqual((await self.http.get(self.origin + "/", headers={name: "1.2.3.4"})).status, 403, name)
        _, csrf = await self.page()
        r = await self.enroll(csrf, headers={"X-Forwarded-For": "1.2.3.4"})
        self.assertEqual(r.status, 403)
        self.assertFalse(self.db.has_owner())

    async def test_csrf_cookie_and_origin_required(self):
        _, csrf = await self.page()
        for headers in ({"Origin": "http://localhost:%d" % self.port}, {"Origin": "https://127.0.0.1:%d" % self.port},
                        {"Origin": "https://voice.example"}, {"Origin": self.origin + "/x"}):
            r = await self.http.post(self.origin + "/api/setup", json=self.body(), headers={"X-CSRF-Token": csrf, **headers})
            self.assertEqual(r.status, 403, headers)
        r = await self.http.post(self.origin + "/api/setup", json=self.body(), headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status, 403)  # no Origin
        self.assertEqual((await self.enroll("wrong")).status, 403)
        self.assertEqual((await self.enroll("é")).status, 403)
        self.assertEqual((await self.enroll("")).status, 403)
        async with ClientSession() as other:  # right CSRF but no cookie
            r = await other.post(self.origin + "/api/setup", json=self.body(), headers={"Origin": self.origin, "X-CSRF-Token": csrf})
            self.assertEqual(r.status, 403)
        self.assertFalse(self.db.has_owner())

    async def test_post_before_any_page_load_is_rejected(self):
        self.assertEqual((await self.enroll("anything")).status, 403)

    async def test_validation(self):
        _, csrf = await self.page()
        cases = [self.body(password="short", confirm="short"), self.body(confirm="different passphrase"),
                 self.body(username="a"), self.body(username="bad name!"), self.body(password="x" * 129, confirm="x" * 129),
                 self.body(password=123456789012, confirm=123456789012), self.body(username=None),
                 {"username": "alice"}, [], self.body(password="alice", confirm="alice"),
                 self.body(password="\ud800", confirm="\ud800")]
        for body in cases:
            r = await self.enroll(csrf, body)
            self.assertEqual(r.status, 400, body)
        r = await self.enroll(csrf, self.body(password="x" * 128, confirm="x" * 128, username="bob"))
        self.assertEqual(r.status, 200)

    async def test_repeat_enrollment_rejected(self):
        _, csrf = await self.page()
        self.assertEqual((await self.enroll(csrf)).status, 200)
        r = await self.enroll(csrf, self.body(username="mallory"))
        self.assertIn(r.status, (403, 409))
        _, csrf2 = await self.page()
        self.assertEqual((await self.enroll(csrf2, self.body(username="mallory"))).status, 409)
        self.assertEqual(self.db.owner()[0], "alice")

    async def test_concurrent_enrollment_has_one_winner(self):
        _, csrf = await self.page()
        rs = await asyncio.gather(*[self.enroll(csrf, self.body(username="user%d" % i)) for i in range(6)])
        statuses = sorted(r.status for r in rs)
        self.assertEqual(statuses.count(200), 1, statuses)
        self.assertTrue(all(s in (403, 409) for s in statuses if s != 200), statuses)  # late arrivals: CSRF spent / exists

    def test_db_level_race_has_one_winner(self):
        results, barrier = [], threading.Barrier(8)

        def go(i):
            db = accounts.AccountDB(self.cfg.state_dir)
            barrier.wait()
            try:
                db.create_owner("racer%d" % i, "hash")
                results.append("ok")
            except accounts.OwnerExists:
                results.append("exists")
        ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted(results), ["exists"] * 7 + ["ok"])


class SetupLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_times_out_and_closes_port(self):
        cfg = make_config()
        self.assertEqual(await run_setup(cfg, timeout=0.3), "timeout")
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", cfg.setup_port), timeout=1).close()
        self.assertFalse(accounts.AccountDB(cfg.state_dir).has_owner())

    async def test_refuses_when_owner_exists_and_when_port_clashes(self):
        cfg = make_config()
        enroll_owner(cfg)
        self.assertEqual(await run_setup(cfg, timeout=0.3), "exists")
        cfg2 = make_config()
        cfg2.setup_port = cfg2.port
        with self.assertRaises(RuntimeError):
            await run_setup(cfg2, timeout=0.3)

    async def test_default_setup_port_is_not_the_proxied_port(self):
        from voice_hermes.config import Config
        self.assertEqual(Config().setup_port, 8798)
        self.assertNotEqual(Config().port, Config().setup_port)

    async def test_stops_itself_after_enrollment(self):
        cfg = make_config()
        task = asyncio.create_task(run_setup(cfg, timeout=10, done_delay=0.05))
        base = "http://127.0.0.1:%d" % cfg.setup_port
        async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as c:
            for _ in range(50):
                try:
                    r = await c.get(base + "/")
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            csrf = re.search(r'name="csrf" content="([^"]+)"', await r.text()).group(1)
            r = await c.post(base + "/api/setup", json={"username": "alice", "password": "a long passphrase here",
                                                        "confirm": "a long passphrase here"},
                             headers={"Origin": base, "X-CSRF-Token": csrf})
            self.assertEqual(r.status, 200)
        self.assertEqual(await asyncio.wait_for(task, 5), "enrolled")
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", cfg.setup_port), timeout=1).close()

    async def test_binds_loopback_only(self):
        import inspect
        from voice_hermes import setup_server
        src = inspect.getsource(setup_server.run_setup)
        self.assertIn('TCPSite(runner, "127.0.0.1", cfg.setup_port)', src)


class AuthExpiryOverHttp(Base):
    cfg_kw = {"session_ttl": 1.2, "remember_ttl": 3.0}

    async def test_normal_session_expires_server_side_remembered_outlives_it(self):
        await self.login()
        normal = self.http.cookie_jar.filter_cookies(URL(self.base))["vh_session"].value
        self.http.cookie_jar.clear()  # independent device; don't revoke the first session by signing in again
        await self.login(remember=True)
        remembered = self.http.cookie_jar.filter_cookies(URL(self.base))["vh_session"].value
        await asyncio.sleep(1.4)
        async with ClientSession() as c:
            self.assertEqual((await c.get(self.base + "/api/profiles", headers={"Cookie": "vh_session=" + remembered})).status, 200)
            self.assertEqual((await c.get(self.base + "/api/profiles", headers={"Cookie": "vh_session=" + normal})).status, 401)


if __name__ == "__main__":
    unittest.main()
