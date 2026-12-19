"""Constants-only ClickHouse SQL expressions for `environment` and `release`.

Kept free of sibling/package imports so both legacy (`query_builders/dashboard.py`)
and v2 (`v2/query_builders/filters.py`) modules can share these expressions
without introducing an import cycle.
"""

from __future__ import annotations

from typing import Final

# What the 039 DEFAULT expressions compute from the span and resource OTEL
# attributes (the first non-blank value wins, trimmed, span keys first). 039
# spells each resource read getSubcolumn(resource_attrs, 'key.:`Type`') so an
# INSERT that omits resource_attrs still works; reads use the equivalent
# resource_attrs.`key`.:Type subcolumn. Otherwise they must stay token-identical
# to 039 (test_observe_filter_fixes pins this).
ENVIRONMENT_FROM_ATTRS_SQL: Final[str] = (
    "multiIf("
    "mapContains(attrs_string, 'langfuse.environment') AND (trimBoth(attrs_string['langfuse.environment']) != ''), trimBoth(attrs_string['langfuse.environment']), "
    "mapContains(attrs_string, 'deployment.environment.name') AND (trimBoth(attrs_string['deployment.environment.name']) != ''), trimBoth(attrs_string['deployment.environment.name']), "
    "mapContains(attrs_string, 'deployment.environment') AND (trimBoth(attrs_string['deployment.environment']) != ''), trimBoth(attrs_string['deployment.environment']), "
    "mapContains(attrs_string, 'environment') AND (trimBoth(attrs_string['environment']) != ''), trimBoth(attrs_string['environment']), "
    "trimBoth(ifNull(resource_attrs.`langfuse.environment`.:String, '')) != '', trimBoth(ifNull(resource_attrs.`langfuse.environment`.:String, '')), "
    "ifNull(toString(resource_attrs.`langfuse.environment`.:Date), '') != '', ifNull(toString(resource_attrs.`langfuse.environment`.:Date), ''), "
    "trimBoth(ifNull(resource_attrs.`deployment.environment.name`.:String, '')) != '', trimBoth(ifNull(resource_attrs.`deployment.environment.name`.:String, '')), "
    "ifNull(toString(resource_attrs.`deployment.environment.name`.:Date), '') != '', ifNull(toString(resource_attrs.`deployment.environment.name`.:Date), ''), "
    "trimBoth(ifNull(resource_attrs.`deployment.environment`.:String, '')) != '', trimBoth(ifNull(resource_attrs.`deployment.environment`.:String, '')), "
    "ifNull(toString(resource_attrs.`deployment.environment`.:Date), '') != '', ifNull(toString(resource_attrs.`deployment.environment`.:Date), ''), "
    "trimBoth(ifNull(resource_attrs.environment.:String, '')) != '', trimBoth(ifNull(resource_attrs.environment.:String, '')), "
    "ifNull(toString(resource_attrs.environment.:Date), '') != '', ifNull(toString(resource_attrs.environment.:Date), ''), "
    "'default')"
)

RELEASE_FROM_ATTRS_SQL: Final[str] = (
    "multiIf("
    "mapContains(attrs_string, 'langfuse.release') AND (trimBoth(attrs_string['langfuse.release']) != ''), trimBoth(attrs_string['langfuse.release']), "
    "mapContains(attrs_string, 'release') AND (trimBoth(attrs_string['release']) != ''), trimBoth(attrs_string['release']), "
    "mapContains(attrs_string, 'service.version') AND (trimBoth(attrs_string['service.version']) != ''), trimBoth(attrs_string['service.version']), "
    "trimBoth(ifNull(resource_attrs.`langfuse.release`.:String, '')) != '', trimBoth(ifNull(resource_attrs.`langfuse.release`.:String, '')), "
    "ifNull(toString(resource_attrs.`langfuse.release`.:Date), '') != '', ifNull(toString(resource_attrs.`langfuse.release`.:Date), ''), "
    "trimBoth(ifNull(resource_attrs.release.:String, '')) != '', trimBoth(ifNull(resource_attrs.release.:String, '')), "
    "ifNull(toString(resource_attrs.release.:Date), '') != '', ifNull(toString(resource_attrs.release.:Date), ''), "
    "trimBoth(ifNull(resource_attrs.`service.version`.:String, '')) != '', trimBoth(ifNull(resource_attrs.`service.version`.:String, '')), "
    "ifNull(toString(resource_attrs.`service.version`.:Date), '') != '', ifNull(toString(resource_attrs.`service.version`.:Date), ''), "
    "'')"
)

# The read expressions. A row stored before 039 (or written by a pod or
# collector that still sent the 028 constants) holds 'default' / '' in the
# column even when its attributes name a value: parts merged under 028 keep
# the constant, and 039 changes only the DEFAULT. Those rows fall back to the
# attributes, so every reader sees the same value 039 computes for new rows.
ENVIRONMENT_READ_SQL: Final[str] = (
    "if(environment NOT IN ('', 'default'), toString(environment), "
    f"{ENVIRONMENT_FROM_ATTRS_SQL})"
)

RELEASE_READ_SQL: Final[str] = (
    f"if(release != '', toString(release), {RELEASE_FROM_ATTRS_SQL})"
)

__all__ = [
    "ENVIRONMENT_FROM_ATTRS_SQL",
    "ENVIRONMENT_READ_SQL",
    "RELEASE_FROM_ATTRS_SQL",
    "RELEASE_READ_SQL",
]
