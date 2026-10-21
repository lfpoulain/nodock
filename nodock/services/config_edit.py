from __future__ import annotations

import difflib


def unified_config_diff(current_text: str, next_text: str) -> str:
    current_lines = _normalized_lines(current_text)
    next_lines = _normalized_lines(next_text)
    if current_lines == next_lines:
        return ""
    return "\n".join(
        difflib.unified_diff(
            current_lines,
            next_lines,
            fromfile="nodock.yml actuel",
            tofile="edition",
            lineterm="",
        )
    )


def _normalized_lines(text: str) -> list[str]:
    return (text or "").rstrip().splitlines()
