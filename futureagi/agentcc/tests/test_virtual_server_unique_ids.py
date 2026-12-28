"""Tests enforcing unique virtual MCP server IDs within an organization."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import serializers

from agentcc.serializers.org_config import _with_virtual_server_ids
from agentcc.services.config_push import (
    OrgConfigRejected,
    _duplicate_virtual_server_id_error,
    validate_org_config,
)


def test_with_virtual_server_ids_rejects_duplicate_stored_ids():
    shared_id = "vs_01J00000000000000000000001"
    stored = {
        "alpha": {"id": shared_id, "members": ["s1"]},
        "beta": {"id": shared_id, "members": ["s2"]},
    }
    incoming = {
        "alpha": {"id": shared_id, "members": ["s1"]},
        "beta": {"id": shared_id, "members": ["s2"]},
    }

    with pytest.raises(serializers.ValidationError) as exc_info:
        _with_virtual_server_ids(incoming, stored)

    assert "duplicates" in str(exc_info.value)


def test_with_virtual_server_ids_retries_on_minted_id_collision():
    first_id = "vs_01J00000000000000000000001"
    second_id = "vs_01J00000000000000000000002"
    stored = {"alpha": {"id": first_id, "members": ["s1"]}}
    incoming = {
        "alpha": {"id": first_id, "members": ["s1"]},
        "beta": {"members": ["s2"]},
    }

    with patch(
        "agentcc.serializers.org_config._new_virtual_server_id",
        side_effect=[first_id, second_id],
    ):
        result = _with_virtual_server_ids(incoming, stored)

    assert result["alpha"]["id"] == first_id
    assert result["beta"]["id"] == second_id


def test_validate_org_config_rejects_duplicate_virtual_server_ids():
    dup_id = "vs_01J00000000000000000000009"
    mcp = {
        "enabled": True,
        "virtual_servers": {
            "alpha": {"id": dup_id, "members": ["s1"]},
            "beta": {"id": dup_id, "members": ["s2"]},
        },
    }
    assert _duplicate_virtual_server_id_error(mcp) is not None

    cfg = SimpleNamespace(guardrails={}, routing={}, mcp=mcp)
    with pytest.raises(OrgConfigRejected, match="duplicates"):
        validate_org_config(cfg)


def test_duplicate_virtual_server_id_error_allows_distinct_ids():
    mcp = {
        "enabled": True,
        "virtual_servers": {
            "alpha": {"id": "vs_01J00000000000000000000001", "members": ["s1"]},
            "beta": {"id": "vs_01J00000000000000000000002", "members": ["s2"]},
        },
    }
    assert _duplicate_virtual_server_id_error(mcp) is None
