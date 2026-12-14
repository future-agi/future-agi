"""Compatibility re-export for ``ee.usage.models.retention_policy``.

Both ``ee.usage.models.retention_policy`` and ``ee.usage.models.retention``
resolve to the exact same canonical model classes.
"""

from ee.usage.models.retention_policy import (  # noqa: F401
    CANONICAL_RETENTION_DATA_TYPES,
    GatewayLogStorageModeChoices,
    OrganizationRetentionPolicy,
    RetentionDataTypeChoices,
    normalize_gateway_log_storage_mode,
    normalize_retention_data_type,
)
