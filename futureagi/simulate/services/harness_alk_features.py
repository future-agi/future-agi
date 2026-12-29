from __future__ import annotations

import uuid
from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from django.conf import settings

if TYPE_CHECKING:
    from simulate.models.hosted_harness import HostedHarnessJob

ALK_FEATURE_SETTINGS: Mapping[str, str] = MappingProxyType(
    {
        "live_schema": "HARNESS_ALK_LIVE_SCHEMA_ENABLED",
        "install_ladder": "HARNESS_ALK_INSTALL_LADDER_ENABLED",
        "observe_launch": "HARNESS_ALK_OBSERVE_LAUNCH_ENABLED",
        "observe_request_shape": "HARNESS_ALK_OBSERVE_REQUEST_SHAPE_ENABLED",
    }
)


def _normalize_org_id(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, uuid.UUID):
        return str(value)
    raw = str(value).strip()
    if not raw:
        return ""
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        return raw


def _allowed_org_ids() -> frozenset[str]:
    raw = getattr(settings, "HARNESS_ALK_FEATURE_ORG_IDS", ())
    if not raw:
        return frozenset()
    items = raw.split(",") if isinstance(raw, str) else raw
    return frozenset(
        normalized for item in items if (normalized := _normalize_org_id(item))
    )


def _job_org_id(job: HostedHarnessJob) -> str:
    org_id = getattr(job, "organization_id", None)
    if org_id is None:
        org = getattr(job, "organization", None)
        org_id = getattr(org, "id", None)
    return _normalize_org_id(org_id)


def alk_features(job: HostedHarnessJob) -> dict[str, bool]:
    """Return enabled ALK build-repair features for ``job``.

    Only truthy flags are included (always mapped to ``True``). When
    ``HARNESS_ALK_FEATURE_ORG_IDS`` is non-empty, only jobs whose organization
    is listed receive enabled features; an empty allowlist enables turned-on
    features for every organization. Returns ``{}`` when no feature applies so
    dispatchers omit the ``alk_features`` metadata key entirely.
    """
    enabled = {
        feature: True
        for feature, setting_name in ALK_FEATURE_SETTINGS.items()
        if bool(getattr(settings, setting_name, False))
    }
    if not enabled:
        return {}
    allowlist = _allowed_org_ids()
    if allowlist and _job_org_id(job) not in allowlist:
        return {}
    return enabled
