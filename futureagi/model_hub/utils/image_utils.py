import json
from typing import Any


def parse_image_urls(value: str | list[Any] | tuple[Any, ...]) -> list[str]:
    """Parse image URLs from a list/tuple, JSON array, or comma-separated string.

    Supports three formats:
    1. Native list/tuple: ["url1", "url2"]
    2. JSON array: '["url1", "url2"]'
    3. Comma-separated: 'url1, url2'

    Returns a list of stripped, non-empty URL strings.
    """
    if isinstance(value, (list, tuple)):
        return [str(p).strip() for p in value if p is not None and str(p).strip()]
    if not isinstance(value, str):
        return []
    value = value.strip()
    if value.startswith("["):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list) and all(
                isinstance(item, str) for item in parsed
            ):
                return [p.strip() for p in parsed if p.strip()]
        except (json.JSONDecodeError, TypeError):
            pass
    return [url.strip() for url in value.split(",") if url.strip()]
