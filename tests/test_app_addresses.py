from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from nodock.config import get_settings
from nodock.services.app_config import AppConfig, app_config_to_yaml, parse_app_config_text
from nodock.services.instance_config import (
    InstanceConfig, app_direct_url, app_open_url, app_subdomain, normalize_subdomain,
    read_instance_config, validate_app_host, validate_app_url_template, write_instance_config,
)


class AppAddressTests(unittest.TestCase):
    def test_long_app_names_receive_valid_stable_and_distinct_dns_labels(self):
        name = "long-app-" * 8 + "one"
        label = app_subdomain(name)
        self.assertLessEqual(len(label), 63)
        self.assertEqual(label, normalize_subdomain(label))
        self.assertEqual(label, app_subdomain(name))
        self.assertNotEqual(label, app_subdomain(name[:-3] + "two"))
        self.assertEqual(app_subdomain(name, "custom"), "custom")

    def test_custom_subdomain_and_direct_ip_remain_independent(self):
        config = InstanceConfig(Path("instance.yml"), "https://{subdomain}.example.com", "192.168.1.10")
        self.assertEqual(app_open_url(config, request_host="nodock.example.com", app_name="technical-name", subdomain="shop", port=18000), "https://shop.example.com")
        self.assertEqual(app_direct_url(config, request_host="nodock.example.com", port=18000), "http://192.168.1.10:18000")

    def test_legacy_name_placeholder_uses_alias_and_app_name_stays_technical(self):
        config = InstanceConfig(Path("instance.yml"), "https://{name}.example.com/{app_name}")
        self.assertEqual(app_open_url(config, request_host="localhost", app_name="technical", subdomain="shop", port=18000), "https://shop.example.com/technical")
        self.assertEqual(app_open_url(config, request_host="localhost", app_name="technical", port=18000), "https://technical.example.com/technical")

    def test_ipv6_direct_urls_are_bracketed(self):
        for host in ("::1", "[::1]"):
            config = InstanceConfig(Path("instance.yml"), app_host=host)
            self.assertEqual(app_direct_url(config, request_host="localhost", port=18000), "http://[::1]:18000")

    def test_empty_template_uses_direct_address_and_no_port_has_no_url(self):
        config = InstanceConfig(Path("instance.yml"))
        self.assertEqual(app_open_url(config, request_host="192.168.1.10", app_name="app", port=18000), "http://192.168.1.10:18000")
        self.assertIsNone(app_direct_url(config, request_host="localhost", port=None))
        self.assertIsNone(app_open_url(config, request_host="localhost", app_name="app", port=None))

    def test_subdomain_normalization_and_invalid_dns_labels(self):
        self.assertEqual(normalize_subdomain(" Shop-2 "), "shop-2")
        self.assertIsNone(normalize_subdomain(""))
        for value in ("two.labels", "-shop", "shop-", "hello_world", "x" * 64, "bonjour/../admin", "shop\nother", "équipe"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_subdomain(value)

    def test_hosts_and_templates_reject_ports_paths_and_formatter_expressions(self):
        for value in ("http://localhost", "localhost:18000", "localhost/path", "two words", "local..host"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_app_host(value)
        for value in ("https://{}.example.com", "https://{name!r}.example.com", "https://{name:>20}.example.com", "https://{name.__class__}.example.com", "ftp://{subdomain}.example.com"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_app_url_template(value)

    def test_subdomain_yaml_roundtrip_preserves_port_and_node_version(self):
        config = AppConfig(Path("nodock.yml"), "technical", runtime_type="node", runtime_version="24", port=18000, subdomain="shop")
        parsed = parse_app_config_text(config.path, app_config_to_yaml(config))
        self.assertEqual((parsed.subdomain, parsed.port, parsed.runtime_version), ("shop", 18000, "24"))

    def test_instance_file_and_environment_override_support_direct_host(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict("os.environ", {}, clear=True):
            settings = replace(get_settings(), home=Path(temp))
            config = InstanceConfig(settings.config_dir / "instance.yml", "https://{subdomain}.example.com", "192.168.1.10")
            write_instance_config(settings, config)
            self.assertEqual(read_instance_config(settings), config)
            with patch.dict("os.environ", {"NODOCK_APP_HOST": "2001:db8::1"}):
                self.assertEqual(read_instance_config(settings).app_host, "[2001:db8::1]")
