"""The limits of the property catalog that a deployment can set."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.conf import settings as django_settings

from tfc.settings.runtime_limit_loader import load_setting_snapshot, runtime_setting
from tfc.settings.runtime_setting_specs import (
    PROPERTY_CATALOG_RUNTIME_SETTING_SPECS,
    validate_property_catalog_settings,
)


def _setting(name: str) -> Any:
    return runtime_setting(name, PROPERTY_CATALOG_RUNTIME_SETTING_SPECS)


@dataclass(frozen=True, slots=True)
class PropertyCatalogRuntimeLimits:
    """TrajectDB takes its limits on memory and threads from its own
    configuration, so only what this process enforces is here."""

    max_page_size: int = _setting("PROPERTY_CATALOG_MAX_PAGE_SIZE")
    max_search_bytes: int = _setting("PROPERTY_CATALOG_MAX_SEARCH_BYTES")
    query_wall_ms: int = _setting("PROPERTY_CATALOG_QUERY_WALL_MS")
    read_max_result_bytes: int = _setting("PROPERTY_CATALOG_READ_MAX_RESULT_BYTES")
    cursor_max_age_seconds: int = _setting("PROPERTY_CATALOG_CURSOR_MAX_AGE_SECONDS")
    cursor_max_bytes: int = _setting("PROPERTY_CATALOG_CURSOR_MAX_BYTES")


def load_property_catalog_runtime_limits(
    source: Any = django_settings,
) -> PropertyCatalogRuntimeLimits:
    return load_setting_snapshot(
        PropertyCatalogRuntimeLimits,
        specs=PROPERTY_CATALOG_RUNTIME_SETTING_SPECS,
        source=source,
        fallback=django_settings,
        validator=validate_property_catalog_settings,
    )


RUNTIME_LIMITS = load_property_catalog_runtime_limits()
