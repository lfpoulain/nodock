from __future__ import annotations

import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from nodock import totp
from nodock.config import get_settings
from nodock.security import (
    PENDING_LOGIN_COOKIE,
    SESSION_COOKIE,
    disable_totp,
    totp_enabled,
    totp_pending_secret,
)

TEMPLATES = Path(__file__).resolve().parents[1] / "nodock" / "templates"


class TotpTests(unittest.TestCase):
    def test_rfc6238_vector(self):
        # RFC 6238 appendix B, SHA-1 secret "12345678901234567890", last 6 of the 8 digits.
        secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
        self.assertEqual(totp.code_at(secret, totp.current_step(59)), "287082")
        self.assertEqual(totp.code_at(secret, totp.current_step(1111111109)), "081804")

    def test_window_replay_and_garbage(self):
        secret = totp.generate_secret()
        now = 1_000_000_000.0
        step = totp.current_step(now)
        self.assertEqual(totp.matching_step(secret, totp.code_at(secret, step - 1), now), step - 1)
        self.assertEqual(totp.matching_step(secret, totp.code_at(secret, step + 1), now), step + 1)
        self.assertIsNone(totp.matching_step(secret, totp.code_at(secret, step - 2), now))
        self.assertIsNone(totp.matching_step(secret, totp.code_at(secret, step), now, after=step))
        for garbage in ("", "12345", "abcdef", "1234567"):
            self.assertIsNone(totp.matching_step(secret, garbage, now))
        self.assertIsNone(totp.matching_step("not base32 !", "123456", now))

    def test_provisioning_uri(self):
        uri = totp.provisioning_uri("ABCD", "admin")
        self.assertTrue(uri.startswith("otpauth://totp/NoDock%3Aadmin?secret=ABCD&issuer=NoDock"))


class TemplateCspTests(unittest.TestCase):
    def test_no_inline_script_or_handler(self):
        """script-src 'self' blocks inline code: every script must come from /static or be JSON data."""
        for template in TEMPLATES.rglob("*.html"):
            text = template.read_text(encoding="utf-8")
            for tag in re.findall(r"<script\b[^>]*>", text):
                with self.subTest(template=template.name, tag=tag):
                    self.assertTrue('src="/static/' in tag or 'type="application/json"' in tag)
            with self.subTest(template=template.name):
                self.assertIsNone(re.search(r"\son[a-z]+=", text))
                self.assertNotIn("javascript:", text)


class HardenedWebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = replace(
            get_settings(), home=Path(self.tmp.name), admin_password="admin", pm2_binary="/absent-test-pm2"
        )
        from nodock.web.application import create_app

        self.app = create_app(self.settings)
        self.client = TestClient(self.app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def run_db(self, action):
        async def go():
            async with self.app.state.session_factory() as db:
                return await action(db)

        return self.client.portal.call(go)

    def login(self, password: str = "admin"):
        return self.client.post(
            "/login", data={"username": "admin", "password": password}, follow_redirects=False
        )

    def csrf(self) -> str:
        return re.search(r'name="csrf_token" value="([^"]+)"', self.client.get("/settings").text).group(1)

    def post(self, path: str, **data):
        return self.client.post(path, data={"csrf_token": self.csrf(), **data}, follow_redirects=False)

    def test_api_docs_are_not_published(self):
        for path in ("/docs", "/redoc", "/openapi.json"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_security_headers(self):
        for path in ("/login", "/static/app.css", "/health"):
            with self.subTest(path=path):
                headers = self.client.get(path).headers
                self.assertIn("script-src 'self';", headers["content-security-policy"])
                self.assertIn("frame-ancestors 'none'", headers["content-security-policy"])
                self.assertEqual(headers["x-frame-options"], "DENY")
                self.assertEqual(headers["x-content-type-options"], "nosniff")
                self.assertNotIn("strict-transport-security", headers)
                self.assertNotIn("server", headers)
        self.assertEqual(self.client.get("/login").headers["cache-control"], "no-store")
        self.assertNotEqual(self.client.get("/static/app.css").headers.get("cache-control"), "no-store")

    def test_hsts_only_over_https(self):
        self.app.state.settings = replace(self.settings, secure_cookies=True)
        self.assertIn("max-age=", self.client.get("/login").headers["strict-transport-security"])

    def test_two_factor_lifecycle(self):
        self.login()
        page = self.client.get("/settings")
        self.assertIn('action="/settings/2fa/start"', page.text)

        self.assertEqual(self.post("/settings/2fa/start").status_code, 303)
        secret = self.run_db(totp_pending_secret)
        self.assertIsNotNone(secret)
        page = self.client.get("/settings")
        self.assertIn(totp.format_secret(secret), page.text)
        self.assertIn("otpauth://totp/", page.text)
        self.assertFalse(self.run_db(totp_enabled))  # not required until a code confirms it

        wrong = self.post("/settings/2fa/confirm", code="000000" if totp.code_at(secret, totp.current_step()) != "000000" else "111111")
        self.assertIn("totp_error=", wrong.headers["location"])
        step = totp.current_step()
        enabled = self.post("/settings/2fa/confirm", code=totp.code_at(secret, step))
        self.assertIn("totp_status=enabled", enabled.headers["location"])
        self.assertTrue(self.run_db(totp_enabled))
        self.assertEqual(self.client.get("/settings").status_code, 200)  # this browser keeps a session

        # A new login: the password alone gives no session.
        self.client.cookies.clear()
        response = self.login()
        self.assertEqual(response.headers["location"], "/login/2fa")
        self.assertIsNone(self.client.cookies.get(SESSION_COOKIE))
        pending = self.client.cookies.get(PENDING_LOGIN_COOKIE)
        self.assertTrue(pending)
        self.assertIn("/login", self.client.get("/", follow_redirects=False).headers["location"])

        # The 2FA-step cookie is signed with the session key but is never accepted as a session.
        self.client.cookies.set(SESSION_COOKIE, pending)
        self.assertIn("/login", self.client.get("/", follow_redirects=False).headers["location"])
        self.client.cookies.delete(SESSION_COOKIE)

        # The code used to enable the 2FA cannot be replayed.
        replay = self.client.post("/login/2fa", data={"code": totp.code_at(secret, step)}, follow_redirects=False)
        self.assertEqual(replay.status_code, 401)
        ok = self.client.post("/login/2fa", data={"code": totp.code_at(secret, step + 1)}, follow_redirects=False)
        self.assertEqual(ok.status_code, 303, ok.text)
        self.assertEqual(ok.headers["location"], "/")
        self.assertEqual(self.client.get("/", follow_redirects=False).status_code, 200)

        # Turning it off needs the password and a fresh code.
        bad = self.post("/settings/2fa/disable", current_password="wrong", code=totp.code_at(secret, step + 1))
        self.assertIn("totp_error=", bad.headers["location"])
        self.assertTrue(self.run_db(totp_enabled))

    def test_pending_login_page_needs_a_right_password(self):
        self.assertEqual(self.client.get("/login/2fa", follow_redirects=False).headers["location"], "/login")
        response = self.client.post("/login/2fa", data={"code": "123456"}, follow_redirects=False)
        self.assertIn("/login", response.headers["location"])

    def test_server_command_turns_two_factor_off(self):
        self.login()
        self.post("/settings/2fa/start")
        secret = self.run_db(totp_pending_secret)
        self.post("/settings/2fa/confirm", code=totp.code_at(secret, totp.current_step()))
        self.assertTrue(self.run_db(totp_enabled))
        self.run_db(lambda db: disable_totp(db))
        self.assertFalse(self.run_db(totp_enabled))
        self.client.cookies.clear()
        self.assertEqual(self.login().headers["location"], "/")


if __name__ == "__main__":
    unittest.main()
