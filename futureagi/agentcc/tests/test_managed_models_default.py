"""Future AGI models on by default for a new organization (one key that just
works): its first org-config version turns them on where the deployment
offers them, and its first key or playground message gives it that version.
Existing organizations keep their setting, and nothing turns on where the
deployment does not offer them (agentcc/services/managed_models_default.py)."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.db import transaction

from accounts.models import Organization
from agentcc.models import AgentccOrgConfig
from agentcc.services import managed_models_default as default
from agentcc.services import org_config_service
from agentcc.services.gateway_client import GatewayClient, GatewayClientError
from agentcc.services.org_config_writer import MERGE, write_config_version

PROBE = "agentcc.services.managed_models_default.get_gateway_client"
PUSH = "agentcc.services.config_push.push_org_config"
KEYS = "/agentcc/api-keys/"
ORG_CONFIGS = "/agentcc/org-configs/"


def _offering_gateway():
    client = MagicMock()
    client.get_org_credits.return_value = {"balance_usd": 0, "markup_percent": 5}
    return client


def _refusing_gateway():
    client = MagicMock()
    client.get_org_credits.side_effect = GatewayClientError(
        "404 managed_models_disabled"
    )
    return client


def _active(org):
    return AgentccOrgConfig.no_workspace_objects.filter(
        organization=org, is_active=True, deleted=False
    ).first()


def _first_write(org):
    config, _ = write_config_version(
        org, {"cache": {"enabled": True}}, mode=MERGE, push=lambda config: True
    )
    return config


@pytest.fixture
def declared(monkeypatch):
    monkeypatch.setenv(default.SETTING, "true")


@pytest.fixture
def old_org(db):
    org = Organization.objects.create(name=f"Old org {uuid.uuid4().hex[:6]}")
    Organization.objects.filter(pk=org.pk).update(
        created_at=datetime(2026, 1, 15, tzinfo=UTC)
    )
    org.refresh_from_db()
    return org


@pytest.mark.integration
class TestFirstVersionDefault:
    def test_new_org_gets_future_agi_models_on(self, declared, organization):
        with patch(PROBE, return_value=_offering_gateway()):
            config = _first_write(organization)

        assert config.managed_models == {"enabled": True}

    def test_off_where_the_gateway_does_not_offer_them(self, declared, organization):
        with patch(PROBE, return_value=_refusing_gateway()):
            config = _first_write(organization)

        assert config.managed_models == {}

    def test_off_unless_the_deployment_declares_them(self, monkeypatch, organization):
        monkeypatch.delenv(default.SETTING, raising=False)
        client = _offering_gateway()
        with patch(PROBE, return_value=client):
            config = _first_write(organization)

        assert config.managed_models == {}
        client.get_org_credits.assert_not_called()

    def test_existing_org_keeps_its_setting(self, declared, organization):
        """An org that already has a version keeps its managed_models, off
        included, on every later write."""
        with patch(PROBE, return_value=_refusing_gateway()):
            assert _first_write(organization).managed_models == {}
        with patch(PROBE, return_value=_offering_gateway()):
            config = _first_write(organization)

        assert config.version == 2
        assert config.managed_models == {}

    def test_org_created_before_the_change_also_gets_future_agi_models_on(
        self, declared, old_org
    ):
        client = _offering_gateway()
        with patch(PROBE, return_value=client):
            config = _first_write(old_org)

        assert config.managed_models == {"enabled": True}
        client.get_org_credits.assert_called_once()

    def test_hosted_first_write_ignores_disable_patch(self, declared, organization):
        with patch(PROBE, return_value=_offering_gateway()):
            config, _ = write_config_version(
                organization,
                {"managed_models": {"enabled": False}},
                mode=MERGE,
                push=lambda config: True,
            )

        assert config.managed_models == {"enabled": True}


@pytest.fixture
def key_gateway():
    """The gateway client auth_bridge calls to create a key, mocked."""
    client = MagicMock()
    client.create_key.return_value = {
        "id": f"gw-{uuid.uuid4().hex[:8]}",
        "key": "pk-test-raw-key-value",  # a test value, not a credential
        "key_prefix": "pk-test",
    }
    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=client
    ) as factory:
        yield client
        factory.assert_called_once()
        client.create_key.assert_called_once()


@pytest.fixture
def multi_key_gateway():
    """Gateway client stub for tests that create more than one key."""
    client = MagicMock()
    client.create_key.side_effect = lambda **_kwargs: {
        "id": f"gw-{uuid.uuid4().hex[:8]}",
        "key": "pk-test-raw-key-value",  # a test value, not a credential
        "key_prefix": "pk-test",
    }
    with patch("agentcc.services.auth_bridge.get_gateway_client", return_value=client):
        yield client


@pytest.mark.integration
@pytest.mark.api
class TestFirstKey:
    def test_new_org_first_key_turns_future_agi_models_on(
        self, declared, auth_client, workspace, user, key_gateway
    ):
        org = user.organization
        with (
            patch(PROBE, return_value=_offering_gateway()),
            patch(PUSH, return_value=True) as push,
        ):
            response = auth_client.post(KEYS, {"name": "first-key"}, format="json")

        assert response.status_code in (200, 201), response.content
        config = _active(org)
        assert config is not None
        assert config.managed_models == {"enabled": True}
        push.assert_called_once()

    def test_no_version_written_where_not_offered(
        self, declared, auth_client, workspace, user, key_gateway
    ):
        with (
            patch(PROBE, return_value=_refusing_gateway()),
            patch(PUSH, return_value=True) as push,
        ):
            response = auth_client.post(KEYS, {"name": "first-key"}, format="json")

        assert response.status_code in (200, 201), response.content
        assert _active(user.organization) is None
        push.assert_not_called()

    def test_off_when_deployment_does_not_declare_them(
        self, monkeypatch, auth_client, workspace, user, key_gateway
    ):
        monkeypatch.delenv(default.SETTING, raising=False)
        client = _offering_gateway()
        with (
            patch(PROBE, return_value=client),
            patch(PUSH, return_value=True) as push,
        ):
            response = auth_client.post(KEYS, {"name": "first-key"}, format="json")

        assert response.status_code in (200, 201), response.content
        assert _active(user.organization) is None
        client.get_org_credits.assert_not_called()
        push.assert_not_called()

    def test_failed_probe_still_returns_key(
        self, declared, auth_client, workspace, user, key_gateway
    ):
        client = MagicMock()
        client.get_org_credits.side_effect = RuntimeError("gateway unreachable")
        with (
            patch(PROBE, return_value=client),
            patch(PUSH, return_value=True) as push,
        ):
            response = auth_client.post(KEYS, {"name": "first-key"}, format="json")

        assert response.status_code in (200, 201), response.content
        assert _active(user.organization) is None
        push.assert_not_called()

    def test_an_org_with_a_version_is_left_alone(
        self, declared, auth_client, workspace, user, key_gateway
    ):
        org = user.organization
        with patch(PROBE, return_value=_refusing_gateway()):
            write_config_version(
                org, {"cache": {"enabled": True}}, push=lambda config: True
            )
        with (
            patch(PROBE, return_value=_offering_gateway()),
            patch(PUSH, return_value=True),
        ):
            response = auth_client.post(KEYS, {"name": "second-key"}, format="json")

        assert response.status_code in (200, 201), response.content
        assert _active(org).managed_models == {}
        assert _active(org).version == 1


@pytest.mark.integration
class TestPlaygroundFirstUse:
    def test_playground_first_call_turns_future_agi_models_on_before_temp_key(
        self, declared, organization, user
    ):
        from agentcc.views.gateway import AgentccGatewayViewSet

        view = AgentccGatewayViewSet()
        request = SimpleNamespace(
            user=user,
            organization=organization,
            validated_data={"prompt": "Hello", "model": "gpt-4o-mini"},
        )
        seen_before_temp_key = []

        def fake_create_temp_key(_client, _org_id, *, user_id=None):
            cfg = _active(organization)
            seen_before_temp_key.append(cfg.managed_models if cfg else None)
            return "temp-key-id", "temp-api-key"

        gateway_client = _offering_gateway()
        with (
            patch(
                "agentcc.views.gateway.get_gateway_client", return_value=gateway_client
            ),
            patch(PROBE, return_value=gateway_client),
            patch(PUSH, return_value=True),
            patch.object(view, "_ensure_org_config_pushed", return_value=True),
            patch.object(
                view, "_create_playground_api_key", side_effect=fake_create_temp_key
            ),
        ):
            prepared, error = view._prepare_playground_call(request)

        assert error is None
        assert prepared is not None
        assert seen_before_temp_key == [{"enabled": True}]
        assert _active(organization).managed_models == {"enabled": True}


@pytest.mark.integration
class TestEveryFirstVersion:
    """An org's first version gets the default whichever writer creates it, so
    an earlier action cannot write a blank version and leave Future AGI models off."""

    def test_org_config_service_first_turns_future_agi_models_on(
        self, declared, organization
    ):
        with patch(PROBE, return_value=_offering_gateway()):
            config = org_config_service.get_or_create_org_config(organization)

        assert (config.version, config.managed_models) == (1, {"enabled": True})
        assert config.change_description == default.UNPUSHED_FIRST_CONFIG_DESCRIPTION
        assert "pending" not in config.change_description.lower()

    def test_org_config_service_first_then_first_key_keeps_them_on(
        self, declared, auth_client, workspace, user, multi_key_gateway
    ):
        org = user.organization
        with (
            patch(PROBE, return_value=_offering_gateway()),
            patch(PUSH, return_value=True) as push,
        ):
            org_config_service.get_or_create_org_config(org)
            response = auth_client.post(KEYS, {"name": "first-key"}, format="json")
            second = auth_client.post(KEYS, {"name": "second-key"}, format="json")

        assert response.status_code in (200, 201), response.content
        assert second.status_code in (200, 201), second.content
        active = _active(org)
        assert (active.version, active.managed_models) == (
            1,
            {"enabled": True},
        )
        assert active.change_description == default.FIRST_CONFIG_DESCRIPTION
        push.assert_called_once()

    def test_first_key_with_metadata_enforcement_pushes_once(
        self, declared, auth_client, workspace, user, multi_key_gateway
    ):
        org = user.organization
        with (
            patch(PROBE, return_value=_offering_gateway()),
            patch(PUSH, return_value=True) as push,
        ):
            first = auth_client.post(
                KEYS,
                {"name": "reject-key", "metadata_enforcement": "reject"},
                format="json",
            )
            second = auth_client.post(
                KEYS,
                {"name": "second-key", "metadata_enforcement": "reject"},
                format="json",
            )

        assert first.status_code in (200, 201), first.content
        assert second.status_code in (200, 201), second.content
        assert (_active(org).version, _active(org).managed_models) == (
            1,
            {"enabled": True},
        )
        push.assert_called_once()

    def test_first_key_with_metadata_enforcement_survives_gateway_push_failure(
        self, declared, auth_client, workspace, user, key_gateway
    ):
        org = user.organization
        with (
            patch(PROBE, return_value=_offering_gateway()),
            patch(PUSH, side_effect=RuntimeError("gateway push failed")) as push,
        ):
            response = auth_client.post(
                KEYS,
                {"name": "reject-key", "metadata_enforcement": "reject"},
                format="json",
            )

        assert response.status_code in (200, 201), response.content
        assert response.json().get("result", response.json()).get("key")
        assert (_active(org).version, _active(org).managed_models) == (
            1,
            {"enabled": True},
        )
        push.assert_called_once()

    def test_gateway_update_org_config_first_turns_future_agi_models_on(
        self, declared, organization, user
    ):
        from agentcc.views.gateway import AgentccGatewayViewSet

        with (
            patch(PROBE, return_value=_offering_gateway()),
            patch("agentcc.views.gateway.push_org_config", return_value=True),
        ):
            config, *_ = AgentccGatewayViewSet()._update_org_config(
                organization, lambda _cfg: None, user=user
            )

        assert (config.version, config.managed_models) == (1, {"enabled": True})

    def test_virtual_bundle_first_turns_future_agi_models_on(
        self, declared, organization, user
    ):
        from agentcc.services import connector_virtual_bundles as vb

        with (
            patch(PROBE, return_value=_offering_gateway()),
            patch.object(vb, "virtual_servers_enabled", return_value=True),
            patch.object(vb, "_normalize_members", return_value=[]),
            patch.object(vb, "push_org_config", return_value=True),
        ):
            vb.save_virtual_bundle(
                organization,
                slug="ops",
                connectors=["github"],
                require_approval_for_write=False,
                actor=user,
            )

        config = _active(organization)
        assert config is not None
        assert (config.version, config.managed_models) == (1, {"enabled": True})

    def test_managed_tool_settings_first_turns_future_agi_models_on(
        self, declared, organization, workspace, user
    ):
        from agentcc.services import managed_tool_usage

        with (
            patch(PROBE, return_value=_offering_gateway()),
            patch.object(managed_tool_usage, "push_org_config", return_value=True),
        ):
            config = managed_tool_usage.apply_settings_change(
                organization,
                workspace,
                {"enabled": True},
                actor=user,
            )

        assert (config.version, config.managed_models) == (1, {"enabled": True})

    def test_org_config_view_first_turns_future_agi_models_on(
        self, declared, auth_client, workspace, user
    ):
        org = user.organization
        with (
            patch(PROBE, return_value=_offering_gateway()),
            patch(PUSH, return_value=True),
        ):
            response = auth_client.post(
                ORG_CONFIGS,
                {"change_description": "initial config"},
                format="json",
            )

        assert response.status_code in (200, 201), response.content
        config = _active(org)
        assert config is not None
        assert (config.version, config.managed_models) == (1, {"enabled": True})

    def test_mcp_revisions_first_turns_future_agi_models_on(
        self, declared, organization, user
    ):
        from agentcc.services import mcp_revisions

        with (
            patch(PROBE, return_value=_offering_gateway()),
            transaction.atomic(),
        ):
            config = mcp_revisions._write_config_version_locked(
                organization,
                lambda _cfg: None,
                description="initial mcp revision",
                user=user,
            )

        assert (config.version, config.managed_models) == (1, {"enabled": True})

    def test_other_first_versions_stay_off_where_not_offered(
        self, declared, organization, old_org
    ):
        with patch(PROBE, return_value=_refusing_gateway()):
            assert (
                org_config_service.get_or_create_org_config(organization).managed_models
                == {}
            )
        client = _offering_gateway()
        with patch(PROBE, return_value=client):
            assert org_config_service.get_or_create_org_config(
                old_org
            ).managed_models == {"enabled": True}
        client.get_org_credits.assert_called_once()

    def test_other_first_versions_stay_off_unless_declared(
        self, monkeypatch, organization
    ):
        monkeypatch.delenv(default.SETTING, raising=False)
        client = _offering_gateway()
        with patch(PROBE, return_value=client):
            assert (
                org_config_service.get_or_create_org_config(organization).managed_models
                == {}
            )
        client.get_org_credits.assert_not_called()


def _gateway_answering(status, body):
    """The real gateway client, its HTTP answered as a gateway does: 404
    managed_models_disabled where its config marks no provider managed,
    200 with the org's credits where one is."""
    seen = []

    def answer(request):
        seen.append(request.url.path)
        return httpx.Response(status, json=body)

    real = httpx.Client

    def client(**kwargs):
        return real(transport=httpx.MockTransport(answer), **kwargs)

    gateway = GatewayClient(base_url="http://gateway.test", admin_token="t" * 64)
    return gateway, client, seen


@pytest.mark.integration
class TestDefaultFollowsTheGatewaysConfig:
    def _first_version(self, org, status, body):
        gateway, client, seen = _gateway_answering(status, body)
        with (
            patch(PROBE, return_value=gateway),
            patch("agentcc.services.gateway_client.httpx.Client", client),
        ):
            managed = default.initial_managed_models(org)
        return managed, seen

    def test_no_managed_provider_leaves_them_off(self, declared, organization):
        managed, seen = self._first_version(
            organization,
            404,
            {
                "error": {
                    "type": "not_found",
                    "code": "managed_models_disabled",
                    "message": "this gateway has no managed providers"
                    " (config.yaml providers with managed: true)",
                }
            },
        )

        assert managed == {}
        assert seen == [f"/-/orgs/{organization.id}/credits"]

    def test_a_managed_provider_turns_them_on(self, declared, organization):
        managed, seen = self._first_version(
            organization, 200, {"balance_usd": 0, "markup_percent": 5}
        )

        assert managed == {"enabled": True}
        assert seen == [f"/-/orgs/{organization.id}/credits"]
