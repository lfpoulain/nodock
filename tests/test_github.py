from __future__ import annotations

import asyncio
import base64
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from nodock.config import get_settings
from nodock.services import git_remote, github_app
from nodock.services.github_app import Connection, GitHubError, parse_repo

TOKEN = "ghs_" + "x" * 36


class FakeGitHub:
    """The few GitHub API answers NoDock needs, recorded per call."""

    def __init__(self, repos=("acme/private-api",), files=None):
        self.repos = list(repos)
        self.files = files or {}
        self.calls: list[tuple[str, str, str | None, str | None]] = []

    def __call__(self, method, path, token, jwt, body, raw):
        self.calls.append((method, path, token, jwt))
        if path.startswith("/app-manifests/"):
            return {"id": 42, "slug": "nodock-abc123", "owner": {"login": "acme"},
                    "html_url": "https://github.com/apps/nodock-abc123", "pem": "PEM"}
        if path.startswith("/app/installations/") and path.endswith("/access_tokens"):
            assert jwt and body == {"permissions": {"contents": "read", "metadata": "read"}}
            return {"token": TOKEN}
        if path.startswith("/app/installations/"):
            return {"app_id": 42 if path.endswith("/7") else 99}
        if path.startswith("/installation/repositories"):
            assert token == TOKEN
            return {"repositories": [
                {"full_name": name, "private": True, "clone_url": f"https://github.com/{name}.git"} for name in self.repos
            ]}
        if path.startswith("/repos/"):
            assert raw and token == TOKEN
            name = path.split("/contents/")[1].split("?")[0]
            return self.files.get(name)
        raise AssertionError(path)


class GitHubTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = replace(get_settings(), home=Path(self.tmp.name), admin_password="admin",
                                pm2_binary="/absent-test-pm2")
        self.settings.data_dir.mkdir(parents=True)
        github_app.configure(self.settings)
        self.fake = FakeGitHub(files={"package.json": '{"name": "private-api"}'})
        for target, value in (("_request", self.fake), ("_app_jwt", lambda *_: "signed.jwt")):
            patcher = patch.object(github_app, target, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        github_app.configure(get_settings())
        self.tmp.cleanup()

    def connect(self, installation_id=7):
        github_app._save_connection(
            self.settings,
            Connection(app_id=42, slug="nodock-abc123", owner="acme", html_url="https://github.com/apps/nodock-abc123",
                       installation_id=installation_id),
        )
        github_app.forget_cache()


class RepoParsingTests(unittest.TestCase):
    def test_github_urls(self):
        for url in ("https://github.com/acme/api", "https://github.com/acme/api.git", "https://github.com/acme/api/"):
            self.assertEqual(parse_repo(url).key, "acme/api")
            self.assertEqual(parse_repo(url).original, "")
        for url in ("git@github.com:acme/api.git", "ssh://git@github.com/acme/api.git"):
            repo = parse_repo(url)
            self.assertEqual((repo.key, repo.original, repo.https_url), ("acme/api", url, "https://github.com/acme/api.git"))
        for url in ("https://gitlab.com/acme/api", "https://github.com/acme", "https://user:pw@github.com/acme/api",
                    "https://github.com/acme/api/tree/main", "http://github.com/acme/api", "/srv/repo.git",
                    "https://github.com/-acme/api", "https://github.com/acme/.."):
            self.assertIsNone(parse_repo(url), url)


class GitAuthTests(GitHubTestCase):
    def run_async(self, coroutine):
        return asyncio.run(coroutine)

    def test_nothing_without_connection(self):
        self.assertEqual(self.run_async(github_app.git_auth_env("https://github.com/acme/private-api")), {})
        self.connect(installation_id=None)
        self.assertEqual(self.run_async(github_app.git_auth_env("https://github.com/acme/private-api")), {})
        self.assertEqual(self.fake.calls, [])

    def test_header_scoped_to_covered_repository_only(self):
        self.connect()
        env = self.run_async(github_app.git_auth_env("https://github.com/acme/private-api.git"))
        self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://github.com/acme/private-api.git.extraHeader")
        expected = "Authorization: Basic " + base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], expected)
        self.assertNotIn(TOKEN, json.dumps({key: value for key, value in env.items() if "VALUE" not in key}))
        # Other repositories, other hosts: untouched (public repos keep working as before).
        self.assertEqual(self.run_async(github_app.git_auth_env("https://github.com/acme/other")), {})
        self.assertEqual(self.run_async(github_app.git_auth_env("https://gitlab.com/acme/private-api")), {})

    def test_ssh_url_is_rewritten_for_the_command(self):
        self.connect()
        env = self.run_async(github_app.git_auth_env("git@github.com:acme/private-api.git"))
        self.assertEqual(env["GIT_CONFIG_COUNT"], "3")
        self.assertEqual(env["GIT_CONFIG_KEY_2"], "url.https://github.com/acme/private-api.git.insteadOf")
        self.assertEqual(env["GIT_CONFIG_VALUE_2"], "git@github.com:acme/private-api.git")

    def test_token_and_repository_list_are_cached(self):
        self.connect()
        for _ in range(3):
            self.run_async(github_app.git_auth_env("https://github.com/acme/private-api"))
        paths = [call[1] for call in self.fake.calls]
        self.assertEqual(sum(path.endswith("/access_tokens") for path in paths), 1)
        self.assertEqual(sum(path.startswith("/installation/repositories") for path in paths), 1)

    def test_detection_reads_private_files_through_the_api(self):
        self.connect()
        content = self.run_async(git_remote.read_remote_text_file("https://github.com/acme/private-api", "main", "package.json"))
        self.assertEqual(json.loads(content)["name"], "private-api")
        with self.assertRaises(FileNotFoundError):
            self.run_async(git_remote.read_remote_text_file("https://github.com/acme/private-api", "main", "pyproject.toml"))

    def test_git_commands_receive_the_extra_environment(self):
        async def fake_env(url):
            return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "nodock.probe", "GIT_CONFIG_VALUE_0": url}

        with patch.object(github_app, "git_auth_env", side_effect=fake_env):
            code, stdout, _ = self.run_async(git_remote._run_git(
                ["config", "--get", "nodock.probe"], timeout=10, message="test", auth_url="https://github.com/acme/x",
            ))
        self.assertEqual((code, stdout.decode().strip()), (0, "https://github.com/acme/x"))

    def test_installation_must_belong_to_our_app(self):
        self.connect(installation_id=None)
        with self.assertRaises(GitHubError):
            self.run_async(github_app.finish_installation(self.settings, "8"))  # another app's installation
        self.assertEqual(self.run_async(github_app.finish_installation(self.settings, "7")).installation_id, 7)


@unittest.skipUnless(shutil.which("openssl"), "openssl needed to sign the app JWT")
class JwtTests(unittest.TestCase):
    def test_rs256_signature_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = replace(get_settings(), home=Path(tmp))
            key = settings.data_dir / "github" / "app-private-key.pem"
            key.parent.mkdir(parents=True)
            subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True)
            jwt = github_app._app_jwt(settings, Connection(app_id=42, slug="s", owner="o", html_url=""))
            header, payload, signature = jwt.split(".")
            claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
            self.assertEqual(claims["iss"], "42")
            self.assertLessEqual(claims["exp"] - claims["iat"], 600)  # GitHub refuses more than 10 minutes
            public = Path(tmp, "public.pem")
            subprocess.run(["openssl", "rsa", "-in", str(key), "-pubout", "-out", str(public)], check=True, capture_output=True)
            Path(tmp, "sig").write_bytes(base64.urlsafe_b64decode(signature + "=="))
            Path(tmp, "signed-input").write_bytes(f"{header}.{payload}".encode())
            check = subprocess.run(
                ["openssl", "dgst", "-sha256", "-verify", str(public), "-signature", str(Path(tmp, "sig")),
                 str(Path(tmp, "signed-input"))],
                capture_output=True, text=True,
            )
            self.assertIn("Verified OK", check.stdout)


