from agentcc.contracts.gateway_admin import MCPVirtualServerConfig
from agentcc.services.connector_virtual_bundles import (
    GROUP_PRINCIPAL_PREFIX,
    can_teammate_access_bundle,
    extract_allowed_groups,
    normalize_allowed_groups,
)


def test_group_principals_validate_against_gateway_contract_and_round_trip():
    groups = normalize_allowed_groups(["ws-eng", "group:ws-ops", "ws-eng", "  "])
    assert groups == ["ws-eng", "ws-ops"]

    payload = {
        "id": "vs_eng123",
        "title": "Engineering bundle",
        "members": ["github"],
        "naming": "prefixed",
        "access": {
            "keys": ["key_ci"],
            "agents": ["agent_build"],
            "users": [
                "user_direct",
                f"{GROUP_PRINCIPAL_PREFIX}ws-eng",
                f"{GROUP_PRINCIPAL_PREFIX}ws-ops",
            ],
        },
    }
    validated = MCPVirtualServerConfig.model_validate(payload)
    dumped = validated.model_dump(exclude_none=True)

    assert extract_allowed_groups(dumped) == ["ws-eng", "ws-ops"]
    assert "user_direct" in dumped["access"]["users"]


def test_group_access_allows_member_and_denies_non_member_while_keeping_compat():
    bundle = {
        "id": "vs_eng123",
        "members": ["github"],
        "access": {
            "keys": ["key_ci"],
            "agents": ["agent_build"],
            "users": ["user_direct", "group:ws-eng"],
        },
    }

    # Teammate in an allowed group can access/invoke the bundle.
    assert can_teammate_access_bundle(
        bundle,
        user_id="user_alice",
        user_group_ids=["ws-eng"],
    )
    # Teammate outside allowed groups (and without allowed key/agent/user) is denied.
    assert not can_teammate_access_bundle(
        bundle,
        user_id="user_bob",
        user_group_ids=["ws-marketing"],
    )
    # Existing key, agent, and direct user access remain compatible.
    assert can_teammate_access_bundle(bundle, key_id="key_ci")
    assert can_teammate_access_bundle(bundle, agent_id="agent_build")
    assert can_teammate_access_bundle(bundle, user_id="user_direct")

    # Organization-default and unrestricted bundles allow every org caller.
    assert can_teammate_access_bundle(
        {"members": ["github"], "access": {"default_for_org": True}},
        user_id="user_anyone",
        user_group_ids=[],
    )
    assert can_teammate_access_bundle(
        {"members": ["github"]},
        user_id="user_anyone",
        user_group_ids=[],
    )
