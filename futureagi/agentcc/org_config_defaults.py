import math
from typing import Any

DEFAULT_COST_TRACKING: dict[str, Any] = {"enabled": True}

DEFAULT_CACHE: dict[str, Any] = {
    "enabled": False,
    "default_ttl": 300,
    "max_entries": 10000,
}

MIN_SEMANTIC_THRESHOLD = 0.50
MAX_SEMANTIC_THRESHOLD = 1.00
SEMANTIC_THRESHOLD_ERROR = "cache.semantic.threshold must be between 0.50 and 1.00"

DEFAULT_TTL_ERROR = (
    "The cache lifetime (cache.default_ttl) must be a number of seconds, such as "
    "300, or one number with one unit (s, m, h or d), such as 90m or 1h. "
    "It must be from 1 second to 9223372036 seconds. Use 0 for the gateway's default."
)
# The gateway reads the lifetime as a Go duration, which holds no more.
_MAX_TTL_SECONDS = 9_223_372_036

_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _parse_ttl_seconds(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    if isinstance(value, str) and value.isascii():
        v = value.strip().lower()
        if v.isdigit():
            return int(v)
        if len(v) >= 2 and v[-1] in _DURATION_UNITS and v[:-1].isdigit():
            return int(v[:-1]) * _DURATION_UNITS[v[-1]]
    return None


def _coerce_ttl_seconds(value: object) -> int:
    parsed = _parse_ttl_seconds(value)
    return int(DEFAULT_CACHE["default_ttl"]) if parsed is None else parsed


def cache_default_ttl_error(value: object) -> str | None:
    """Refuse a lifetime that would silently become the default one."""
    if not isinstance(value, dict):
        return None
    for name in ("default_ttl", "defaultTtl", "defaultTTL"):
        ttl = value.get(name)
        if ttl is None or ttl == "":
            continue
        parsed = _parse_ttl_seconds(ttl)
        # A part of a second is cut to 0, which means the gateway's default.
        cut_to_zero = parsed == 0 and isinstance(ttl, float) and ttl != 0
        if parsed is None or not 0 <= parsed <= _MAX_TTL_SECONDS or cut_to_zero:
            return DEFAULT_TTL_ERROR
    return None


def _parse_semantic_threshold(raw_threshold: object) -> float | None:
    if isinstance(raw_threshold, bool):
        return None
    if isinstance(raw_threshold, (int, float, str)):
        try:
            parsed = float(raw_threshold)
        except (ValueError, TypeError, OverflowError):
            return None
    else:
        return None
    if not math.isfinite(parsed):
        return None
    if not (MIN_SEMANTIC_THRESHOLD <= parsed <= MAX_SEMANTIC_THRESHOLD):
        return None
    return parsed


def cache_semantic_threshold_error(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    semantic = value.get("semantic")
    if not isinstance(semantic, dict):
        return None
    if "threshold" not in semantic or semantic["threshold"] is None:
        return None
    if _parse_semantic_threshold(semantic["threshold"]) is None:
        return SEMANTIC_THRESHOLD_ERROR
    return None


def _normalize_semantic_config(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"enabled": False}
    normalized: dict[str, Any] = dict(value)
    if normalized.get("enabled") is None:
        # Not chosen either, whatever else the section holds.
        normalized.pop("enabled", None)
    else:
        normalized["enabled"] = normalized["enabled"] is True
    raw_threshold = normalized.get("threshold")
    if raw_threshold is not None:
        parsed = _parse_semantic_threshold(raw_threshold)
        if parsed is not None:
            normalized["threshold"] = parsed
        else:
            normalized.pop("threshold", None)
    return normalized


def default_cost_tracking_config() -> dict[str, Any]:
    return DEFAULT_COST_TRACKING.copy()


def normalize_cost_tracking_config(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        value = {}
    normalized = value.copy()
    normalized.setdefault("enabled", True)
    return normalized


def default_cache_config() -> dict[str, Any]:
    return DEFAULT_CACHE.copy()


def normalize_cache_config(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        value = {}
    normalized: dict[str, Any] = value.copy()
    for alias in ("defaultTtl", "defaultTTL"):
        if "default_ttl" not in normalized and alias in normalized:
            normalized["default_ttl"] = normalized[alias]
    if "max_entries" not in normalized and "maxEntries" in normalized:
        normalized["max_entries"] = normalized["maxEntries"]
    for key, default in DEFAULT_CACHE.items():
        normalized.setdefault(key, default)
    normalized["default_ttl"] = _coerce_ttl_seconds(normalized.get("default_ttl"))
    if normalized.get("semantic") is None:
        # The organization has not chosen: the gateway's own setting applies.
        normalized.pop("semantic", None)
    else:
        normalized["semantic"] = _normalize_semantic_config(normalized["semantic"])
    normalized.pop("defaultTtl", None)
    normalized.pop("defaultTTL", None)
    normalized.pop("maxEntries", None)
    return normalized
