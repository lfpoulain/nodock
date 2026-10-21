from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from nodock.services.config_yaml import scalar_text

TOOLS_SECTION_KEYS = ("manager", "type", "packages", "system")
TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$")
TOOL_VERSION_RE = re.compile(r"^[^\s,]+$")
SYSTEM_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


@dataclass(frozen=True)
class ToolPackage:
    name: str
    version: str | None = None

    @property
    def display_name(self) -> str:
        value = self.name
        if self.version:
            value = f"{value}@{self.version}"
        return value


@dataclass(frozen=True)
class SystemTool:
    name: str
    path: str | None = None
    command: str | None = None

    @property
    def display_name(self) -> str:
        target = self.path or self.command or self.name
        return f"{self.name}={target}"


def parse_tools_section(raw: Any) -> tuple[tuple[ToolPackage, ...], tuple[SystemTool, ...]]:
    """Parse the YAML ``tools`` value: a mapping, or a bare list meaning aqua packages only."""

    if raw is None or raw == "":
        return (), ()
    if isinstance(raw, list):
        return parse_tool_packages(raw), ()
    if not isinstance(raw, dict):
        raise ValueError("tools doit etre un objet {manager, packages, system} ou une liste de packages aqua.")
    return parse_tool_packages(raw), parse_system_tools(raw)


def parse_tool_packages(raw: Any) -> tuple[ToolPackage, ...]:
    if raw is None or raw == "":
        return ()
    if isinstance(raw, dict):
        manager = str(raw.get("manager") or raw.get("type") or "aqua").strip().lower()
        if manager != "aqua":
            raise ValueError("tools.manager doit etre aqua.")
        raw_packages = raw.get("packages") or []
    elif isinstance(raw, list):
        raw_packages = raw
    else:
        raise ValueError("tools.packages doit etre une liste.")
    if not isinstance(raw_packages, list):
        raise ValueError("tools.packages doit etre une liste.")

    packages: dict[str, ToolPackage] = {}
    for item in raw_packages:
        package = _tool_package(item)
        if package is None:
            continue
        packages[package.name] = package
    return tuple(packages.values())


def parse_tool_packages_text(text: str) -> tuple[ToolPackage, ...]:
    return parse_tool_packages(_text_lines(text))


def tool_packages_to_text(packages: tuple[ToolPackage, ...]) -> str:
    if not packages:
        return ""
    return "\n".join(package.display_name for package in packages) + "\n"


def tool_packages_to_yaml(packages: tuple[ToolPackage, ...]) -> dict[str, object]:
    return {"manager": "aqua", "packages": tool_packages_to_aqua_packages(packages)}


def tool_packages_to_aqua_packages(packages: tuple[ToolPackage, ...]) -> list[dict[str, str]]:
    return [{"name": package.name, **({"version": package.version} if package.version else {})} for package in packages]


def parse_system_tools(raw: Any) -> tuple[SystemTool, ...]:
    if raw is None or raw == "":
        return ()
    if isinstance(raw, dict):
        raw_tools = raw.get("system") or []
    elif isinstance(raw, list):
        raw_tools = raw
    else:
        raise ValueError("tools.system doit etre une liste.")
    if raw_tools is None or raw_tools == "":
        return ()
    if not isinstance(raw_tools, list):
        raise ValueError("tools.system doit etre une liste.")
    tools: dict[str, SystemTool] = {}
    for item in raw_tools:
        tool = _system_tool(item)
        if tool is None:
            continue
        tools[tool.name] = tool
    return tuple(tools.values())


def parse_system_tools_text(text: str) -> tuple[SystemTool, ...]:
    return parse_system_tools(_text_lines(text))


