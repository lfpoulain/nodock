from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from nodock.services.python_venv import ensure_python_venv, python_venv_rebuild_reason, venv_python_path


class PythonVenvTests(unittest.TestCase):
    def test_reuses_matching_venv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            runtime_python = root / "runtime" / "bin" / "python"
            venv_python = root / "venv" / "bin" / "python"
            venv_python.parent.mkdir(parents=True)
            runtime_python.parent.mkdir(parents=True)
            venv_python.write_text("", encoding="utf-8")
            runtime_python.write_text("", encoding="utf-8")
            calls: list[list[str]] = []

            result = asyncio.run(
                ensure_python_venv(
                    root=root,
                    python_binary=str(runtime_python),
                    log_path=root / "deploy.log",
                    version_reader=_version_reader({runtime_python: "3.14.3", venv_python: "3.14.3"}),
                    command_runner=_command_recorder(calls, root),
                )
            )

            self.assertEqual(result, root / "venv")
            self.assertEqual(calls, [])
            self.assertTrue(venv_python.exists())

    def test_rebuilds_when_venv_python_version_differs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            runtime_python = root / "runtime" / "bin" / "python"
            venv_python = root / "venv" / "bin" / "python"
            stale_marker = root / "venv" / "stale.txt"
            venv_python.parent.mkdir(parents=True)
            runtime_python.parent.mkdir(parents=True)
            venv_python.write_text("", encoding="utf-8")
            runtime_python.write_text("", encoding="utf-8")
            stale_marker.write_text("old", encoding="utf-8")
            calls: list[list[str]] = []

            result = asyncio.run(
                ensure_python_venv(
                    root=root,
                    python_binary=str(runtime_python),
                    log_path=root / "deploy.log",
                    version_reader=_version_reader({runtime_python: "3.14.3", venv_python: "3.13.7"}),
                    command_runner=_command_recorder(calls, root),
                )
            )

            self.assertEqual(result, root / "venv")
            self.assertEqual(calls, [[str(runtime_python), "-m", "venv", str(root / "venv")]])
            self.assertFalse(stale_marker.exists())
            self.assertTrue(venv_python_path(root / "venv").exists())
            self.assertIn(
                "version Python du venv differente (3.13.7 -> 3.14.3), reconstruction du venv",
                (root / "deploy.log").read_text(encoding="utf-8"),
            )

    def test_rebuild_reason_for_invalid_venv_without_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            venv_path = Path(tmp) / "app" / "venv"
            venv_path.mkdir(parents=True)

            reason = asyncio.run(
                python_venv_rebuild_reason(
                    venv_path=venv_path,
                    runtime_version="3.14.3",
                    version_reader=_version_reader({}),
                )
            )

            self.assertEqual(reason, "venv existant invalide: binaire Python introuvable")

    def test_creates_missing_venv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            runtime_python = root / "runtime" / "bin" / "python"
            runtime_python.parent.mkdir(parents=True)
            runtime_python.write_text("", encoding="utf-8")
            calls: list[list[str]] = []

            result = asyncio.run(
                ensure_python_venv(
                    root=root,
                    python_binary=str(runtime_python),
                    log_path=root / "deploy.log",
                    version_reader=_version_reader({runtime_python: "3.14.3"}),
                    command_runner=_command_recorder(calls, root),
                )
            )

            self.assertEqual(result, root / "venv")
            self.assertEqual(calls, [[str(runtime_python), "-m", "venv", str(root / "venv")]])
            self.assertTrue(venv_python_path(root / "venv").exists())


def _version_reader(versions: dict[Path, str]):
    async def read(path: Path) -> str | None:
        return versions.get(path)

    return read


def _command_recorder(calls: list[list[str]], root: Path):
    async def run(*, args: list[str], **_: object) -> None:
        calls.append(args)
        if len(args) >= 4 and args[1:3] == ["-m", "venv"]:
            venv_path = Path(args[3])
            (venv_path / "bin").mkdir(parents=True, exist_ok=True)
            (venv_path / "bin" / "python").write_text("", encoding="utf-8")

    return run


if __name__ == "__main__":
    unittest.main()
