import inspect
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock

from fastapi import HTTPException
from fastapi.responses import Response
from starlette.requests import Request

from app.qa import auth
from app.qa.routes import OPEN_PATHS, SignInIn, StaffUpdateIn, create_router
from app.qa.store import QaRepository


def request(path, token=None):
    headers = [(b"cookie", f"{auth.SESSION_COOKIE}={token}".encode())] if token else []
    return Request({"type": "http", "method": "GET", "path": path, "headers": headers, "query_string": b"",
                    "scheme": "http", "server": ("127.0.0.1", 8050), "root_path": ""})


class UsernameTests(unittest.TestCase):
    def test_usernames(self):
        self.assertEqual(auth.make_username("Raphael Junior Mensah", set()), "raphael.mensah")
        self.assertEqual(auth.make_username("  Ivy   Doughan ", set()), "ivy.doughan")
        self.assertEqual(auth.make_username("Kwamé Asare", set()), "kwame.asare")
        self.assertEqual(auth.make_username("Edward", set()), "edward")
        self.assertEqual(auth.make_username("Ivy Doughan", {"ivy.doughan", "ivy.doughan2"}), "ivy.doughan3")
        with self.assertRaises(ValueError):
            auth.make_username("!!", set())


class SignInTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.repo = QaRepository(Path(self.directory.name) / "qa.sqlite3")
        self.id = self.repo.add_staff("Raphael Junior Mensah", "officer")["id"]

    def test_new_staff_get_a_username(self):
        self.assertEqual(self.repo.get_staff(self.id)["username"], "raphael.mensah")
        self.assertEqual(self.repo.add_staff("Raphael Mensah", "officer")["username"], "raphael.mensah2")

    def test_sign_in_session_and_sign_out(self):
        me, token = self.repo.sign_in(" Raphael.Mensah ")
        self.assertEqual(me["id"], self.id)
        self.assertEqual(self.repo.session_staff(token)["id"], self.id)
        self.repo.sign_out(token)
        self.assertIsNone(self.repo.session_staff(token))
        self.assertIsNone(self.repo.session_staff("made-up"))
        self.assertIsNone(self.repo.session_staff(None))

    def test_unknown_or_inactive_usernames_are_refused(self):
        with self.assertRaisesRegex(ValueError, "Nobody"):
            self.repo.sign_in("nobody")
        _, token = self.repo.sign_in("raphael.mensah")
        self.repo.update_staff(self.id, active=False)
        self.assertIsNone(self.repo.session_staff(token))   # deactivating signs out at once
        with self.assertRaisesRegex(ValueError, "not active"):
            self.repo.sign_in("raphael.mensah")

    def test_only_a_hash_of_the_session_is_stored(self):
        _, token = self.repo.sign_in("raphael.mensah")
        with sqlite3.connect(self.repo.path) as db:
            stored = [row[0] for row in db.execute("SELECT token_hash FROM qa_sessions")]
        self.assertEqual(stored, [auth.token_hash(token)])
        self.assertNotIn(token, stored)

    def test_staff_from_before_sign_in_get_usernames(self):
        path = Path(self.directory.name) / "old.sqlite3"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        with db:
            db.execute("""CREATE TABLE qa_staff (id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            db.execute("INSERT INTO qa_staff VALUES ('e', 'Edward', 'officer', 1, '2026-12-09', '2026-12-09')")
        repo = QaRepository(path)
        self.assertEqual(repo.list_staff()[0]["username"], "edward")
        self.assertEqual(repo.sign_in("edward")[0]["id"], "e")


class GateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.repo = QaRepository(Path(self.directory.name) / "qa.sqlite3")
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.executor.shutdown)
        self.router = create_router(settings=MagicMock(), executor=self.executor, repository=self.repo,
                                    credentials=lambda user, password: ("user", "pass"))
        self.route = {(next(iter(r.methods)), r.path): r.endpoint for r in self.router.routes}
        self.gate = self.router.dependencies[0].dependency
        self.manager = self.repo.add_staff("Pearl Amoh", "manager")
        _, self.token = self.repo.sign_in("pearl.amoh")

    def test_every_route_is_behind_the_gate(self):
        self.assertTrue(all(route.dependencies == self.router.dependencies for route in self.router.routes))
        self.assertEqual(OPEN_PATHS, {"/api/qa/auth/sign-in", "/api/qa/auth/sign-out"})

    def test_gate(self):
        for path in OPEN_PATHS:
            self.gate(request(path))   # no session needed
        for token in (None, "made-up"):
            with self.subTest(token=token), self.assertRaises(HTTPException) as missing:
                self.gate(request("/api/qa/plans", token))
            self.assertEqual(missing.exception.status_code, 401)
        self.gate(request("/api/qa/plans", self.token))

    def test_who_may_do_what(self):
        role_of = lambda method, path: inspect.signature(self.route[(method, f"/api/qa{path}")]).parameters["me"].default.dependency.__name__
        for method, path in (("POST", "/staff"), ("PATCH", "/staff/{staff_id}"),
                             ("POST", "/scorecards"), ("DELETE", "/scorecards/{scorecard_id}")):
            self.assertEqual(role_of(method, path), "manager")
        self.assertEqual(role_of("GET", "/throughput"), "supervisor")
        for method, path in (("POST", "/evaluations"), ("PUT", "/evaluations/{evaluation_id}")):
            self.assertEqual(role_of(method, path), "signed_in")

    async def test_sign_in_route_sets_a_safe_cookie(self):
        response = Response()
        result = await self.route[("POST", "/api/qa/auth/sign-in")](SignInIn(username="pearl.amoh"), response)
        self.assertEqual(result["me"]["id"], self.manager["id"])
        cookie = response.headers["set-cookie"]
        for part in (f"{auth.SESSION_COOKIE}=", "HttpOnly", "SameSite=strict", "Path=/api/qa"):
            self.assertIn(part, cookie)
        with self.assertRaises(HTTPException) as unknown:
            await self.route[("POST", "/api/qa/auth/sign-in")](SignInIn(username="nobody"), Response())
        self.assertEqual(unknown.exception.status_code, 401)

    async def test_manager_cannot_remove_their_own_access(self):
        me = self.repo.get_staff(self.manager["id"])
        update = self.route[("PATCH", "/api/qa/staff/{staff_id}")]
        for change in (StaffUpdateIn(active=False), StaffUpdateIn(role="officer")):
            with self.subTest(change=change), self.assertRaises(HTTPException) as refused:
                await update(me["id"], change, me=me)
            self.assertEqual(refused.exception.status_code, 422)
        self.assertEqual((await update(me["id"], StaffUpdateIn(name="Pearl A. Amoh"), me=me))["name"], "Pearl A. Amoh")


if __name__ == "__main__":
    unittest.main()
