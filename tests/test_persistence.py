from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nodock.services.persistence import (
    activate_persistent_path,
    clear_app_data_dir,
    merge_persistent_paths,
    prepare_persistent_paths,
    restore_persistent_path_to_current,
)


class PersistenceTests(unittest.TestCase):
    def test_missing_directory_like_path_initializes_data_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            self._require_symlink_support(root)

            activate_persistent_path(root, current, "uploads")

            self.assertTrue((root / "data" / "uploads").is_dir())
            self.assertTrue((current / "uploads").is_symlink())
            self.assertTrue((current / "uploads").is_dir())
            (current / "uploads").mkdir(parents=True, exist_ok=True)

    def test_missing_file_like_path_keeps_lazy_file_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            self._require_symlink_support(root)

            activate_persistent_path(root, current, "history.json")

            self.assertFalse((root / "data" / "history.json").exists())
            self.assertTrue((current / "history.json").is_symlink())
            (current / "history.json").write_text("{}", encoding="utf-8")
            self.assertEqual((root / "data" / "history.json").read_text(encoding="utf-8"), "{}")

    def test_merge_persistent_paths_removes_nested_duplicates(self) -> None:
        self.assertEqual(merge_persistent_paths(("uploads",), ("uploads/thumbs",)), ("uploads",))
        self.assertEqual(merge_persistent_paths(("uploads/thumbs",), ("uploads",)), ("uploads",))
        self.assertEqual(merge_persistent_paths(("config.json",), ("uploads",)), ("config.json", "uploads"))

    def test_reset_data_overwrites_existing_empty_directory_from_current(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            self._require_symlink_support(root)
            (current / "uploads").mkdir()
            (current / "uploads" / "saved.txt").write_text("repo-v2", encoding="utf-8")
            (root / "data" / "uploads").mkdir(parents=True)

            prepare_persistent_paths(
                root,
                current,
                ("uploads",),
                root / "deploy.log",
                overwrite_data_from_current=True,
            )

            self.assertEqual((root / "data" / "uploads" / "saved.txt").read_text(encoding="utf-8"), "repo-v2")
            self.assertTrue((current / "uploads").is_symlink())

    def test_sync_unlinked_current_file_back_to_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            self._require_symlink_support(root)
            (root / "data").mkdir()
            (root / "data" / "config.json").write_text("old", encoding="utf-8")
            (current / "config.json").write_text("new", encoding="utf-8")

            prepare_persistent_paths(
                root,
                current,
                ("config.json",),
                root / "deploy.log",
                sync_unlinked_current=True,
            )

            self.assertEqual((root / "data" / "config.json").read_text(encoding="utf-8"), "new")
            self.assertTrue((current / "config.json").is_symlink())
            self.assertEqual((current / "config.json").read_text(encoding="utf-8"), "new")

    def test_normal_relink_keeps_data_over_repo_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            self._require_symlink_support(root)
            (root / "data").mkdir()
            (root / "data" / "config.json").write_text("data", encoding="utf-8")
            (current / "config.json").write_text("repo", encoding="utf-8")

            prepare_persistent_paths(root, current, ("config.json",), root / "deploy.log")

            self.assertEqual((root / "data" / "config.json").read_text(encoding="utf-8"), "data")
            self.assertTrue((current / "config.json").is_symlink())
            self.assertEqual((current / "config.json").read_text(encoding="utf-8"), "data")

    def test_keeping_a_parent_of_a_kept_file_preserves_its_data(self) -> None:
        for flags in ({"overwrite_data_from_current": True}, {"sync_unlinked_current": True}):
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as tmp:
                root, current = self._root_and_current(Path(tmp))
                self._require_symlink_support(root)
                (current / "app").mkdir()
                (current / "app" / "code.txt").write_text("repo", encoding="utf-8")
                (current / "app" / "config.json").write_text("repo-config", encoding="utf-8")
                activate_persistent_path(root, current, "app/config.json", overwrite_data_from_current=True)
                (current / "app" / "config.json").write_text("user-config", encoding="utf-8")
                (root / "data" / "app" / "written-by-app.db").write_text("db", encoding="utf-8")

                activate_persistent_path(root, current, "app", **flags)

                data = root / "data" / "app"
                self.assertTrue((current / "app").is_symlink())
                self.assertEqual((data / "config.json").read_text(encoding="utf-8"), "user-config")
                self.assertFalse((data / "config.json").is_symlink())
                self.assertEqual((data / "code.txt").read_text(encoding="utf-8"), "repo")
                self.assertEqual((data / "written-by-app.db").read_text(encoding="utf-8"), "db")
                self.assertEqual(sorted(path.name for path in (root / "data").iterdir()), ["app"])

    def test_failed_copy_keeps_the_previous_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            self._require_symlink_support(root)
            (root / "data" / "uploads").mkdir(parents=True)
            (root / "data" / "uploads" / "saved.txt").write_text("kept", encoding="utf-8")
            (current / "uploads").mkdir()
            (current / "uploads" / "new.txt").write_text("new", encoding="utf-8")

            with patch("nodock.services.persistence.shutil.copy2", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    activate_persistent_path(root, current, "uploads", overwrite_data_from_current=True)

            self.assertEqual((root / "data" / "uploads" / "saved.txt").read_text(encoding="utf-8"), "kept")
            self.assertEqual(sorted(path.name for path in (root / "data").iterdir()), ["uploads"])
            self.assertTrue((current / "uploads" / "new.txt").exists())

    def test_clear_data_unlinks_links_to_outside_without_following_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = self._root_and_current(Path(tmp))
            self._require_symlink_support(root)
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (outside / "keep.txt").write_text("outside", encoding="utf-8")
            data = root / "data"
            (data / "a-dir" / "nested").mkdir(parents=True)
            (data / "a-dir" / "nested" / "file.txt").write_text("x", encoding="utf-8")
            (data / "cache").symlink_to(outside, target_is_directory=True)
            (data / "z.txt").write_text("z", encoding="utf-8")

            clear_app_data_dir(root, root / "deploy.log")

            self.assertEqual(list(data.iterdir()), [])
            self.assertEqual((outside / "keep.txt").read_text(encoding="utf-8"), "outside")

    def test_release_copies_data_back_and_keeps_the_data_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, current = self._root_and_current(Path(tmp))
            self._require_symlink_support(root)
            (current / "uploads").mkdir()
            (current / "uploads" / "photo.txt").write_text("photo", encoding="utf-8")
            activate_persistent_path(root, current, "uploads", overwrite_data_from_current=True)

            restore_persistent_path_to_current(root, current, "uploads")

            self.assertFalse((current / "uploads").is_symlink())
            self.assertEqual((current / "uploads" / "photo.txt").read_text(encoding="utf-8"), "photo")
            self.assertEqual((root / "data" / "uploads" / "photo.txt").read_text(encoding="utf-8"), "photo")

    def _root_and_current(self, tmp: Path) -> tuple[Path, Path]:
        root = tmp / "app"
        current = root / "current"
        current.mkdir(parents=True)
        return root, current

    def _require_symlink_support(self, root: Path) -> None:
        target = root / "target"
        link = root / "link"
        target.mkdir(parents=True, exist_ok=True)
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Symlinks unavailable: {exc}")
        finally:
            if link.is_symlink():
                link.unlink()


if __name__ == "__main__":
    unittest.main()
