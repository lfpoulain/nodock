from __future__ import annotations

import unittest

from nodock.services.config_edit import unified_config_diff


class ConfigEditTests(unittest.TestCase):
    def test_unified_config_diff_is_empty_for_same_content(self) -> None:
        self.assertEqual(unified_config_diff("name: demo\n", "name: demo"), "")

    def test_unified_config_diff_shows_changed_yaml(self) -> None:
        diff = unified_config_diff("name: demo\nnetwork:\n  port: 18000\n", "name: demo\nnetwork:\n  port: 18001\n")

        self.assertIn("--- nodock.yml actuel", diff)
        self.assertIn("+++ edition", diff)
        self.assertIn("-  port: 18000", diff)
        self.assertIn("+  port: 18001", diff)


if __name__ == "__main__":
    unittest.main()