class GitHubWebTests(GitHubTestCase):
    def setUp(self):
        super().setUp()
        from nodock.web.application import create_app

        self.app = create_app(self.settings)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.client.post("/login", data={"username": "admin", "password": "admin"})
        self.csrf = re.search(r'name="csrf_token" value="([^"]+)"', self.client.get("/settings").text).group(1)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        super().tearDown()

    def test_full_connection_flow(self):
        page = self.client.get("/settings")
        self.assertIn('action="/settings/github/start"', page.text)
        self.assertIn("https://github.com", page.headers["content-security-policy"])

        start = self.client.post("/settings/github/start", data={"csrf_token": self.csrf, "owner": ""})
        action = re.search(r'action="([^"]+)" id="github-manifest-form"', start.text).group(1).replace("&amp;", "&")
        self.assertTrue(action.startswith("https://github.com/settings/apps/new?state="))
        state = parse_qs(urlparse(action).query)["state"][0]
        manifest = json.loads(re.search(r'name="manifest" value="([^"]+)"', start.text).group(1).replace("&#34;", '"'))
        self.assertEqual(manifest["redirect_url"], "http://testserver/settings/github/created")
        self.assertEqual(manifest["default_permissions"], {"contents": "read", "metadata": "read"})
        self.assertFalse(manifest["public"])
        self.assertIn("/static/js/github-connect.js", start.text)

        bad = self.client.get("/settings/github/created?code=abc&state=wrong", follow_redirects=False)
        self.assertIn("github_error=", bad.headers["location"])
        created = self.client.get(f"/settings/github/created?code=abc&state={state}", follow_redirects=False)
        self.assertTrue(created.headers["location"].startswith("https://github.com/apps/nodock-abc123/installations/new?state="))
        key = self.settings.data_dir / "github" / "app-private-key.pem"
        self.assertEqual(key.read_text(), "PEM")

        installed = self.client.get(
            f"/settings/github/installed?installation_id=7&setup_action=install&state={state}", follow_redirects=False
        )
        self.assertIn("github_status=connected", installed.headers["location"])
        self.assertEqual(github_app.load_connection(self.settings).installation_id, 7)
        # The state works once.
        again = self.client.get(f"/settings/github/installed?installation_id=9&state={state}", follow_redirects=False)
        self.assertIn("github_error=", again.headers["location"])
        # Back from "Choisir les depots" on GitHub: same installation, no state needed.
        update = self.client.get("/settings/github/installed?installation_id=7&setup_action=update", follow_redirects=False)
        self.assertIn("github_status=updated", update.headers["location"])

        repos = self.client.get("/api/v1/github/repositories").json()
        self.assertEqual([item["full_name"] for item in repos["repositories"]], ["acme/private-api"])
        self.assertIn('data-github-repos="/api/v1/github/repositories"', self.client.get("/settings").text)
        self.assertIn('id="github-repos"', self.client.get("/apps/new").text)

        out = self.client.post("/settings/github/disconnect", data={"csrf_token": self.csrf}, follow_redirects=False)
        self.assertIn("github_status=disconnected", out.headers["location"])
        self.assertFalse(key.exists())
        self.assertEqual(self.client.get("/api/v1/github/repositories").json(), {"connected": False, "repositories": []})

    def test_organisation_name_is_checked(self):
        response = self.client.post(
            "/settings/github/start", data={"csrf_token": self.csrf, "owner": "bad/name"}, follow_redirects=False
        )
        self.assertIn("github_error=", response.headers["location"])
        ok = self.client.post("/settings/github/start", data={"csrf_token": self.csrf, "owner": "acme-org"})
        self.assertIn("https://github.com/organizations/acme-org/settings/apps/new?state=", ok.text)

    def test_routes_need_a_session(self):
        self.client.cookies.clear()
        for path in ("/settings/github/created?code=a&state=b", "/settings/github/installed?installation_id=7",
                     "/api/v1/github/repositories"):
            with self.subTest(path=path):
                response = self.client.get(path, follow_redirects=False)
                self.assertIn(response.status_code, (303, 401))


if __name__ == "__main__":
    unittest.main()
