from __future__ import annotations

import os
import hashlib
import ipaddress
import logging
import re
import string
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from nodock.config import Settings
from nodock.services.file_io import atomic_write_text

INSTANCE_CONFIG_FILENAME = "instance.yml"
APP_URL_PLACEHOLDERS = {"name", "app_name", "subdomain", "port", "host"}
_LOOSE_HOST_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,252}")


@dataclass(frozen=True)
class InstanceConfig:
    path: Path
    app_url_template: str = ""
    app_host: str = ""


def instance_config_path(settings: Settings) -> Path:
    return settings.config_dir / INSTANCE_CONFIG_FILENAME


def read_instance_config(settings: Settings) -> InstanceConfig:
    path = instance_config_path(settings)
    raw = _read_yaml(path)
    template = str(_env_or_raw("NODOCK_APP_URL_TEMPLATE", raw, "app_url_template", "") or "").strip()
    try:
        template = validate_app_url_template(template)
    except ValueError:
        template = ""
    host = str(_env_or_raw("NODOCK_APP_HOST", raw, "app_host", "") or "").strip()
    try:
        host = validate_app_host(host)
    except ValueError:
        host = ""
    return InstanceConfig(path=path, app_url_template=template, app_host=host)


def write_instance_config(settings: Settings, config: InstanceConfig) -> None:
    template = validate_app_url_template(config.app_url_template)
    host = validate_app_host(config.app_host)
    path = instance_config_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, yaml.safe_dump({"app_url_template": template, "app_host": host}, sort_keys=False, allow_unicode=False))


def normalize_subdomain(value: str | None) -> str | None:
    clean = (value or "").strip().lower()
    if not clean:
        return None
    if len(clean) > 63 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", clean):
        raise ValueError("Sous-domaine invalide : 1 a 63 lettres, chiffres ou tirets, sans point ni tiret aux extremites.")
    return clean


def app_subdomain(app_name: str, subdomain: str | None = None) -> str:
    alias = normalize_subdomain(subdomain)
    if alias:
        return alias
    # Technical app names may be 80 characters; DNS labels are limited to 63.
    if len(app_name) > 63:
        suffix = hashlib.sha256(app_name.encode("utf-8")).hexdigest()[:8]
        return f"{app_name[:54].rstrip('-')}-{suffix}"
    return normalize_subdomain(app_name) or app_name


def validate_app_host(value: str) -> str:
    clean = (value or "").strip()
    if not clean:
        return ""
    try:
        address = ipaddress.ip_address(clean.strip("[]"))
        return f"[{address}]" if address.version == 6 else str(address)
    except ValueError:
        if len(clean) > 253 or any(normalize_subdomain(label) is None for label in clean.split(".")):
            raise ValueError("Hote invalide : utilise une IP ou un nom d'hote, sans protocole ni port.") from None
    return clean.lower()


def link_host(config: InstanceConfig, request_host: str) -> str | None:
    """Host used in app links: the configured one, else the host the browser used to reach NoDock.

    The browser's host is not validated by anyone else, so a LAN name with ``_`` or a trailing
    dot is accepted as typed, and anything else gives no link instead of an error.
    """

    configured = (config.app_host or "").strip()
    clean = configured or (request_host or "").strip().rstrip(".")
    try:
        return validate_app_host(clean) or None
    except ValueError:
        if configured:
            return None
        return clean.lower() if _LOOSE_HOST_RE.fullmatch(clean) else None


def app_direct_url(config: InstanceConfig, *, request_host: str, port: int | None) -> str | None:
    host = link_host(config, request_host)
    if not port or not host:
        return None
    return f"http://{host}:{port}"


def app_open_url(
    config: InstanceConfig,
    *,
    request_host: str,
    app_name: str,
    port: int | None,
    subdomain: str | None = None,
) -> str | None:
    if not port:
        return None
    template = config.app_url_template.strip()
    if not template:
        return app_direct_url(config, request_host=request_host, port=port)
    host = link_host(config, request_host)
    if host is None and "{host}" in template:
        return None
    alias = app_subdomain(app_name, subdomain)
    values = {
        "name": alias,
        "subdomain": alias,
        "app_name": app_name,
        "port": str(port),
        "host": host or "",
    }
    return template.format_map(values)


def validate_app_url_template(value: str) -> str:
    template = (value or "").strip()
    if not template:
        return ""
    if any(char in template for char in "\r\n\t"):
        raise ValueError("Adresse d'ouverture invalide: une seule URL est attendue.")
    try:
        parsed_template = list(string.Formatter().parse(template))
    except ValueError as exc:
        raise ValueError("Adresse d'ouverture invalide: placeholders mal formes.") from exc
    for _, field_name, format_spec, conversion in parsed_template:
        if field_name is not None and (field_name not in APP_URL_PLACEHOLDERS or format_spec or conversion):
            allowed = ", ".join(f"{{{item}}}" for item in sorted(APP_URL_PLACEHOLDERS))
            raise ValueError(f"Placeholder inconnu {{{field_name}}}. Valeurs autorisees: {allowed}.")
    sample = template.format_map({"name": "demo", "subdomain": "demo", "app_name": "demo", "port": "18000", "host": "127.0.0.1"})
    parsed = urlparse(sample)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Adresse d'ouverture invalide: utilise une URL http(s), par exemple https://{name}.local.")
    return template


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError, UnicodeDecodeError) as exc:
        # A hand-edited file must not lock the user out of the pages that can rewrite it.
        logging.getLogger(__name__).warning("%s illisible, valeurs par defaut utilisees: %s", path, exc)
        return {}
    return raw if isinstance(raw, dict) else {}


def _env_or_raw(env_key: str, raw: dict[str, Any], raw_key: str, default: object) -> object:
    if env_key in os.environ:
        return os.environ[env_key]
    return raw.get(raw_key, default)
