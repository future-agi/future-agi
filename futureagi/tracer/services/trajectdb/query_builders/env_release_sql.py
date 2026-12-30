"""Environment and release expressions shared by all Observe builders."""

from __future__ import annotations

from typing import Final

from tracer.services.trajectdb.params import text_literal

_ENV_KEYS = ("langfuse.environment", "deployment.environment.name", "deployment.environment", "environment")
_RELEASE_KEYS = ("langfuse.release", "release", "service.version")


def _fallback(keys: tuple[str, ...], *, prefix: str = "s.", default: str = "''") -> str:
    arms: list[str] = []
    for key in map(text_literal, keys):
        value = f"trimBoth(ifNull(JSONExtractString({prefix}attributes['resource_attrs'], {key}), ifNull({prefix}attributes[{key}], '')))"
        arms.extend((f"{value} != ''", value))
    return f"multiIf({', '.join(arms)}, {default})"


def environment_read_sql(prefix: str = "") -> str:
    """The environment of a span of ``spans``, whose columns ``prefix`` leads."""
    return (
        f"if(trimBoth(ifNull({prefix}attributes['environment'], '')) NOT IN ('', 'default'), "
        f"trimBoth({prefix}attributes['environment']), "
        + _fallback(_ENV_KEYS, prefix=prefix, default="'default'")
        + ")"
    )


def release_read_sql(prefix: str = "") -> str:
    """The release of a span of ``spans``, whose columns ``prefix`` leads."""
    return (
        f"if(trimBoth(ifNull({prefix}attributes['release'], '')) != '', trimBoth({prefix}attributes['release']), "
        + _fallback(_RELEASE_KEYS, prefix=prefix)
        + ")"
    )


# For a statement that names ``spans`` ``s``.
ENVIRONMENT_FROM_ATTRS_SQL: Final[str] = _fallback(_ENV_KEYS, default="'default'")
RELEASE_FROM_ATTRS_SQL: Final[str] = _fallback(_RELEASE_KEYS)
ENVIRONMENT_READ_SQL: Final[str] = environment_read_sql("s.")
RELEASE_READ_SQL: Final[str] = release_read_sql("s.")

__all__ = ["ENVIRONMENT_FROM_ATTRS_SQL", "ENVIRONMENT_READ_SQL", "RELEASE_FROM_ATTRS_SQL", "RELEASE_READ_SQL", "environment_read_sql", "release_read_sql"]
