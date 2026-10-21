"""YAML loading that keeps the source text of numeric scalars.

``yaml.safe_load`` turns ``version: 22.10`` into the float ``22.1``. Version-like
fields must be read as text, so floats keep the scalar exactly as written.
"""

from __future__ import annotations

from typing import Any

import yaml


class TextFloat(float):
    """A float that remembers the scalar text it was parsed from."""

    text: str

    def __new__(cls, value: float, text: str) -> TextFloat:
        number = super().__new__(cls, value)
        number.text = text
        return number


class _TextKeepingLoader(yaml.SafeLoader):
    pass


def _construct_float(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> TextFloat:
    return TextFloat(loader.construct_yaml_float(node), str(node.value))


_TextKeepingLoader.add_constructor("tag:yaml.org,2002:float", _construct_float)


def load_yaml(text: str) -> Any:
    # _TextKeepingLoader is a SafeLoader: it only builds plain YAML types.
    return yaml.load(text, Loader=_TextKeepingLoader)


def scalar_text(value: Any) -> str | None:
    """Return a scalar as stripped text (``None`` when absent or empty)."""

    if value is None:
        return None
    if isinstance(value, TextFloat):
        clean = value.text.strip()
    elif isinstance(value, bool):
        clean = "true" if value else "false"
    else:
        clean = str(value).strip()
    return clean or None
