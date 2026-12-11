"""Django and the gateway must reserve the same key metadata.

Django rejects these entries from tenants and strips them at key sync; the
gateway refuses changes to them on an existing key. A name on one list and not
the other is either rejected for nothing or left open on one side.
"""

import re
from pathlib import Path

from agentcc.validators import RESERVED_KEY_METADATA, reserved_key_metadata

_KEYSTORE = (
    Path(__file__).resolve().parents[3] / "agentcc-gateway/internal/auth/keystore.go"
)


def _gateway_reserved_keys():
    source = _KEYSTORE.read_text()
    block = re.search(
        r"^var reservedMetadataKeys = map\[string\]struct\{\}\{\n(.*?)^\}",
        source,
        re.MULTILINE | re.DOTALL,
    )
    assert block, f"reservedMetadataKeys not found in {_KEYSTORE}"
    return set(re.findall(r'^\s*"([^"]+)":\s*\{\},', block.group(1), re.MULTILINE))


def test_django_and_the_gateway_reserve_the_same_key_metadata():
    gateway = _gateway_reserved_keys()

    assert gateway, "parsed no reserved keys from the gateway"
    assert gateway == set(RESERVED_KEY_METADATA)


def test_privileged_account_pool_metadata_keys_are_reserved():
    """Security P0-1: non-admin API keys cannot set is_admin or internal_service."""
    from agentcc.services.key_metadata import (
        RESERVED_KEY_METADATA_NAMES,
        platform_key_metadata,
        reserved_key_metadata_names,
    )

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

