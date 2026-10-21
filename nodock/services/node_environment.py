"""App-local Node launchers, npm cache and global packages."""

from __future__ import annotations

import os
from pathlib import Path

from nodock.services.paths import ensure_inside


def ensure_node_environment(root: Path, node_binary: str) -> Path:
    environment = root / "node"
    ensure_inside(environment, root)
    if environment.is_symlink():
        raise ValueError("Le dossier Node de l'app ne doit pas etre un lien symbolique.")
    for relative in ("bin", "cache", "global/bin"):
        path = environment / relative
        ensure_inside(path, environment)
        path.mkdir(parents=True, exist_ok=True)
    runtime_bin = Path(node_binary).parent
    for name in ("node", "npm", "npx", "corepack"):
        target = runtime_bin / name
        link = environment / "bin" / name
        if not target.is_file():
            link.unlink(missing_ok=True)
            continue
        temporary = link.with_name(f".{name}-{os.getpid()}")
        temporary.unlink(missing_ok=True)
        try:
            temporary.symlink_to(target)
            temporary.replace(link)
        finally:
            temporary.unlink(missing_ok=True)
    return environment


def node_environment_env(root: Path, env: dict[str, str]) -> dict[str, str]:
    environment = root / "node"
    if not (environment / "bin" / "node").is_file():
        raise RuntimeError("Environnement Node absent. Redeploie l'app avec une version installee dans la page Python et Node.")
    return {
        **env,
        "PATH": f"{environment / 'bin'}:{environment / 'global' / 'bin'}:{env.get('PATH', '')}",
        "NPM_CONFIG_CACHE": str(environment / "cache"),
        "NPM_CONFIG_PREFIX": str(environment / "global"),
        "npm_config_cache": str(environment / "cache"),
        "npm_config_prefix": str(environment / "global"),
        "NODE_PATH": str(environment / "global" / "lib" / "node_modules"),
    }
