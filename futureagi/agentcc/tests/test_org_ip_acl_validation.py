"""Saving an IP allow or deny list refuses new entries the gateway cannot use."""

from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.org_config import ip_acl_error

UPDATE_CONFIG = "/agentcc/gateways/default/update-config/"
ORG_CONFIGS = "/agentcc/org-configs/"
BAD = "203.0.113.0/33"


@pytest.fixture(autouse=True)
def _no_gateway():
    with (
        patch("agentcc.views.gateway.push_org_config", return_value=True),
        patch(
            "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
            return_value=True,
        ),
    ):
        yield


def _store(user, version=1, is_active=True, **ip_acl):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=version,
        is_active=is_active,
        ip_acl=ip_acl,
    )


def _active(user):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )


# What Go's net.ParseCIDR and net.ParseIP answer for each entry; the same list
# is pinned on the gateway in ipacl_test.go.
@pytest.mark.parametrize(
    "entry",
    [
        "203.0.113.7",
        " 203.0.113.7 ",
        "203.0.113.9/24",
        "203.0.113.0/024",
        "0.0.0.0/0",
        "2001:db8::1",
        "2001:db8::/32",
        "::ffff:203.0.113.7",
    ],
)
def test_entry_the_gateway_reads_is_accepted(entry):
    assert ip_acl_error({"enabled": True, "allow": [entry], "deny": [entry]}) is None


@pytest.mark.parametrize(
    "entry",
    [
        BAD,
        "",
        "office",
        "203.0.113",
        "203.0.113.07",
        "203.0.113.0/255.255.255.0",
        "203.0.113.0/",
        "203.0.113.0/+24",
        "203.0.113.0 /24",
        "203.0.113.1-203.0.113.9",
        "fe80::1%eth0",
        "fe80::%eth0/64",
        "2001:db8::/129",
        "*",
        3405803783,
        None,
    ],
)
@pytest.mark.parametrize("key", ["allow", "deny"])
def test_entry_the_gateway_cannot_read_is_named(key, entry):
    error = ip_acl_error({"enabled": True, key: ["198.51.100.1", entry]})
    assert error is not None
    assert f"The IP {key} list" in error
    assert f"'{entry}'" in error


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("url", [UPDATE_CONFIG, ORG_CONFIGS])
@pytest.mark.parametrize("key", ["allow", "deny"])
def test_save_refuses_a_bad_entry(auth_client, user, url, key):
    _store(user)
    response = auth_client.post(
        url, {"ip_acl": {"enabled": True, key: [BAD]}}, format="json"
    )
    assert response.status_code == 400, response.json()
    assert BAD in str(response.json())
    assert _active(user).version == 1


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "patch_acl",
    [{"enabled": False}, {"allow": ["203.0.113.0/24"]}, {"allow": None}],
    ids=["turn off", "correct", "clear"],
)
def test_a_stored_bad_list_can_be_repaired(auth_client, user, patch_acl):
    _store(user, enabled=True, allow=[BAD])
    response = auth_client.post(UPDATE_CONFIG, {"ip_acl": patch_acl}, format="json")
    assert response.status_code == 200, response.json()
    assert _active(user).version == 2


@pytest.mark.integration
@pytest.mark.api
def test_a_stored_bad_list_does_not_block_another_section(auth_client, user):
    _store(user, enabled=True, allow=[BAD])
    response = auth_client.post(
        UPDATE_CONFIG, {"routing": {"strategy": "round_robin"}}, format="json"
    )
    assert response.status_code == 200, response.json()


@pytest.mark.integration
@pytest.mark.api
def test_turning_a_bad_list_back_on_is_refused(auth_client, user):
    _store(user, enabled=False, allow=[BAD])
    response = auth_client.post(
        UPDATE_CONFIG, {"ip_acl": {"enabled": True}}, format="json"
    )
    assert response.status_code == 400, response.json()
    assert f"'{BAD}'" in str(response.json())


@pytest.mark.integration
@pytest.mark.api
def test_rolling_back_to_a_version_with_such_a_list_works(auth_client, user):
    old = _store(user, version=1, is_active=False, enabled=True, allow=[BAD])
    _store(user, version=2)
    response = auth_client.post(f"{ORG_CONFIGS}{old.id}/activate/")
    assert response.status_code == 200, response.json()
    assert _active(user).version == 1


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("url", [UPDATE_CONFIG, ORG_CONFIGS])
@pytest.mark.parametrize("key", ["allow", "deny"])
@pytest.mark.parametrize("added", [[], ["198.51.100.1"]], ids=["same", "one more"])
def test_an_entry_in_force_can_be_saved_again(auth_client, user, url, key, added):
    _store(user, enabled=True, **{key: [BAD]})
    ip_acl = {"enabled": True, key: [BAD, *added]}
    response = auth_client.post(url, {"ip_acl": ip_acl}, format="json")
    assert response.status_code < 300, response.json()
    assert _active(user).version == 2
    assert _active(user).ip_acl[key] == [BAD, *added]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("url", [UPDATE_CONFIG, ORG_CONFIGS])
@pytest.mark.parametrize(
    ("ip_acl", "named"),
    [
        ({"enabled": True, "allow": [BAD, "office"]}, "office"),
        ({"enabled": True, "allow": [BAD], "deny": [BAD]}, "The IP deny list"),
    ],
    ids=["another entry", "the other list"],
)
def test_a_new_bad_entry_beside_one_in_force_is_refused(
    auth_client, user, url, ip_acl, named
):
    _store(user, enabled=True, allow=[BAD])
    response = auth_client.post(url, {"ip_acl": ip_acl}, format="json")
    assert response.status_code == 400, response.json()
    assert named in str(response.json())
    assert _active(user).version == 1