def _text_lines(text: str) -> list[str]:
    lines = (line.strip() for line in text.splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def system_tools_to_text(tools: tuple[SystemTool, ...]) -> str:
    if not tools:
        return ""
    return "\n".join(tool.display_name for tool in tools) + "\n"


def system_tools_to_yaml(tools: tuple[SystemTool, ...]) -> list[dict[str, str]]:
    return [
        {
            "name": tool.name,
            **({"path": tool.path} if tool.path else {}),
            **({"command": tool.command} if tool.command else {}),
        }
        for tool in tools
    ]


def tools_to_yaml(
    packages: tuple[ToolPackage, ...],
    system_tools: tuple[SystemTool, ...] = (),
) -> dict[str, object]:
    data = tool_packages_to_yaml(packages)
    if system_tools:
        data["system"] = system_tools_to_yaml(system_tools)
    return data


def _tool_package(raw: object) -> ToolPackage | None:
    if isinstance(raw, str):
        return _tool_package_from_string(raw)
    if not isinstance(raw, dict):
        raise ValueError("tools.packages: chaque entree doit etre une chaine ou un objet.")
    name = _clean_tool_name(str(raw.get("name") or ""))
    if not name:
        return None
    version = _clean_version(scalar_text(raw.get("version")) or "")
    registry = str(raw.get("registry") or "standard").strip().lower()
    if registry != "standard":
        raise ValueError("NoDock supporte seulement le registre aqua standard. Utilise tools.system pour un binaire systeme.")
    return ToolPackage(name=name, version=version)


def _tool_package_from_string(value: str) -> ToolPackage | None:
    clean = value.strip()
    if not clean:
        return None
    if "," in clean:
        possible_registry, possible_package = clean.split(",", 1)
        if "/" not in possible_registry:
            if possible_registry.strip().lower() != "standard":
                raise ValueError("NoDock supporte seulement le registre aqua standard. Utilise tools.system pour un binaire systeme.")
            clean = possible_package.strip()
    name, version = _split_name_version(clean)
    name = _clean_tool_name(name)
    if not name:
        return None
    return ToolPackage(name=name, version=_clean_version(version))


def _split_name_version(value: str) -> tuple[str, str]:
    if "@" not in value:
        return value, ""
    name, version = value.rsplit("@", 1)
    return name, version


def _clean_tool_name(value: str) -> str:
    clean = value.strip()
    if not clean:
        return ""
    if ".." in clean.split("/") or not TOOL_NAME_RE.fullmatch(clean):
        raise ValueError(f"Nom de package aqua invalide: {value!r}. Utilise owner/repo.")
    return clean


def _clean_version(value: str) -> str | None:
    clean = value.strip()
    if not clean:
        return None
    if not TOOL_VERSION_RE.fullmatch(clean):
        raise ValueError(f"Version aqua invalide: {value!r}.")
    return clean


def _system_tool(raw: object) -> SystemTool | None:
    if isinstance(raw, str):
        return _system_tool_from_string(raw)
    if not isinstance(raw, dict):
        raise ValueError("tools.system: chaque entree doit etre une chaine ou un objet.")
    name = str(raw.get("name") or "").strip()
    path = str(raw.get("path") or "").strip()
    command = str(raw.get("command") or "").strip()
    if not name:
        name = _system_tool_name_from_target(path or command)
    return _clean_system_tool(name, path or None, command or None)


def _system_tool_from_string(value: str) -> SystemTool | None:
    clean = value.strip()
    if not clean:
        return None
    if "=" in clean:
        name, target = clean.split("=", 1)
        target = target.strip()
        return _clean_system_tool(name.strip(), target if _looks_like_path(target) else None, None if _looks_like_path(target) else target)
    if _looks_like_path(clean):
        return _clean_system_tool(_system_tool_name_from_target(clean), clean, None)
    return _clean_system_tool(clean, None, clean)


def _clean_system_tool(name: str, path: str | None, command: str | None) -> SystemTool:
    clean_name = name.strip()
    if not SYSTEM_TOOL_NAME_RE.fullmatch(clean_name):
        raise ValueError(f"Nom d'outil systeme invalide: {name!r}.")
    if path:
        path = path.strip()
    if command:
        command = command.strip()
    if not path and not command:
        raise ValueError(f"tools.system[{clean_name}]: path ou command requis.")
    return SystemTool(name=clean_name, path=path or None, command=command or None)


def _looks_like_path(value: str) -> bool:
    return value.startswith(("/", "~", ".")) or "\\" in value


def _system_tool_name_from_target(value: str) -> str:
    clean = value.strip().rstrip("/\\")
    if not clean:
        return ""
    return re.split(r"[/\\]", clean)[-1]
