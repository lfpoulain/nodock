from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nodock.services.file_browser import data_usage, read_text_preview, safe_data_target, safe_file_target
from nodock.web.file_views import _file_browser_context, _file_viewer_context


class FileBrowserTests(unittest.TestCase):
    def test_settings_file_symlink_can_resolve_to_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            current = root / "current"
            data = root / "data"
            current.mkdir(parents=True)
            data.mkdir()
            (data / "config.json").write_text("{}", encoding="utf-8")

            try:
                (current / "config.json").symlink_to(data / "config.json")
            except OSError as exc:
                self.skipTest(f"Symlinks unavailable: {exc}")

            target = safe_file_target(current, "config.json", ("config.json",))

            self.assertEqual(target, (data / "config.json").resolve())

    def test_unregistered_symlink_to_data_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            current = root / "current"
            data = root / "data"
            current.mkdir(parents=True)
            data.mkdir()
            (data / "config.json").write_text("{}", encoding="utf-8")

            try:
                (current / "config.json").symlink_to(data / "config.json")
            except OSError as exc:
                self.skipTest(f"Symlinks unavailable: {exc}")

            with self.assertRaisesRegex(ValueError, "Chemin hors du dossier autorise"):
                safe_file_target(current, "config.json", ())


    def test_data_root_browses_and_views_kept_data_with_containment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            current = root / "current"
            data = root / "data"
            (data / "uploads").mkdir(parents=True)
            current.mkdir()
            (data / "uploads" / "note.txt").write_text("hello", encoding="utf-8")
            outside = Path(tmp) / "outside"
            outside.mkdir()
            try:
                (data / "escape").symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"Symlinks unavailable: {exc}")

            context, error = _file_browser_context("sample", current, "uploads", "", ("uploads",), file_root="data")
            self.assertIsNone(error)
            self.assertEqual(context["current_label"], "data/uploads")
            self.assertEqual([entry["name"] for entry in context["entries"]], ["note.txt"])
            self.assertIn("root=data", context["entries"][0]["view_href"])
            self.assertEqual(context["usage"], {"bytes": 5, "files": 1, "truncated": False})
            root_context, _ = _file_browser_context("sample", current, "", "", ("uploads",), file_root="data")
            self.assertEqual([entry["name"] for entry in root_context["entries"]], ["uploads"])
            self.assertTrue(root_context["entries"][0]["storage"])

            viewer, error = _file_viewer_context(current, "uploads/note.txt", (), file_root="data")
            self.assertIsNone(error)
            self.assertEqual((viewer["content"], viewer["root"], viewer["editable"]), ("hello", "data", True))
            for path in ("escape", "../current", "/etc/passwd", "uploads/../../x"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    safe_data_target(data, path)

    def test_unreadable_directory_shows_an_error_instead_of_failing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            current = Path(tmp) / "app" / "current"
            current.mkdir(parents=True)
            with patch.object(Path, "iterdir", side_effect=PermissionError(13, "Permission denied")):
                context, error = _file_browser_context("sample", current, "", "", ())
            self.assertTrue(context["ready"])
            self.assertEqual(context["entries"], [])
            self.assertIn("Dossier illisible", error)

    def test_text_preview_and_bounded_data_usage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "text.txt").write_text("abc", encoding="utf-8")
            (base / "binary.bin").write_bytes(b"a\x00b")
            (base / "sub").mkdir()
            (base / "sub" / "more.txt").write_text("12345", encoding="utf-8")
            self.assertEqual(read_text_preview(base / "text.txt", max_bytes=2), ("ab", True))
            self.assertEqual(read_text_preview(base / "binary.bin"), (None, False))
            self.assertEqual(data_usage(base), {"bytes": 3 + 3 + 5, "files": 3, "truncated": False})
            self.assertTrue(data_usage(base, max_entries=1)["truncated"])


if __name__ == "__main__":
    unittest.main()
