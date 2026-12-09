"""An organization that never saved Fail Open is pushed fail_open false.

The gateway node's own guardrails.fail_open defaults to true and applies to an
organization whose pushed section carries no fail_open. So every push of a
guardrails section the organization saved without Fail Open sends it false, as
the released version does: a check that errors or times out refuses the
request. The default is applied to the pushed copy only; the stored section
keeps no fail_open the organization did not save. A saved true or false is
pushed as saved. Synthetic data only.

The gateway side (an org fail_open false refuses a request whose check errors
or times out, on a node that fails open) is pinned in agentcc-gateway by
TestWQ2FailurePolicy (internal/guardrails/org_settings_test.go) and the
"node fail_open true, org false" case of
TestR7iOrgCheckErrorsFollowTheNodesFailOpen
(internal/guardrails/r7i_org_pipeline_node_test.go).
"""

import copy
from unittest.mock import MagicMock, patch

import pytest

from agentcc.contracts.gateway_admin import GuardrailConfig
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import config_push

BLOCKLIST_RULE = {
    "name": "keyword-blocklist",
    "enabled": True,
    "action": "block",
    "config": {"words": ["synthetic-word"]},
}
BLOCKLIST_MAP = {
    "keyword-blocklist": {
        "enabled": True,
        "action": "block",
        "config": {"words": ["synthetic-word"]},
    }
}

# Every stored shape a guardrails section can hold with no Fail Open saved.
UNSAVED = {
    "rules": {"rules": [BLOCKLIST_RULE]},
    "checks-list": {"checks": [BLOCKLIST_RULE]},
    "checks-map": {"checks": BLOCKLIST_MAP},
    "empty-checks-map": {"checks": {}},
    "empty-checks-list": {"checks": []},
    "emptied-rules": {"rules": []},
    "tool-calls-only": {"tool_calls": {"enabled": True, "checks": ["pii-detection"]}},
    "enabled-flag-only": {"enabled": True},
    "mode-only": {"rules": [BLOCKLIST_RULE], "pipeline_mode": "sequential"},
    "saved-null": {"checks": BLOCKLIST_MAP, "fail_open": None, "failOpen": None},
}

# Stored shapes with a saved Fail Open, in either spelling.
SAVED_SHAPES = {
    "rules": lambda key, value: {"rules": [BLOCKLIST_RULE], key: value},
    "checks-list": lambda key, value: {"checks": [BLOCKLIST_RULE], key: value},
    "checks-map": lambda key, value: {"checks": BLOCKLIST_MAP, key: value},
    "empty-checks-map": lambda key, value: {"checks": {}, key: value},
}


@pytest.fixture
def gateway():
    client = MagicMock()
    with patch.object(config_push, "get_gateway_client", return_value=client):
        yield client


def _stored(organization, guardrails):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        guardrails=copy.deepcopy(guardrails),
    )


def _sent_guardrails(gateway, organization):
    sent = [
        call.args[1]
        for call in gateway.set_org_config.call_args_list
        if call.args[0] == str(organization.id)
    ]
    assert sent, "nothing was pushed"
    return sent[-1]["guardrails"]


def _pushes_to(gateway, org_id):
    return sum(
        1 for call in gateway.set_org_config.call_args_list if call.args[0] == org_id
    )


def _every_push(organization, gateway, config):
    """The guardrails section each push path builds for `config`: a save's
    push, the resync of every org, the bulk read (_build_payload) and
    pushed_guardrails."""
    org_id = str(organization.id)
    assert config_push.push_org_config(org_id, config) is True
    single = _sent_guardrails(gateway, organization)
    pushes = _pushes_to(gateway, org_id)
    config_push.push_all_org_configs()
    # The resync pushed this org again, so `resync` is not the earlier push.
    assert _pushes_to(gateway, org_id) == pushes + 1
    resync = _sent_guardrails(gateway, organization)
    return {
        "push_org_config": single,
        "push_all_org_configs": resync,
        "_build_payload": config_push._build_payload(org_id, config)["guardrails"],
        "pushed_guardrails": config_push.pushed_guardrails(config),
    }


@pytest.mark.unit
@pytest.mark.parametrize("shape", sorted(UNSAVED))
def test_a_section_without_a_saved_fail_open_is_transformed_with_it_off(shape):
    section = copy.deepcopy(UNSAVED[shape])

    pushed = config_push._transform_guardrails(section)

    assert pushed["fail_open"] is False
    assert GuardrailConfig.model_validate(pushed).fail_open is False
    assert "failOpen" not in pushed
    assert section == UNSAVED[shape]


@pytest.mark.unit
def test_the_pipeline_mode_never_saved_is_still_left_to_the_node():
    pushed = config_push._transform_guardrails({"rules": [BLOCKLIST_RULE]})

    assert pushed["fail_open"] is False
    assert "pipeline_mode" not in pushed


@pytest.mark.unit
@pytest.mark.parametrize("section", [None, {}])
def test_no_section_still_pushes_no_section(section):
    """No section means no org check for the gateway to run, so there is no
    check for Fail Open to decide on."""
    assert config_push._transform_guardrails(section) == section


@pytest.mark.integration
@pytest.mark.parametrize("shape", sorted(UNSAVED))
def test_every_push_path_sends_fail_open_off_when_never_saved(
    organization, gateway, shape
):
    config = _stored(organization, UNSAVED[shape])

    for path, section in _every_push(organization, gateway, config).items():
        assert section["fail_open"] is False, path

    # Nothing is written back: the stored row holds only what was saved.
    config.refresh_from_db()
    assert config.guardrails == UNSAVED[shape]


@pytest.mark.integration
@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize("key", ["fail_open", "failOpen"])
@pytest.mark.parametrize("shape", sorted(SAVED_SHAPES))
def test_every_push_path_sends_a_saved_fail_open_as_saved(
    organization, gateway, shape, key, value
):
    stored = SAVED_SHAPES[shape](key, value)
    config = _stored(organization, stored)

    for path, section in _every_push(organization, gateway, config).items():
        assert section["fail_open"] is value, path

    config.refresh_from_db()
    assert config.guardrails == stored
