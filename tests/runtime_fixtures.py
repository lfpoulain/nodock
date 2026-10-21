"""Synthetic interpreters for unit tests; real distributions are used by e2e."""

from pathlib import Path

from nodock.config import Settings


def seed_node_runtime(settings: Settings, version: str = "24.1.0") -> Path:
    binary = settings.runtimes_dir / "node" / version / "bin" / "node"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text(f"#!/bin/sh\nprintf '%s\\n' 'v{version}'\n")
    binary.chmod(0o755)
    for name in ("npm", "npx"):
        tool = binary.with_name(name)
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o755)
    return binary
