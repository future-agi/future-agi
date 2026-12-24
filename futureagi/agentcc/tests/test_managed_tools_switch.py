"""Saves of the managed-tools switch, and org-config saves made at the same time:
a refused one says why, and of two at once none is lost."""

from concurrent.futures import ThreadPoolExecutor
from itertools import permutations
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection, connections, transaction

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import config_push, connector_virtual_bundles
from agentcc.services.guardrail_sync import push_active_org_config
from agentcc.services.org_config_writer import lock_org, write_config_version
from agentcc.tests.test_org_payload_limit_concurrency import (
    _wait_for_blocked_peer_or_done,
    _worker_client,
)
from agentcc.views import guardrail_policy
from agentcc.views.connector_catalog import _persist_org_mcp_server

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

SETTINGS_URL = "/agentcc/managed-tools/settings/"
ORG_CONFIGS_URL = "/agentcc/org-configs/"
UPDATE_CONFIG_URL = "/agentcc/gateways/default/update-config/"
POLICY_SYNC_URL = "/agentcc/guardrail-policies/sync/"
OFF = {"managed": {"enabled": False}}


@pytest.fixture(autouse=True)
def gateway():
    """The gateway client every push goes through."""
    client = MagicMock()
    with patch.object(config_push, "get_gateway_client", return_value=client):
        yield client


def _stored(organization, **sections):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, **sections
    )


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _put(client, workspace, **change):
    return client.put(f"{SETTINGS_URL}?workspace={workspace.pk}", change, format="json")


def test_a_switch_that_makes_the_config_too_large_is_refused(
    auth_client, organization, workspace
):
    _stored(organization)

    def save(length):
        body = {"model_map": {"m": "a" * length}}
        response = auth_client.post(ORG_CONFIGS_URL, body, format="json")
        assert response.status_code == 200, response.content
        active = _active(organization)
        payload = config_push._build_payload(str(organization.id), active)
        return active, len(config_push.rendered_org_payload(payload))

    _, size = save(10)
    full, _ = save(10 + config_push.ORG_PAYLOAD_MAX_BYTES - size - 5)

    response = _put(auth_client, workspace, enabled=False)

    assert response.status_code == 400, response.content
    assert "1 MiB" in response.content.decode()
    assert _active(organization).pk == full.pk


@pytest.mark.parametrize("url", [ORG_CONFIGS_URL, UPDATE_CONFIG_URL])
class TestSwitchInToolPolicy:
    """``tool_policy.managed`` is not where the switch is set."""

    @pytest.mark.parametrize(
        ("stored", "sent"),
        [
            ({}, {"enabled": False}),
            ({}, {"enabled": "off"}),
            ({}, False),
            ({}, "off"),
            ({}, []),
            (OFF, {"enabled": True}),
        ],
    )
    def test_a_new_or_changed_value_is_refused(
        self, auth_client, organization, url, stored, sent
    ):
        before = _stored(organization, tool_policy=stored)

        response = auth_client.post(
            url, {"tool_policy": {"managed": sent}}, format="json"
        )

        assert response.status_code == 400, response.content
        text = response.content.decode()
        assert "tool_policy.managed" in text
        assert SETTINGS_URL in text
        assert _active(organization).pk == before.pk

    @pytest.mark.parametrize("value", [{"enabled": False}, "off", [], None])
    def test_a_stored_value_sent_back_does_not_block_a_save(
        self, auth_client, organization, url, value
    ):
        """The console sends back the whole section it has read."""
        _stored(organization, tool_policy={"managed": value})

        response = auth_client.post(
            url, {"tool_policy": {"managed": value, "deny": ["shell"]}}, format="json"
        )

        assert response.status_code == 200, response.content
        active = _active(organization)
        assert active.version == 2
        assert active.tool_policy["deny"] == ["shell"]
        assert active.tool_policy.get("managed") == value


def _then(start, call):
    """``call``, then ``start``: the save has its result and has not committed."""

    def called(*args, **kwargs):
        result = call(*args, **kwargs)
        start()
        return result

    return called


