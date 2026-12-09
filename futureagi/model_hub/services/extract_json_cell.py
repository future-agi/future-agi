"""Pure JSON cell extraction helper shared by dynamic-column views."""

from __future__ import annotations

import ast
import json
from typing import Any


def extract_json_value(raw_value: Any, json_key: str) -> str | None:
    """Extract a dot-separated key from a JSON (or Python-literal) cell string.

    - Parses standard JSON first so ``true``, ``false``, and ``null`` decode
      faithfully, falling back to ``ast.literal_eval`` for legacy Python
      literal strings.
    - Returns ``None`` (empty cell) for empty inputs, missing keys, or JSON
      ``null`` values instead of raising ``KeyError``.
    - Raises ``ValueError`` when a non-empty cell cannot be parsed or when a
      non-object intermediate value is traversed.
    """
    if raw_value is None or raw_value == "":
        return None

    if isinstance(raw_value, (dict, list)):
        data = raw_value
    elif isinstance(raw_value, str):
        try:
            data = json.loads(raw_value)
        except (ValueError, TypeError):
            try:
                python_obj = ast.literal_eval(raw_value)
            except (ValueError, SyntaxError) as exc:
                raise ValueError(
                    f"Invalid data format - cannot parse as JSON: {exc}"
                ) from exc
            data = json.loads(json.dumps(python_obj))
    else:
        raise ValueError("Invalid data format - cannot parse as JSON")

    value: Any = data
    for key in json_key.split("."):
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError(
                f"Cannot extract key '{key}' - parent value is not a valid JSON object"
            )
        if key not in value:
            return None
        value = value[key]

    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
