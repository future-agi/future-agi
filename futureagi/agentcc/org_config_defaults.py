from typing import Any

DEFAULT_COST_TRACKING: dict[str, Any] = {"enabled": True}

DEFAULT_CACHE: dict[str, Any] = {
    "enabled": False,
    "default_ttl": 300,
    "max_entries": 10000,
}

_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _coerce_ttl_seconds(value: object) -> int:
    if isinstance(value, bool):
        return int(DEFAULT_CACHE["default_ttl"])
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v.isdigit():
            return int(v)
        if len(v) >= 2 and v[-1] in _DURATION_UNITS and v[:-1].isdigit():
            return int(v[:-1]) * _DURATION_UNITS[v[-1]]
    return int(DEFAULT_CACHE["default_ttl"])


def _normalize_semantic_config(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"enabled": False}
    normalized: dict[str, Any] = dict(value)
    normalized["enabled"] = bool(normalized.get("enabled", False))
    raw_threshold = normalized.get("threshold")
    if raw_threshold is not None:
        if isinstance(raw_threshold, bool):
            normalized.pop("threshold", None)
        else:
            try:
                parsed = float(raw_threshold)
            except (TypeError, ValueError):
                normalized.pop("threshold", None)
            else:
                if 0.0 < parsed <= 1.0:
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
    return {**DEFAULT_CACHE, "semantic": {"enabled": False}}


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
    normalized["semantic"] = _normalize_semantic_config(normalized.get("semantic"))
    normalized.pop("defaultTtl", None)
    normalized.pop("defaultTTL", None)
    normalized.pop("maxEntries", None)
    return normalized
