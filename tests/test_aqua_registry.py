from __future__ import annotations

import unittest

from nodock.services.aqua_registry import package_names_from_tree, package_suggestions


class AquaRegistryTests(unittest.TestCase):
    def test_package_names_from_pkgs_hierarchy(self) -> None:
        data = {
            "tree": [
                {"path": "pkgs/FiloSottile/age/pkg.yaml", "type": "blob"},
                {"path": "pkgs/NetApp/trident/tridentctl/pkg.yaml", "type": "blob"},
                {"path": "pkgs/mikefarah/yq/registry.yaml", "type": "blob"},
                {"path": "registry.yaml", "type": "blob"},
            ]
        }

        self.assertEqual(
            package_names_from_tree(data),
            ("FiloSottile/age", "mikefarah/yq", "NetApp/trident/tridentctl"),
        )

    def test_package_suggestions_after_three_chars(self) -> None:
        names = (
            "FiloSottile/age",
            "cli/cli",
            "mikefarah/yq",
            "sharkdp/fd",
            "BurntSushi/ripgrep",
        )

        self.assertEqual(package_suggestions(names, "ag"), [])
        self.assertEqual(package_suggestions(names, "age"), ["FiloSottile/age"])
        self.assertEqual(package_suggestions(names, "rip"), ["BurntSushi/ripgrep"])
        self.assertEqual(package_suggestions(names, "cli"), ["cli/cli"])


if __name__ == "__main__":
    unittest.main()
