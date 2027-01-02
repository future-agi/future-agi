"""Django and the gateway must reserve the same key metadata.

Django rejects these entries from tenants and strips them at key sync; when the
gateway's keystore defines ``reservedMetadataKeys``, both lists must match.
"""

import re
from pathlib import Path

from agentcc.services.key_metadata import (
    RESERVED_KEY_METADATA_NAMES,
    platform_key_metadata,
    reserved_key_metadata_names,
)
from agentcc.validators import RESERVED_KEY_METADATA, reserved_key_metadata

_KEYSTORE = (
    Path(__file__).resolve().parents[3] / "agentcc-gateway/internal/auth/keystore.go"
)


def _gateway_reserved_keys():
    if not _KEYSTORE.is_file():
        return None
    source = _KEYSTORE.read_text()
    block = re.search(
        r"^var reservedMetadataKeys = map\[string\]struct\{\}\{\n(.*?)^\}",
        source,
        re.MULTILINE | re.DOTALL,
    )
    if block is None:
        return None
    return set(re.findall(r'^\s*"([^"]+)":\s*\{\},', block.group(1), re.MULTILINE))


def test_django_and_the_gateway_reserve_the_same_key_metadata():
    assert RESERVED_KEY_METADATA_NAMES <= RESERVED_KEY_METADATA
    for key in (
        "org_id",
        "user_id",
        "workspace_id",
        "role",
        "billing",
        "billing_mode",
        "bundle_account_age_days",
        "bundle_promo",
        "bundle_promo_expires_at",
        "bundle_seat_user_id",
        "bundle_tier",
        "scopes",
        "budget_limit_usd",
        "is_admin",
        "internal_service",
    ):
        assert key in RESERVED_KEY_METADATA

    gateway = _gateway_reserved_keys()
    if gateway is not None:
        assert gateway == set(RESERVED_KEY_METADATA)


def test_bundle_metadata_and_prefix_are_reserved():
    """Security P0: tenants may never set billing_mode or any bundle_* metadata."""
    spoofed = {
        "billing_mode": "bundle_then_wallet",
        "bundle_tier": "tier_c",
        "bundle_promo": "true",
        "bundle_promo_expires_at": "2099-01-01T00:00:00Z",
        "bundle_seat_user_id": "u-1",
        "bundle_account_age_days": "999",
        "bundle_future_spoof": "yes",
        "env": "prod",
    }
    expected_reserved = sorted(k for k in spoofed if k != "env")
    assert reserved_key_metadata(spoofed) == expected_reserved
    assert reserved_key_metadata_names(spoofed) == expected_reserved
    cleaned = platform_key_metadata(spoofed, organization_id="org-1")
    assert cleaned == {"env": "prod", "org_id": "org-1"}


def test_privileged_account_pool_metadata_keys_are_reserved():
    """Security P0-1: non-admin API keys cannot set is_admin or internal_service."""
    for privileged in ("is_admin", "internal_service", "role"):
        assert privileged in RESERVED_KEY_METADATA
        assert privileged in RESERVED_KEY_METADATA_NAMES
        assert reserved_key_metadata({privileged: "true", "env": "prod"}) == [
            privileged
        ]
        assert reserved_key_metadata_names({privileged: "true", "env": "prod"}) == [
            privileged
        ]
    assert reserved_key_metadata(
        {"is_admin": "true", "internal_service": "true", "env": "prod"}
    ) == ["internal_service", "is_admin"]
    cleaned = platform_key_metadata(
        {"is_admin": "true", "internal_service": "true", "env": "prod"},
        organization_id="org-1",
    )
    assert cleaned == {"env": "prod", "org_id": "org-1"}
    assert "is_admin" not in cleaned
    assert "internal_service" not in cleaned
