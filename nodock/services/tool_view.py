"""The "Outils" of an app as the UI shows them: prepared tools against deployed ones.

Pure functions over `ToolPackage` lists and the app folder; no network. The registry details
(description, commands) are passed in, so callers decide where they come from.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from nodock.services.aqua_catalog import PackageInfo, fallback_info
from nodock.services.aqua_tools import AQUA_REGISTRY_REF, app_aqua_root
from nodock.services.tool_config import SystemTool, ToolPackage
from nodock.services.tool_suggestions import KNOWN_BINARIES

STATE_INSTALLED = "installed"
STATE_NEXT = "next"
STATE_REMOVED = "removed"
STATE_MISSING = "missing"
NO_VERSION = "non figee"


@dataclass(frozen=True)
class ToolChanges:
    added: tuple[ToolPackage, ...] = ()
    removed: tuple[ToolPackage, ...] = ()
    changed: tuple[tuple[ToolPackage, ToolPackage], ...] = ()  # (deployed, prepared)

    def __bool__(self) -> bool:
        return bool(self.added or self.removed or self.changed)


def diff_tool_packages(prepared: Sequence[ToolPackage], deployed: Sequence[ToolPackage] | None) -> ToolChanges:
    """Packages added, removed or re-versioned by the next deploy. Before a first deploy everything is added."""
    before = {package.name: package for package in deployed or ()}
    after = {package.name: package for package in prepared}
    return ToolChanges(
        added=tuple(package for name, package in after.items() if name not in before),
        removed=tuple(package for name, package in before.items() if name not in after),
        changed=tuple((before[name], package) for name, package in after.items() if name in before and before[name].version != package.version),
    )


def tool_changes_view(prepared: Sequence[ToolPackage], deployed: Sequence[ToolPackage] | None) -> list[dict[str, str]]:
    """Rows of the deploy recap: one per added, removed or re-versioned package."""
    changes = diff_tool_packages(prepared, deployed)
    rows = [{"name": package.name, "state": "added", "before": "", "after": package.version or NO_VERSION} for package in changes.added]
    rows += [
        {"name": old.name, "state": "changed", "before": old.version or NO_VERSION, "after": new.version or NO_VERSION}
        for old, new in changes.changed
    ]
    rows += [{"name": package.name, "state": "removed", "before": package.version or NO_VERSION, "after": ""} for package in changes.removed]
    return rows


def installed_version(root: Path, package: ToolPackage) -> str | None:
    """The version of `package` present under the app's aqua dir (None when absent).

    aqua unpacks a GitHub package in `root/pkgs/<type>/github.com/<owner>/<repo>/<version>/`.
    """
    parts = package.name.split("/")
    pkgs = app_aqua_root(root) / "pkgs"
    try:
        if len(parts) < 2 or not pkgs.is_dir():
            return None
        for type_dir in sorted(pkgs.iterdir()):
            repo_dir = type_dir / "github.com" / parts[0] / parts[1]
            if package.version:
                if (repo_dir / package.version).is_dir():
                    return package.version
            elif repo_dir.is_dir():
                versions = sorted(child.name for child in repo_dir.iterdir() if child.is_dir())
                if versions:
                    return versions[-1]
    except OSError:
        return None
    return None


def tool_rows(
    root: Path,
    prepared: Sequence[ToolPackage],
    deployed: Sequence[ToolPackage] | None,
    infos: Mapping[str, PackageInfo] | None = None,
) -> list[dict[str, object]]:
    """One row per package of the prepared list, then the packages the next deploy removes."""
    infos = infos or {}
    deployed_by_name = {package.name: package for package in deployed or ()}
    prepared_names = {package.name for package in prepared}

    def row(package: ToolPackage, state: str, label: str, detail: str = "", present: str | None = None) -> dict[str, object]:
        info = infos.get(package.name)
        details = info or fallback_info(package.name)
        return {
            "name": package.name,
            "version": package.version or "",
            "pinned": bool(package.version),
            "description": details.description,
            "has_info": info is not None,
            "commands": list(details.commands),
            "repo": details.repo,
            "state": state,
            "label": label,
            "detail": detail,
            "installed_version": present or "",
            "can_test": state == STATE_INSTALLED,
        }

    rows: list[dict[str, object]] = []
    for package in prepared:
        before = deployed_by_name.get(package.name)
        if before is None:
            rows.append(row(package, STATE_NEXT, "au prochain deploy", "ajoute"))
        elif before.version != package.version:
            rows.append(
                row(package, STATE_NEXT, "au prochain deploy", f"{before.version or NO_VERSION} -> {package.version or NO_VERSION}")
            )
        else:
            present = installed_version(root, package)
            if present:
                rows.append(row(package, STATE_INSTALLED, f"installe {present}", present=present))
            else:
                rows.append(row(package, STATE_MISSING, "a reinstaller au prochain deploy", "absent du disque"))
    for package in deployed or ():
        if package.name not in prepared_names:
            rows.append(row(package, STATE_REMOVED, "sera retire"))
    return rows


def aqua_candidates(command: str, registry_names: Sequence[str] = ()) -> list[str]:
    """Aqua packages that provide the command of a server binary: the known mapping, then registry names
    whose repository is called like the command."""
    candidates: list[str] = []
    mapped = KNOWN_BINARIES.get(command.lower())
    if mapped and (not registry_names or mapped in registry_names):
        candidates.append(mapped)
    lowered = command.lower()
    for name in registry_names:
        if name.rsplit("/", 1)[-1].lower() == lowered and name not in candidates:
            candidates.append(name)
        if len(candidates) >= 3:
            break
    return candidates


def system_tool_rows(
    system_tools: Sequence[SystemTool],
    packages: Sequence[ToolPackage],
    registry_names: Sequence[str] = (),
) -> list[dict[str, object]]:
    """Rows of the server binaries, with the aqua package that could replace each one."""
    present = {package.name for package in packages}
    rows = []
    for tool in system_tools:
        candidates = aqua_candidates(tool.name, registry_names)
        already = next((name for name in candidates if name in present), "")
        rows.append({
            "name": tool.name,
            "target": tool.path or tool.command or tool.name,
            "aqua_package": already or (candidates[0] if candidates else ""),
            "aqua_present": bool(already),
        })
    return rows


def unknown_package_messages(
    packages: Sequence[ToolPackage], registry_names: Sequence[str], *, check_registry: bool = True
) -> list[str]:
    """Warnings of the deploy recap: packages missing from the registry (when known) and unpinned ones."""
    messages: list[str] = []
    known = set(registry_names)
    lowered = {name.lower(): name for name in registry_names}
    for package in packages:
        if check_registry and known and package.name not in known:
            exact = lowered.get(package.name.lower())
            if exact:
                messages.append(f"{package.name} : casse differente dans le registre aqua, utilise {exact}.")
            else:
                messages.append(
                    f"{package.name} est absent du registre aqua standard ({AQUA_REGISTRY_REF}) : le deploy echouera sans doute. "
                    "Verifie le nom."
                )
        if not package.version:
            messages.append(f"{package.name} n'a pas de version figee : le deploy n'est pas reproductible. Choisis une version.")
    return messages