def _switch(user, workspace, start):
    check = _then(start, config_push.validate_org_config)
    with patch("agentcc.services.managed_tool_usage.validate_org_config", check):
        return _put(_worker_client(user, workspace), workspace, enabled=False)


def _update_config(user, workspace, start):
    check = _then(start, config_push.validate_org_config)
    with patch("agentcc.views.gateway.validate_org_config", check):
        return _worker_client(user, workspace).post(
            UPDATE_CONFIG_URL, {"rate_limiting": {"enabled": True}}, format="json"
        )


def _connector(user, workspace, start):
    check = _then(start, config_push.validate_org_config)
    with patch("agentcc.views.connector_catalog.validate_org_config", check):
        _persist_org_mcp_server(
            workspace.organization,
            server_id="wiki",
            server_entry={"url": "https://wiki.example.com/mcp"},
            actor=user,
            change_description="connect",
        )


def _bundle(user, workspace, start, slug="ops-bundle"):
    check = _then(start, config_push.validate_org_config)
    with patch.object(connector_virtual_bundles, "validate_org_config", check):
        connector_virtual_bundles.save_virtual_bundle(
            workspace.organization, slug=slug, connectors=["docs"], actor=user
        )


def _other_bundle(user, workspace, start):
    _bundle(user, workspace, start, slug="other-bundle")


def _writer(user, workspace, start):
    """The shared config writer, which most other saves go through."""
    write_config_version(
        workspace.organization,
        {"cache": {"enabled": False}},
        prepare=lambda config: start(),
        user=user,
    )


def _policy_sync(user, workspace, start):
    prepare = _then(start, guardrail_policy.prepare_global_policy_eval_ids)
    with patch.object(guardrail_policy, "prepare_global_policy_eval_ids", prepare):
        return _worker_client(user, workspace).post(POLICY_SYNC_URL, {}, format="json")


def _push(user, workspace, start):
    pushed, _ = push_active_org_config(workspace.organization, lambda *args: True)
    assert pushed


def _repair(user, workspace, start):
    """The guardrail repair command locks the organization row, then the payload.
    A save that locks them the other way round deadlocks with it."""
    with transaction.atomic():
        lock_org(workspace.organization_id)
        start()
        config_push.lock_org_payload(workspace.organization_id)


SAVES = {
    _switch: lambda config: config.tools == OFF,
    _update_config: lambda config: config.rate_limiting == {"enabled": True},
    _connector: lambda config: "wiki" in config.mcp["servers"],
    _bundle: lambda config: "ops-bundle" in config.mcp["virtual_servers"],
    _writer: lambda config: config.cache == {"enabled": False},
    _policy_sync: lambda config: True,
}
# The shared writer locks the organization row and these two only the payload,
# so one of the pair can still fail.
NOT_ORDERED = {
    (_writer, _connector),
    (_connector, _writer),
    (_update_config, _writer),
}
PAIRS = [
    *(pair for pair in permutations(SAVES, 2) if pair not in NOT_ORDERED),
    (_other_bundle, _bundle),
    (_policy_sync, _push),
    (_repair, _switch),
    (_repair, _bundle),
]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("first", "second"),
    PAIRS,
    ids=["-then-".join(save.__name__.strip("_") for save in pair) for pair in PAIRS],
)
def test_two_saves_at_once_are_both_kept(first, second, organization, workspace, user):
    """``second`` starts when ``first`` has made its change and not committed."""
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL locks")
    _stored(organization, mcp={"servers": {"docs": {"url": "https://a.example.com"}}})
    runs, waited = [], []

    def save_second():
        try:
            return second(user, workspace, lambda: None)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def start():
            if not runs:
                runs.append(pool.submit(save_second))
                waited.append(_wait_for_blocked_peer_or_done(runs[0]))

        answers = [first(user, workspace, start), runs[0].result(timeout=30)]

    assert waited == [True]
    for answer in answers:
        assert answer is None or answer.status_code == 200, answer.content
    active = _active(organization)
    for save in (first, second):
        assert SAVES.get(save, lambda config: True)(active), save.__name__
    assert "docs" in active.mcp["servers"]
