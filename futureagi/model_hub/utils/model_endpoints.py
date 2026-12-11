"""Model configuration validation helpers (platform-value refusal)."""

from __future__ import annotations

_PLATFORM_VALUE_PREFIXES = ("os.environ/", "oidc/")
PLATFORM_VALUE_FORMS = dict(
    zip(_PLATFORM_VALUE_PREFIXES, ("name", "issuer"), strict=True)
)

INVALID_MODEL_CONFIGURATION = (
    "This model configuration is not valid; enter the key and settings from "
    "your provider."
)


class CustomModelConfigError(ValueError):
    """Raised when a user-supplied model configuration is invalid."""


class ModelConfigurationRefused(CustomModelConfigError):
    """A model configuration, or the credentials of a call, holds a reference
    (such as os.environ/... or oidc/...) instead of a literal value.
    ``str()`` is ``INVALID_MODEL_CONFIGURATION`` and nothing else."""

    def __init__(self) -> None:
        super().__init__(INVALID_MODEL_CONFIGURATION)


def _nodes(value):
    """Yield ``value`` and every value of its nested containers once."""
    pending, seen = [value], set()
    while pending:
        current = pending.pop()
        if isinstance(current, dict | list | tuple | set | frozenset):
            if id(current) in seen:
                continue
            seen.add(id(current))
            pending.extend(current.values() if isinstance(current, dict) else current)
        yield current


def platform_value_references(value):
    """Yield ``(form, rest)`` for each string in ``value`` that names a platform
    environment or OIDC reference instead of a literal value."""
    for current in _nodes(value):
        if not isinstance(current, str):
            continue
        trimmed = current.strip()
        lowered = trimmed.lower()
        for prefix in _PLATFORM_VALUE_PREFIXES:
            if lowered.startswith(prefix):
                yield PLATFORM_VALUE_FORMS[prefix], trimmed[len(prefix) :]
                break


def names_platform_value(value) -> bool:
    """Whether any string in ``value`` holds a platform value reference."""
    return next(platform_value_references(value), None) is not None


def refuse_platform_values(value) -> None:
    """Raise ModelConfigurationRefused when ``names_platform_value(value)``."""
    if names_platform_value(value):
        raise ModelConfigurationRefused()
