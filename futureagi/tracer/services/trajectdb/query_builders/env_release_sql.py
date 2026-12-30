"""Environment and release expressions shared by all Observe builders."""

from __future__ import annotations

from typing import Final

_ENV_KEYS = ("langfuse.environment", "deployment.environment.name", "deployment.environment", "environment")
_RELEASE_KEYS = ("langfuse.release", "release", "service.version")


def _fallback(keys: tuple[str, ...], *, alias: str = "s", default: str = "''") -> str:
    arms: list[str] = []
    for key in keys:
        escaped = key.replace("'", "''")
        value = f"trimBoth(ifNull(JSONExtractString({alias}.resource_attrs, '{escaped}'), ifNull({alias}.attributes['{escaped}'], '')))"
        arms.extend((f"{value} != ''", value))
    return f"multiIf({', '.join(arms)}, {default})"


ENVIRONMENT_FROM_ATTRS_SQL: Final[str] = _fallback(_ENV_KEYS, default="'default'")
RELEASE_FROM_ATTRS_SQL: Final[str] = _fallback(_RELEASE_KEYS)
ENVIRONMENT_READ_SQL: Final[str] = "if(trimBoth(ifNull(s.environment, '')) NOT IN ('', 'default'), trimBoth(s.environment), " + ENVIRONMENT_FROM_ATTRS_SQL + ")"
RELEASE_READ_SQL: Final[str] = "if(trimBoth(ifNull(s.release, '')) != '', trimBoth(s.release), " + RELEASE_FROM_ATTRS_SQL + ")"

__all__ = ["ENVIRONMENT_FROM_ATTRS_SQL", "ENVIRONMENT_READ_SQL", "RELEASE_FROM_ATTRS_SQL", "RELEASE_READ_SQL"]
