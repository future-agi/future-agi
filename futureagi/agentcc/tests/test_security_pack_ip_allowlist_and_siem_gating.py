"""Unit tests for Security Pack gating on Gateway API Key IP Allowlist and SIEM Export."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.models import AgentccAPIKey, AgentccOrgConfig
from agentcc.services.ip_allowlist import adds_ip_entries
from agentcc.views.api_key import AgentccAPIKeyViewSet
from agentcc.views.siem import (
    SIEMConnectionTestView,
    SIEMDeliveryRetryView,
    SIEMDestinationDetailView,
    SIEMDestinationListView,
    SIEMDestinationRotateView,
)
from tfc.capabilities import service as cap_service
from tfc.capabilities.registry import OSS_LOCKED_FEATURES, PAID_FEATURES
from tfc.constants.levels import Level
from tfc.ee_gating import EEFeature, FeatureUnavailable
from tfc.licensing.types import DeploymentFlavor, DeploymentLocation


class _StubCloudPlanResolver:
    def __init__(self, allowed_features: set[str]):
        self.allowed_features = allowed_features

    def has_feature(self, org_id: str, feature_id: str) -> bool:
        return feature_id in self.allowed_features

    def get_upgrade_cta(self, org_id: str, feature_id: str) -> dict | None:
        return {"text": "Add Security Pack", "plan": "business"}


@pytest.fixture(autouse=True)
def _restore_the_deployment(monkeypatch):
    """Put back what ``_configure_cloud`` changes for the whole process."""
    for name in (
        "_license_resolver",
        "_cloud_plan_resolver",
        "_deployment_flavor",
        "_deployment_location",
        "_configured",
    ):
        monkeypatch.setattr(cap_service, name, getattr(cap_service, name))


def _configure_cloud(allowed_features: set[str]) -> None:
    cap_service.configure(
        flavor=DeploymentFlavor.CLOUD,
        location=DeploymentLocation.CLOUD,
        cloud_plan_resolver=_StubCloudPlanResolver(allowed_features),
    )


def _fake_admin_request(factory_call, *, org_id: uuid.UUID):
    user = SimpleNamespace(
        id=uuid.uuid4(),
        pk=uuid.uuid4(),
        is_authenticated=True,
        is_active=True,
        organization_id=org_id,
        get_membership_level=lambda _org: Level.OWNER,
        can_write_to_workspace=lambda _ws: True,
    )
    org = SimpleNamespace(id=org_id, pk=org_id, name="Test Org")
    ws = SimpleNamespace(id=uuid.uuid4(), pk=uuid.uuid4(), organization_id=org_id)
    req = factory_call
    force_authenticate(req, user=user)
    req.organization = org
    req.workspace = ws
    return req, org, user


class TestCapabilityRegistration:
    def test_ip_allowlist_and_siem_export_registered_for_cloud_gating(self):
        assert EEFeature.IP_ALLOWLIST.value in PAID_FEATURES
        assert EEFeature.SIEM_EXPORT.value in PAID_FEATURES
        # Off-cloud / self-hosted remains unaffected (matches SAML SSO contract)
        assert EEFeature.IP_ALLOWLIST.value not in OSS_LOCKED_FEATURES
        assert EEFeature.SIEM_EXPORT.value not in OSS_LOCKED_FEATURES

    def test_upgrade_cta_targets_security_pack(self):
        from ee.usage.services.entitlements import _find_upgrade_cta

        for feat in (
            "has_ip_allowlist",
            "ip_allowlist",
            "has_siem_export",
            "siem_export",
        ):
            cta = _find_upgrade_cta(str(uuid.uuid4()), feat)
            assert cta is not None
            assert cta.text == "Add Security Pack"
            assert cta.plan == "business"


class TestAPIKeyIPAllowlistSecurityPackGate:
    def test_create_with_allowed_ips_denied_402_without_security_pack(self):
        _configure_cloud(set())
        org_id = uuid.uuid4()
        rf = APIRequestFactory()
        req, _org, _user = _fake_admin_request(
            rf.post(
                "/agentcc/api-keys/",
                {"name": "free-ip-key", "allowed_ips": ["203.0.113.10/32"]},
                format="json",
            ),
            org_id=org_id,
        )
        view = AgentccAPIKeyViewSet.as_view({"post": "create"})
        with (
            patch("agentcc.views.api_key.active_workspace", return_value=req.workspace),
            patch("agentcc.views.api_key.key_name_budget_conflict", return_value=None),
            patch("agentcc.views.api_key.owner_budget_refusal", return_value=None),
            patch("agentcc.views.api_key.is_gateway_admin", return_value=True),
            patch(
                "agentcc.views.api_key.CanManageGatewayAPIKeys.has_permission",
                return_value=True,
            ),
            patch("agentcc.views.api_key.auth_bridge.provision_key") as mock_prov,
        ):
            resp = view(req)
        assert resp.status_code == 402
        mock_prov.assert_not_called()

    def test_create_without_allowed_ips_succeeds_without_security_pack(self):
        _configure_cloud(set())
        org_id = uuid.uuid4()
        rf = APIRequestFactory()
        req, org, user = _fake_admin_request(
            rf.post("/agentcc/api-keys/", {"name": "plain-free-key"}, format="json"),
            org_id=org_id,
        )
        fake_key = MagicMock(
            id=uuid.uuid4(),
            gateway_key_id="gw_1",
            name="plain-free-key",
            key_prefix="sk-test",
            metadata={},
        )
        view = AgentccAPIKeyViewSet.as_view({"post": "create"})
        with (
            patch("agentcc.views.api_key.active_workspace", return_value=req.workspace),
            patch("agentcc.views.api_key.key_name_budget_conflict", return_value=None),
            patch("agentcc.views.api_key.owner_budget_refusal", return_value=None),
            patch("agentcc.views.api_key.is_gateway_admin", return_value=True),
            patch(
                "agentcc.views.api_key.CanManageGatewayAPIKeys.has_permission",
                return_value=True,
            ),
            patch("agentcc.views.api_key.restored_workspace_context"),
            patch(
                "agentcc.views.api_key.auth_bridge.provision_key",
                return_value=(fake_key, "sk-raw"),
            ) as mock_prov,
            patch("agentcc.views.api_key.AgentccAPIKeySerializer") as mock_ser,
            patch("tfc.utils.audit.log_audit"),
        ):
            mock_ser.return_value.data = {
                "id": str(fake_key.id),
                "name": "plain-free-key",
            }
            resp = view(req)
        assert resp.status_code == 201
        mock_prov.assert_called_once()

    def test_create_with_allowed_ips_succeeds_with_security_pack(self):
        _configure_cloud({"ip_allowlist"})
        org_id = uuid.uuid4()
        rf = APIRequestFactory()
        req, _org, _user = _fake_admin_request(
            rf.post(
                "/agentcc/api-keys/",
                {"name": "entitled-ip-key", "allowed_ips": ["203.0.113.10/32"]},
                format="json",
            ),
            org_id=org_id,
        )
        fake_key = MagicMock(
            id=uuid.uuid4(),
            gateway_key_id="gw_2",
            name="entitled-ip-key",
            key_prefix="sk-test",
            metadata={},
        )
        view = AgentccAPIKeyViewSet.as_view({"post": "create"})
        with (
            patch("agentcc.views.api_key.active_workspace", return_value=req.workspace),
            patch("agentcc.views.api_key.key_name_budget_conflict", return_value=None),
            patch("agentcc.views.api_key.owner_budget_refusal", return_value=None),
            patch("agentcc.views.api_key.is_gateway_admin", return_value=True),
            patch(
                "agentcc.views.api_key.CanManageGatewayAPIKeys.has_permission",
                return_value=True,
            ),
            patch("agentcc.views.api_key.restored_workspace_context"),
            patch(
                "agentcc.views.api_key.auth_bridge.provision_key",
                return_value=(fake_key, "sk-raw"),
            ) as mock_prov,
            patch("agentcc.views.api_key.AgentccAPIKeySerializer") as mock_ser,
            patch("tfc.utils.audit.log_audit"),
        ):
            mock_ser.return_value.data = {
                "id": str(fake_key.id),
                "allowed_ips": ["203.0.113.10/32"],
            }
            resp = view(req)
        assert resp.status_code == 201
        mock_prov.assert_called_once()

    def test_patch_adding_allowed_ips_denied_402_but_clearing_allowed(self):
        _configure_cloud(set())
        org_id = uuid.uuid4()
        rf = APIRequestFactory()
        fake_key = SimpleNamespace(
            id=uuid.uuid4(),
            status="active",
            name="existing-key",
            owner="",
            key_prefix="sk-test",
            gateway_key_id="gw_3",
            organization=SimpleNamespace(id=org_id),
            metadata={"auth_allowed_ips": ["198.51.100.1/32"]},
        )

        # Adding/changing allowed_ips without Security Pack -> 402
        req_add, _org, _user = _fake_admin_request(
            rf.patch(
                f"/agentcc/api-keys/{fake_key.id}/",
                {"allowed_ips": ["203.0.113.5/32"]},
                format="json",
            ),
            org_id=org_id,
        )
        view = AgentccAPIKeyViewSet.as_view({"patch": "partial_update"})
        with (
            patch.object(AgentccAPIKeyViewSet, "get_object", return_value=fake_key),
            patch.object(AgentccAPIKeyViewSet, "_refuse_key_change", return_value=None),
            patch(
                "agentcc.views.api_key.CanManageGatewayAPIKeys.has_permission",
                return_value=True,
            ),
            patch("agentcc.views.api_key.auth_bridge.update_key") as mock_upd,
        ):
            resp = view(req_add, pk=str(fake_key.id))
        assert resp.status_code == 402
        mock_upd.assert_not_called()

        # Clearing allowed_ips to [] after detaching Security Pack -> 200
        req_clear, _org, _user = _fake_admin_request(
            rf.patch(
                f"/agentcc/api-keys/{fake_key.id}/",
                {"allowed_ips": []},
                format="json",
            ),
            org_id=org_id,
        )
        with (
            patch.object(AgentccAPIKeyViewSet, "get_object", return_value=fake_key),
            patch.object(AgentccAPIKeyViewSet, "_refuse_key_change", return_value=None),
            patch(
                "agentcc.views.api_key.CanManageGatewayAPIKeys.has_permission",
                return_value=True,
            ),
            patch(
                "agentcc.views.api_key.auth_bridge.update_key", return_value=fake_key
            ) as mock_upd,
            patch("agentcc.views.api_key.AgentccAPIKeySerializer") as mock_ser,
            patch("tfc.utils.audit.log_audit"),
        ):
            mock_ser.return_value.data = {"id": str(fake_key.id), "allowed_ips": []}
            resp = view(req_clear, pk=str(fake_key.id))
        assert resp.status_code == 200
        mock_upd.assert_called_once()


class TestSIEMExportSecurityPackGate:
    def test_siem_create_denied_402_without_security_pack_and_allowed_with_pack(self):
        org_id = uuid.uuid4()
        rf = APIRequestFactory()
        payload = {
            "name": "Splunk Prod",
            "kind": "webhook",
            "url": "https://siem.example.com/hook",
            "streams": ["audit_events"],
        }

        _configure_cloud(set())
        req_denied, _org, _user = _fake_admin_request(
            rf.post("/agentcc/siem/destinations/", payload, format="json"),
            org_id=org_id,
        )
        with (
            patch("agentcc.views.siem.export_enabled", return_value=True),
            patch("agentcc.views.siem.is_gateway_admin", return_value=True),
            patch("agentcc.views.siem.service.create") as mock_create,
        ):
            resp = SIEMDestinationListView.as_view()(req_denied)
        assert resp.status_code == 402
        mock_create.assert_not_called()

        _configure_cloud({"siem_export"})
        req_ok, _org, _user = _fake_admin_request(
            rf.post("/agentcc/siem/destinations/", payload, format="json"),
            org_id=org_id,
        )
        fake_dest = SimpleNamespace(
            id=uuid.uuid4(),
            name="Splunk Prod",
            kind="webhook",
            url="https://siem.example.com/hook",
            streams=["audit_events"],
            enabled=True,
            auth_header="",
            encrypted_secret="enc",
            secret_hint="...1234",
            created_at=None,
            updated_at=None,
            last_delivered_at=None,
            last_failed_at=None,
        )
        with (
            patch("agentcc.views.siem.export_enabled", return_value=True),
            patch("agentcc.views.siem.is_gateway_admin", return_value=True),
            patch(
                "agentcc.views.siem.service.create",
                return_value=(fake_dest, "whsec_test"),
            ) as mock_create,
        ):
            resp = SIEMDestinationListView.as_view()(req_ok)
        assert resp.status_code == 201
        mock_create.assert_called_once()

    def test_siem_patch_enable_denied_402_but_pure_disable_allowed(self):
        _configure_cloud(set())
        org_id = uuid.uuid4()
        dest_id = uuid.uuid4()
        rf = APIRequestFactory()
        fake_dest = MagicMock(
            id=dest_id,
            organization=SimpleNamespace(id=org_id),
            name="Dest",
            kind="webhook",
            url="https://siem.example.com/hook",
            streams=["audit_events"],
            enabled=False,
            auth_header="",
            encrypted_secret="",
            secret_hint="",
            created_at=None,
            updated_at=None,
            last_delivered_at=None,
            last_failed_at=None,
        )

        # Re-enabling without Security Pack -> 402
        req_enable, _org, _user = _fake_admin_request(
            rf.patch(
                f"/agentcc/siem/destinations/{dest_id}/",
                {"enabled": True},
                format="json",
            ),
            org_id=org_id,
        )
        with (
            patch("agentcc.views.siem.export_enabled", return_value=True),
            patch("agentcc.views.siem.is_gateway_admin", return_value=True),
            patch.object(
                SIEMDestinationDetailView, "_destination", return_value=fake_dest
            ),
            patch("agentcc.views.siem.service.update") as mock_upd,
        ):
            resp = SIEMDestinationDetailView.as_view()(req_enable, pk=dest_id)
        assert resp.status_code == 402
        mock_upd.assert_not_called()

        # Pure disable without Security Pack -> 200
        req_disable, _org, _user = _fake_admin_request(
            rf.patch(
                f"/agentcc/siem/destinations/{dest_id}/",
                {"enabled": False},
                format="json",
            ),
            org_id=org_id,
        )
        with (
            patch("agentcc.views.siem.export_enabled", return_value=True),
            patch("agentcc.views.siem.is_gateway_admin", return_value=True),
            patch.object(
                SIEMDestinationDetailView, "_destination", return_value=fake_dest
            ),
            patch("agentcc.views.siem.service.update") as mock_upd,
            patch("agentcc.views.siem._counts", return_value={}),
        ):
            resp = SIEMDestinationDetailView.as_view()(req_disable, pk=dest_id)
        assert resp.status_code == 200
        mock_upd.assert_called_once()

    def test_siem_test_connection_rotate_and_retry_denied_402_without_security_pack(
        self,
    ):
        _configure_cloud(set())
        org_id = uuid.uuid4()
        pk = uuid.uuid4()
        rf = APIRequestFactory()

        req_test, _org, _user = _fake_admin_request(
            rf.post(
                "/agentcc/siem/destinations/test-connection/",
                {
                    "url": "https://splunk.example.com:8088/services/collector/event",
                    "token": "hec-test-token",
                },
                format="json",
            ),
            org_id=org_id,
        )
        with (
            patch("agentcc.views.siem.export_enabled", return_value=True),
            patch(
                "agentcc.views.siem.IsOrgGatewayAdmin.has_permission", return_value=True
            ),
            patch("agentcc.views.siem.test_connection") as mock_tc,
        ):
            resp = SIEMConnectionTestView.as_view()(req_test)
        assert resp.status_code == 402
        mock_tc.assert_not_called()

        req_rot, _org, _user = _fake_admin_request(
            rf.post(
                f"/agentcc/siem/destinations/{pk}/rotate-secret/", {}, format="json"
            ),
            org_id=org_id,
        )
        with (
            patch("agentcc.views.siem.export_enabled", return_value=True),
            patch("agentcc.views.siem.is_gateway_admin", return_value=True),
        ):
            resp = SIEMDestinationRotateView.as_view()(req_rot, pk=pk)
        assert resp.status_code == 402

        req_retry, _org, _user = _fake_admin_request(
            rf.post(f"/agentcc/siem/deliveries/{pk}/retry/", {}, format="json"),
            org_id=org_id,
        )
        with (
            patch("agentcc.views.siem.export_enabled", return_value=True),
            patch("agentcc.views.siem.is_gateway_admin", return_value=True),
        ):
            resp = SIEMDeliveryRetryView.as_view()(req_retry, pk=pk)
        assert resp.status_code == 402


class TestOrgWideIpAclSecurityPackGating:
    """Org-wide gateway ip_acl must require EEFeature.IP_ALLOWLIST on Cloud."""

    def test_require_licence_gates_ip_acl_turn_on_and_edit_but_allows_disable(self):
        from agentcc.services.config_licence import require_licence_to_turn_on

        org_id = uuid.uuid4()
        _configure_cloud(set())

        stored_off = AgentccOrgConfig(
            organization_id=org_id, ip_acl={"enabled": False, "allow": []}
        )
        cfg_on = AgentccOrgConfig(
            organization_id=org_id,
            ip_acl={"enabled": True, "allow": ["203.0.113.0/24"]},
        )

        # Turning on without Security Pack -> FeatureUnavailable (402)
        try:
            require_licence_to_turn_on(stored_off, cfg_on)
            raise AssertionError("expected FeatureUnavailable")
        except FeatureUnavailable as exc:
            assert exc.status_code == 402
            assert exc.feature == EEFeature.IP_ALLOWLIST.value

        # Editing an already-enabled ip_acl without Security Pack -> 402
        cfg_edited = AgentccOrgConfig(
            organization_id=org_id,
            ip_acl={
                "enabled": True,
                "allow": ["203.0.113.0/24", "198.51.100.0/24"],
            },
        )
        try:
            require_licence_to_turn_on(cfg_on, cfg_edited)
            raise AssertionError("expected FeatureUnavailable on ip_acl edit")
        except FeatureUnavailable as exc:
            assert exc.status_code == 402
            assert exc.feature == EEFeature.IP_ALLOWLIST.value

        # Leaving ip_acl unchanged while saving another section -> allowed
        cfg_same = AgentccOrgConfig(
            organization_id=org_id,
            ip_acl={"enabled": True, "allow": ["203.0.113.0/24"]},
        )
        require_licence_to_turn_on(cfg_on, cfg_same)

        # Turning ip_acl off without Security Pack -> allowed for cleanup
        require_licence_to_turn_on(cfg_on, stored_off)

        # With Security Pack enabled -> turning on & editing allowed
        _configure_cloud({EEFeature.IP_ALLOWLIST.value})
        require_licence_to_turn_on(stored_off, cfg_on)
        require_licence_to_turn_on(cfg_on, cfg_edited)

    def test_gateway_update_config_ip_acl_returns_402_without_security_pack(self):
        from agentcc.services.config_licence import require_licence_to_turn_on
        from agentcc.views.gateway import AgentccGatewayViewSet

        _configure_cloud(set())
        org_id = uuid.uuid4()
        rf = APIRequestFactory()
        req, org, _user = _fake_admin_request(
            rf.post(
                "/agentcc/gateways/default/update-config/",
                {"ip_acl": {"enabled": True, "allow": ["203.0.113.0/24"]}},
                format="json",
            ),
            org_id=org_id,
        )

        active = AgentccOrgConfig(
            organization_id=org_id, ip_acl={"enabled": False, "allow": []}
        )

        def _fake_update_org_config(org_arg, updater_fn, **kwargs):
            candidate = AgentccOrgConfig(
                organization_id=org_id, ip_acl={"enabled": False, "allow": []}
            )
            updater_fn(candidate)
            require_licence_to_turn_on(active, candidate)
            return candidate, True

        view = AgentccGatewayViewSet.as_view({"post": "update_config"})
        with (
            patch(
                "agentcc.views.gateway.IsOrgGatewayAdmin.has_permission",
                return_value=True,
            ),
            patch.object(AgentccGatewayViewSet, "_current_org", return_value=org),
            patch.object(
                AgentccGatewayViewSet,
                "_update_org_config",
                side_effect=_fake_update_org_config,
            ),
        ):
            resp = view(req, pk="default")
        assert resp.status_code == 402

        # With Security Pack -> 200
        _configure_cloud({EEFeature.IP_ALLOWLIST.value})
        req_ok, org_ok, _user_ok = _fake_admin_request(
            rf.post(
                "/agentcc/gateways/default/update-config/",
                {"ip_acl": {"enabled": True, "allow": ["203.0.113.0/24"]}},
                format="json",
            ),
            org_id=org_id,
        )
        with (
            patch(
                "agentcc.views.gateway.IsOrgGatewayAdmin.has_permission",
                return_value=True,
            ),
            patch.object(AgentccGatewayViewSet, "_current_org", return_value=org_ok),
            patch.object(
                AgentccGatewayViewSet,
                "_update_org_config",
                side_effect=_fake_update_org_config,
            ),
            patch("agentcc.views.gateway.older_gateway_note", return_value={}),
        ):
            resp_ok = view(req_ok, pk="default")
        assert resp_ok.status_code == 200


OFFICE = "203.0.113.0/24"
BAD = "198.51.100.7"
NEW = "192.0.2.0/24"


@pytest.mark.parametrize(
    ("entries", "stored", "adds"),
    [
        ([OFFICE, BAD], [OFFICE, BAD], False),
        ([BAD, OFFICE], [OFFICE, BAD], False),
        ([OFFICE], [OFFICE, BAD], False),
        ([], [OFFICE], False),
        (None, [OFFICE], False),
        # Other spellings of a saved entry.
        ([" 198.51.100.7/32 ", "203.0.113.9/24"], [OFFICE, BAD], False),
        (["2001:DB8:0::/32"], ["2001:db8::/32"], False),
        ([NEW], [OFFICE], True),
        ([OFFICE, NEW], [OFFICE], True),
        ([OFFICE], [], True),
        ([OFFICE], None, True),
        # One entry off and one on is still a new entry.
        ([NEW], [OFFICE, BAD], True),
        # Neither a wider range nor one inside a saved range is a saved entry.
        (["203.0.0.0/16"], [OFFICE], True),
        (["203.0.113.8/32"], [OFFICE], True),
        (["not-an-ip"], [OFFICE], True),
    ],
)
def test_adds_ip_entries(entries, stored, adds):
    assert adds_ip_entries(entries, stored) is adds


@pytest.fixture
def cloud_without_the_pack():
    _configure_cloud(set())


@pytest.fixture
def key_gateway():
    client = MagicMock()
    client.create_key.return_value = {
        "id": "gw-ip-new",
        "key": "sk-agentcc-replacement-secret",
        "key_prefix": "sk-agentcc-re",
    }
    with patch("agentcc.services.auth_bridge.get_gateway_client", return_value=client):
        yield client


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestExistingKeyListWithoutTheSecurityPack:
    """An organization with a list from before, through the real key API."""

    @pytest.fixture
    def key(self, organization, user, cloud_without_the_pack):
        return AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-ip-old",
            name="limited",
            organization=organization,
            user=user,
            metadata={"auth_allowed_ips": [OFFICE, BAD]},
        )

    @staticmethod
    def _stored(key):
        key.refresh_from_db()
        return key.metadata.get("auth_allowed_ips", [])

    def _replace(self, client, key, **settings):
        return client.post(
            "/agentcc/api-keys/",
            {
                "name": key.name,
                "rotates_key_id": str(key.id),
                "revoke_rotated_key": True,
                **settings,
            },
            format="json",
        )

    @pytest.mark.parametrize("left", [[OFFICE], [BAD], [BAD, OFFICE], []])
    def test_entries_can_be_removed(self, auth_client, key, key_gateway, left):
        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/", {"allowed_ips": left}, format="json"
        )

        assert response.status_code == 200, response.json()
        assert self._stored(key) == left
        assert key_gateway.update_key.call_args.kwargs["allowed_ips"] == left

    @pytest.mark.parametrize("asked", [[OFFICE, BAD, NEW], [OFFICE, NEW], [NEW]])
    def test_a_new_entry_needs_the_pack(self, auth_client, key, key_gateway, asked):
        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/", {"allowed_ips": asked}, format="json"
        )

        assert response.status_code == 402, response.json()
        assert self._stored(key) == [OFFICE, BAD]
        key_gateway.update_key.assert_not_called()

    @pytest.mark.parametrize(
        ("settings", "kept"),
        [
            ({}, [OFFICE, BAD]),
            ({"allowed_ips": [OFFICE, BAD]}, [OFFICE, BAD]),
            ({"allowed_ips": [OFFICE]}, [OFFICE]),
            ({"allowed_ips": []}, []),
        ],
        ids=["copied", "same", "fewer", "none"],
    )
    def test_a_leaked_key_can_be_replaced(
        self, auth_client, key, key_gateway, settings, kept
    ):
        response = self._replace(auth_client, key, **settings)

        assert response.status_code == 201, response.json()
        assert response.json()["result"]["allowed_ips"] == kept
        assert (
            key_gateway.create_key.call_args.kwargs.get("allowed_ips") or []
        ) == kept
        key.refresh_from_db()
        assert key.status == AgentccAPIKey.REVOKED

    def test_a_replacement_with_a_new_entry_needs_the_pack(
        self, auth_client, key, key_gateway
    ):
        response = self._replace(auth_client, key, allowed_ips=[OFFICE, NEW])

        assert response.status_code == 402, response.json()
        key_gateway.create_key.assert_not_called()
        key.refresh_from_db()
        assert key.status == AgentccAPIKey.ACTIVE

    def test_a_key_that_replaces_none_needs_the_pack(
        self, auth_client, key, key_gateway
    ):
        # The same list as another key of the organization does not help.
        response = auth_client.post(
            "/agentcc/api-keys/",
            {"name": "brand-new", "allowed_ips": [OFFICE]},
            format="json",
        )

        assert response.status_code == 402, response.json()
        key_gateway.create_key.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestExistingOrgListWithoutTheSecurityPack:
    """The organization-wide list, through every route that makes one active."""

    SAVED = {"enabled": True, "allow": [OFFICE, BAD], "deny": [NEW]}

    @pytest.fixture(autouse=True)
    def _saved(self, organization, cloud_without_the_pack):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True, ip_acl=self.SAVED
        )
        with (
            patch("agentcc.services.config_push.push_org_config", return_value=True),
            patch("agentcc.views.gateway.push_org_config", return_value=True),
        ):
            yield

    @staticmethod
    def _active(organization):
        return AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )

    @pytest.fixture(params=["save", "update-config", "activate"])
    def put(self, request, auth_client, organization):
        def put(ip_acl):
            if request.param == "save":
                return auth_client.post(
                    "/agentcc/org-configs/", {"ip_acl": ip_acl}, format="json"
                )
            if request.param == "update-config":
                return auth_client.post(
                    "/agentcc/gateways/default/update-config/",
                    {"ip_acl": ip_acl},
                    format="json",
                )
            older = AgentccOrgConfig.no_workspace_objects.create(
                organization=organization, version=2, is_active=False, ip_acl=ip_acl
            )
            return auth_client.post(
                f"/agentcc/org-configs/{older.id}/activate/", {}, format="json"
            )

        return put

    @pytest.mark.parametrize(
        "change",
        [
            {"allow": [OFFICE]},
            {"deny": []},
            {"allow": [BAD, OFFICE]},
            {"enabled": False},
        ],
        ids=["allow-entry-off", "deny-entry-off", "reordered", "list-off"],
    )
    def test_the_list_can_shrink(self, put, organization, change):
        wanted = {**self.SAVED, **change}

        response = put(wanted)

        assert response.status_code == 200, response.json()
        assert self._active(organization).ip_acl == wanted

    @pytest.mark.parametrize(
        "change",
        [
            {"allow": [OFFICE, BAD, "192.0.2.9"]},
            {"allow": ["192.0.2.9"]},
            {"deny": [NEW, "192.0.2.9"]},
            # From one list to the other is a new entry there.
            {"allow": [OFFICE, NEW], "deny": []},
        ],
        ids=["allow-added", "allow-swapped", "deny-added", "moved"],
    )
    def test_a_new_entry_needs_the_pack(self, put, organization, change):
        response = put({**self.SAVED, **change})

        assert response.status_code == 402, response.json()
        assert self._active(organization).ip_acl == self.SAVED

    def test_turning_the_saved_list_on_needs_the_pack(self, put, organization):
        off = {**self.SAVED, "enabled": False}
        AgentccOrgConfig.no_workspace_objects.filter(organization=organization).update(
            ip_acl=off
        )

        response = put(self.SAVED)

        assert response.status_code == 402, response.json()
        assert self._active(organization).ip_acl == off
