from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from nodock import proxy_apply
from nodock.config import get_settings
from nodock.proxy_apply import SpecError, render_caddyfile, validate_spec
from nodock.services import publishing
from nodock.services.publishing import (
    Publication,
    build_spec,
    proxy_status,
    read_access_log,
    read_publication,
    spec_path,
    sync_proxy_spec,
    write_publication,
)
from tests.runtime_fixtures import seed_node_runtime

HASH = "$2a$14$" + "a" * 53


def site(app="demo", hosts=("demo.example.com",), port=18001, **extra):
    return {"app": app, "hosts": list(hosts), "port": port, **extra}


class SpecValidationTests(unittest.TestCase):
    def test_valid_spec_is_normalised(self):
        sites = validate_spec(
            {"version": 1, "sites": [site(hosts=["Demo.Example.com."], allow=["10.0.0.7/8", "2001:db8::1"],
                                          auth={"user": "bob", "hash": HASH})]}
        )
        self.assertEqual(sites[0]["hosts"], ["demo.example.com"])
        self.assertEqual(sites[0]["allow"], ["10.0.0.0/8", "2001:db8::1/128"])
        self.assertEqual(sites[0]["auth"], {"user": "bob", "hash": HASH})

    def test_hostile_or_wrong_values_are_refused(self):
        cases = {
            "injection": site(hosts=["a.example.com {\n\tfile_server"]),
            "wildcard": site(hosts=["*.example.com"]),
            "bare name": site(hosts=["localhost"]),
            "ip": site(hosts=["10.0.0.1"]),
            "caddy admin": site(port=2019),
            "nodock port": site(port=8080),
            "low port": site(port=80),
            "bool port": site(port=True),
            "bad hash": site(auth={"user": "bob", "hash": "plain"}),
            "bad user": site(auth={"user": "bob smith", "hash": HASH}),
            "bad allow": site(allow=["not-an-ip"]),
            "bad app": site(app="../etc"),
            "reserved host": site(hosts=["nodock.example.com"]),
        }
        for label, entry in cases.items():
            with self.subTest(label):
                with self.assertRaises(SpecError):
                    validate_spec(
                        {"version": 1, "sites": [entry]},
                        reserved_hosts=frozenset({"nodock.example.com"}),
                        reserved_ports=frozenset({8080}),
                    )

    def test_a_domain_belongs_to_one_app(self):
        with self.assertRaisesRegex(SpecError, "deja publie par one"):
            validate_spec({"version": 1, "sites": [site("one"), site("two", port=18002)]})

    def test_error_messages_never_quote_rejected_input(self):
        with self.assertRaises(SpecError) as caught:
            validate_spec({"version": 1, "sites": [site(hosts=["secret-value {"])]})
        self.assertNotIn("secret-value", str(caught.exception))

    def test_rendered_configuration(self):
        text = render_caddyfile(
            validate_spec(
                {"version": 1, "sites": [site(allow=["203.0.113.4"], auth={"user": "bob", "hash": HASH})]}
            ),
            "/var/log/caddy/nodock",
        )
        self.assertIn("demo.example.com {", text)
        self.assertIn("reverse_proxy 127.0.0.1:18001", text)
        self.assertIn("@nodock_outside not remote_ip 203.0.113.4/32", text)
        self.assertIn(f"bob {HASH}", text)
        self.assertIn("output file /var/log/caddy/nodock/demo.log", text)
        self.assertIn("handle_errors 502 503 504", text)
        self.assertEqual(text.count("{"), text.count("}"))

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_root_reader_does_not_follow_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            target, link = Path(tmp, "secret"), Path(tmp, "sites.json")
            target.write_text("root only", encoding="utf-8")
            link.symlink_to(target)
            with self.assertRaises(OSError):
                proxy_apply._read_spec(str(link))


class PublishingServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = replace(
            get_settings(), home=home, proxy_enabled=True, public_domain="nodock.example.com",
            proxy_status_path=home / "status.json", proxy_log_dir=home / "caddy-logs",
        )
        for name in ("alpha", "beta", "gamma"):
            (self.settings.apps_dir / name).mkdir(parents=True)
        self.ports = {"alpha": 18001, "beta": 18002}
        patcher = patch.object(publishing, "deployed_port", side_effect=lambda _s, name: self.ports.get(name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_spec_holds_enabled_deployed_publications_only(self):
        write_publication(self.settings, "alpha", Publication(hosts=("alpha.example.com",), auth_user="u", auth_hash=HASH))
        write_publication(self.settings, "beta", Publication(hosts=("beta.example.com",), enabled=False))
        write_publication(self.settings, "gamma", Publication(hosts=("gamma.example.com",)))  # never deployed
        spec = build_spec(self.settings)
        self.assertEqual([item["app"] for item in spec["sites"]], ["alpha"])
        self.assertEqual(spec["sites"][0]["auth"], {"user": "u", "hash": HASH})
        validate_spec(spec)

    def test_sync_writes_only_changes_and_follows_ports(self):
        write_publication(self.settings, "alpha", Publication(hosts=("alpha.example.com",)))
        self.assertTrue(sync_proxy_spec(self.settings))
        self.assertFalse(sync_proxy_spec(self.settings))
        self.ports["alpha"] = 18010  # a deploy moved the app
        self.assertTrue(sync_proxy_spec(self.settings))
        self.assertEqual(json.loads(spec_path(self.settings).read_text())["sites"][0]["port"], 18010)
        self.assertFalse(sync_proxy_spec(replace(self.settings, proxy_enabled=False)))

    def test_deleted_app_disappears(self):
        write_publication(self.settings, "alpha", Publication(hosts=("alpha.example.com",)))
        sync_proxy_spec(self.settings)
        import shutil

        shutil.rmtree(self.settings.apps_dir / "alpha")
        self.assertTrue(sync_proxy_spec(self.settings))
        self.assertEqual(json.loads(spec_path(self.settings).read_text())["sites"], [])

    def test_status_states(self):
        self.assertEqual(proxy_status(replace(self.settings, proxy_enabled=False))["state"], "disabled")
        write_publication(self.settings, "alpha", Publication(hosts=("alpha.example.com",)))
        sync_proxy_spec(self.settings)
        self.assertEqual(proxy_status(self.settings)["state"], "waiting")
        digest = hashlib.sha256(spec_path(self.settings).read_bytes()).hexdigest()
        status = self.settings.proxy_status_path
        status.write_text(json.dumps({"ok": True, "spec_sha256": digest, "applied_at": "2026-12-03T10:00:00+00:00"}))
        self.assertEqual(proxy_status(self.settings)["state"], "ok")
        status.write_text(json.dumps({"ok": False, "spec_sha256": digest, "error": "boom"}))
        self.assertEqual(proxy_status(self.settings), {"applied_at": None, "sites": None, "state": "error", "message": "boom"})
        status.write_text(json.dumps({"ok": True, "spec_sha256": "old"}))
        self.assertEqual(proxy_status(self.settings)["state"], "pending")

    def test_access_log(self):
        self.assertIsNone(read_access_log(self.settings, "alpha"))
        self.settings.proxy_log_dir.mkdir()
        lines = [
            {"ts": 1796286000.5, "status": 200, "duration": 0.0123, "size": 10,
             "request": {"client_ip": "203.0.113.9", "method": "GET", "host": "alpha.example.com", "uri": "/"}},
            "not json",
            {"ts": 1796286001, "status": 404, "duration": 0.001,
             "request": {"remote_ip": "198.51.100.1", "method": "POST", "uri": "/api"}},
        ]
        (self.settings.proxy_log_dir / "alpha.log").write_text(
            "\n".join(item if isinstance(item, str) else json.dumps(item) for item in lines) + "\n"
        )
        entries = read_access_log(self.settings, "alpha")
        self.assertEqual([entry["status"] for entry in entries], [404, 200])  # newest first
        self.assertEqual(entries[1]["ip"], "203.0.113.9")
        self.assertEqual(entries[1]["duration_ms"], 12)


class PublishWebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = replace(
            get_settings(), home=home, admin_password="admin", pm2_binary="/absent-test-pm2",
            proxy_enabled=True, public_domain="nodock.example.com",
            proxy_status_path=home / "status.json", proxy_log_dir=home / "caddy-logs",
        )
        from nodock.web.application import create_app

        self.web = importlib.import_module("nodock.web.routes.app_create")
        self.routes = importlib.import_module("nodock.web.routes.publish")
        self.app = create_app(self.settings)
        seed_node_runtime(self.settings)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.client.post("/login", data={"username": "admin", "password": "admin"})
        self.csrf = re.search(r'name="csrf_token" value="([^"]+)"', self.client.get("/apps/new").text).group(1)
        for name in ("alpha", "beta"):
            self.create(name)
        self.dns = {"state": "ok", "message": "ok"}
        for target, value in (
            ("dns_check", self._dns),
            ("hash_password", self._hash),
        ):
            patcher = patch.object(self.routes, target, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _dns(self, *_):
        return self.dns

    async def _hash(self, *_):
        return HASH

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def create(self, name):
        async def preload(config, *args):
            return config, "Modele importe"

        data = {"csrf_token": self.csrf, "name": name, "source_url": "/fixture.git", "source_branch": "main",
                "runtime_type": "node", "start_command": "node server.js", "port": "auto"}
        with patch.object(self.web, "_preload_remote_config_for_new_app", side_effect=preload):
            self.assertEqual(self.client.post("/apps", data=data, follow_redirects=False).status_code, 303)

    def publish(self, name="alpha", **data):
        return self.client.post(
            f"/apps/{name}/publish", data={"csrf_token": self.csrf, **data}, follow_redirects=False
        )

    def test_tab_explains_how_to_install_when_disabled(self):
        self.app.state.settings = replace(self.settings, proxy_enabled=False)
        page = self.client.get("/apps/alpha?tab=publish")
        self.assertEqual(page.status_code, 200)
        self.assertIn("NODOCK_PROXY=1", page.text)
        self.assertNotIn('action="/apps/alpha/publish"', page.text)

    def test_publish_protect_and_retire(self):
        page = self.client.get("/apps/alpha?tab=publish")
        self.assertIn('action="/apps/alpha/publish"', page.text)
        self.assertIn("/static/js/publish.js", page.text)

        response = self.publish(hosts="https://Alpha.Example.com/ www.alpha.example.com", allow="203.0.113.4",
                                auth_mode="set", auth_user="team", auth_password="long-enough")
        self.assertIn("publish_status=saved", response.headers["location"], response.headers["location"])
        publication = read_publication(self.settings, "alpha")
        self.assertEqual(publication.hosts, ("alpha.example.com", "www.alpha.example.com"))
        self.assertEqual(publication.allow, ("203.0.113.4/32",))
        self.assertEqual((publication.auth_user, publication.auth_hash), ("team", HASH))
        self.assertTrue(spec_path(self.settings).exists())  # sites.json written (port comes with the deploy)

        # Keeping the password while changing the allowlist.
        self.publish(hosts="alpha.example.com", allow="", auth_mode="keep")
        self.assertEqual(read_publication(self.settings, "alpha").auth_hash, HASH)
        self.publish(hosts="alpha.example.com", auth_mode="none")
        self.assertIsNone(read_publication(self.settings, "alpha").auth_user)

        retired = self.client.post("/apps/alpha/publish/disable", data={"csrf_token": self.csrf}, follow_redirects=False)
        self.assertIn("publish_status=disabled", retired.headers["location"])
        self.assertFalse(read_publication(self.settings, "alpha").enabled)
        settings_page = self.client.get("/settings").text
        self.assertIn('href="/apps/alpha?tab=publish"', settings_page)
        self.assertIn("retiree", settings_page)

    def test_conflicts_and_reserved_names(self):
        self.publish(hosts="alpha.example.com")
        for hosts, expected in (
            ("alpha.example.com", "deja publie par alpha"),
            ("nodock.example.com", "NoDock lui-meme"),
            ("pas un domaine", "nom de domaine invalide"),
        ):
            with self.subTest(hosts=hosts):
                location = self.publish("beta", hosts=hosts).headers["location"]
                self.assertIn("publish_error=", location)
                self.assertIn(expected.replace(" ", "+"), location)
        self.assertIsNone(read_publication(self.settings, "beta"))

    def test_wrong_dns_needs_confirmation(self):
        self.dns = {"state": "mismatch", "message": "beta.example.com pointe ailleurs"}
        location = self.publish("beta", hosts="beta.example.com").headers["location"]
        self.assertIn("dns_warning=1", location)
        self.assertIsNone(read_publication(self.settings, "beta"))
        page = self.client.get(location)
        self.assertIn('name="confirm_dns"', page.text)
        self.assertIn('value="beta.example.com"', page.text)
        self.assertIn("publish_status=saved", self.publish("beta", hosts="beta.example.com", confirm_dns="1").headers["location"])

    def test_check_api(self):
        self.publish(hosts="alpha.example.com")
        with patch.object(self.routes, "certificate_status", side_effect=self._cert):
            data = self.client.get("/api/v1/apps/alpha/publish/check").json()
        self.assertEqual(data["hosts"][0]["host"], "alpha.example.com")
        self.assertEqual(data["hosts"][0]["certificate"]["state"], "valid")
        self.assertIn(data["proxy"]["state"], {"waiting", "pending", "ok"})

    async def _cert(self, *_):
        return {"state": "valid", "days_left": 89}


if __name__ == "__main__":
    unittest.main()
