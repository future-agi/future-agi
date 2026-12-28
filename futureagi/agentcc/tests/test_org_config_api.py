"""Coverage for the /agentcc/org-configs/ ViewSet endpoints."""

from datetime import datetime
from unittest.mock import patch

import pytest
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models.audit_log import AuditLog
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models.org_config import AgentccOrgConfig
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


@pytest.fixture
def secondary_org_context(user):
    org_b = Organization.objects.create(name="OrgConfig Peer Org")
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org_b,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    workspace_b = Workspace.objects.create(
        name="OrgConfig Peer Workspace",
        organization=org_b,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.objects.create(
        workspace=workspace_b,
        user=user,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        organization_membership=membership,
        is_active=True,
    )
    return org_b, workspace_b


@pytest.fixture
def secondary_org_client(user, secondary_org_context):
    _, workspace_b = secondary_org_context
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace_b)
    yield client
    client.stop_workspace_injection()


def _make_config(organization, version=1, is_active=True, **overrides):
    defaults = {
        "organization": organization,
        "version": version,
        "is_active": is_active,
    }
    defaults.update(overrides)
    return AgentccOrgConfig.no_workspace_objects.create(**defaults)


@pytest.mark.integration
@pytest.mark.api
class TestOrgConfigList:
    def test_list_returns_versions_for_active_org(self, auth_client, user):
        _make_config(user.organization, version=1, is_active=False)
        _make_config(user.organization, version=2, is_active=True)

        response = auth_client.get("/agentcc/org-configs/")
        assert response.status_code == 200
        result = response.json()["result"]
        # Both versions should be returned; the ViewSet orders by -version.
        versions = [row["version"] for row in result]
        assert versions == sorted(versions, reverse=True)
        assert 1 in versions and 2 in versions

    def test_list_unauthenticated(self, api_client):
        response = api_client.get("/agentcc/org-configs/")
        assert response.status_code in (401, 403)

    def test_list_isolates_per_org(
        self, user, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        _make_config(user.organization, version=1)
        _make_config(org_b, version=1)

        response = secondary_org_client.get("/agentcc/org-configs/")
        assert response.status_code == 200
        result = response.json()["result"]
        assert len(result) == 1
        assert result[0]["organization"] == str(org_b.id)


@pytest.mark.integration
@pytest.mark.api
@patch(
    "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
    return_value=True,
)
class TestOrgConfigHistory:
    """The list says who saved a version and who put an older one back into use."""

    def _list(self, client):
        response = client.get("/agentcc/org-configs/")
        assert response.status_code == 200, response.json()
        return {row["version"]: row for row in response.json()["result"]}

    def test_a_version_names_the_person_who_saved_it(
        self, mock_push, auth_client, user
    ):
        _make_config(user.organization, version=1, is_active=False)
        response = auth_client.post(
            "/agentcc/org-configs/", {"cache": {"enabled": True}}, format="json"
        )
        assert response.status_code == 200, response.json()

        rows = self._list(auth_client)
        assert rows[2]["created_by_name"] == (user.name or user.email)
        assert rows[2]["last_activation"] is None
        # Saved by no person, as a migration or a setup step does.
        assert rows[1]["created_by_name"] is None

    def test_going_back_leaves_who_when_and_from_which_version(
        self, mock_push, auth_client, user
    ):
        first = _make_config(user.organization, version=1, is_active=False)
        second = _make_config(user.organization, version=2, is_active=True)

        for version in (first, second, first):
            started = timezone.now()
            response = auth_client.post(f"/agentcc/org-configs/{version.id}/activate/")
            assert response.status_code == 200, response.json()

        rows = self._list(auth_client)
        # The last of the two times that version 1 was put back.
        activation = rows[1]["last_activation"]
        assert datetime.fromisoformat(activation.pop("at")) >= started
        assert activation == {"by": user.name or user.email, "from_version": 2}
        assert rows[2]["last_activation"]["from_version"] == 1
        # Every one of them stays in the audit log.
        entries = AuditLog.objects.filter(
            organization=user.organization, action="gateway_settings.activated"
        ).order_by("created_at")
        assert [e.changes["version"] for e in entries] == [
            {"old": 2, "new": 1},
            {"old": 1, "new": 2},
            {"old": 2, "new": 1},
        ]
        assert {e.actor_id for e in entries} == {user.id}

    def test_a_guardrail_policy_names_who_changed_the_version_in_use(
        self, mock_push, auth_client, user
    ):
        _make_config(user.organization, version=1, is_active=True)
        policy = {
            "name": "No keys",
            "scope": "global",
            "mode": "enforce",
            "checks": [
                {"name": "secret-detection", "enabled": True, "action": "block"}
            ],
        }
        started = timezone.now()
        created = auth_client.post(
            "/agentcc/guardrail-policies/", policy, format="json"
        )
        assert created.status_code == 200, created.json()

        change = self._list(auth_client)[1]["last_guardrail_change"]
        assert datetime.fromisoformat(change["at"]) >= started
        assert change["by"] == (user.name or user.email)

        # A sync that finds nothing new leaves no second entry; taking it away does.
        entries = AuditLog.objects.filter(
            organization=user.organization,
            action="gateway_settings.guardrails_changed",
        )
        synced = auth_client.post("/agentcc/guardrail-policies/sync/")
        assert synced.status_code == 200, synced.json()
        assert entries.count() == 1
        gone = auth_client.delete(
            f"/agentcc/guardrail-policies/{created.json()['result']['id']}/"
        )
        assert gone.status_code == 200, gone.json()
        assert entries.count() == 2
        assert {entry.actor_id for entry in entries} == {user.id}

    def test_a_routing_policy_names_who_saved_its_version(
        self, mock_push, auth_client, user
    ):
        _make_config(user.organization, version=1, is_active=True)
        response = auth_client.post(
            "/agentcc/routing-policies/",
            {"name": "Cheapest", "config": {"strategy": "least-latency"}},
            format="json",
        )
        assert response.status_code == 200, response.json()
        response = auth_client.post("/agentcc/routing-policies/sync/")
        assert response.status_code == 200, response.json()
        rows = self._list(auth_client)
        assert [rows[version]["created_by_name"] for version in (2, 3)] == [
            user.name or user.email
        ] * 2

    def test_what_changes_nothing_leaves_no_entry(self, mock_push, auth_client, user):
        active = _make_config(user.organization, version=1, is_active=True)
        response = auth_client.post(f"/agentcc/org-configs/{active.id}/activate/")
        assert response.status_code == 200, response.json()
        assert self._list(auth_client)[1]["last_activation"] is None

    def test_a_version_that_somebody_else_just_put_back_gets_no_second_entry(
        self, mock_push, auth_client, user
    ):
        older = _make_config(user.organization, version=1, is_active=False)
        newer = _make_config(user.organization, version=2, is_active=True)

        def somebody_else(*args, **kwargs):
            # After this request read the version, before it takes the lock.
            versions = AgentccOrgConfig.no_workspace_objects
            versions.filter(pk=newer.pk).update(is_active=False)
            versions.filter(pk=older.pk).update(is_active=True)

        with patch(
            "agentcc.views.org_config.validate_inline_key_policies", somebody_else
        ):
            response = auth_client.post(f"/agentcc/org-configs/{older.id}/activate/")
        assert response.status_code == 200, response.json()
        assert response.json()["result"]["is_active"] is True
        assert self._list(auth_client)[1]["last_activation"] is None

    def test_without_its_entry_a_version_is_not_put_back(
        self, mock_push, auth_client, user
    ):
        older = _make_config(user.organization, version=1, is_active=False)
        newer = _make_config(user.organization, version=2, is_active=True)
        with patch(
            "agentcc.services.org_config_history.AuditLog.objects.create",
            side_effect=DatabaseError,
        ):
            response = auth_client.post(f"/agentcc/org-configs/{older.id}/activate/")
        assert response.status_code == 400, response.json()
        mock_push.assert_not_called()
        newer.refresh_from_db()
        assert newer.is_active is True

    @pytest.mark.parametrize("name", ["Ana", ""])
    def test_only_owners_and_admins_read_who_it_was(
        self, mock_push, auth_client, user, workspace, name
    ):
        User.objects.filter(pk=user.pk).update(name=name)
        older = _make_config(
            user.organization, version=1, is_active=False, created_by=user
        )
        _make_config(user.organization, version=2, is_active=True)
        auth_client.post(f"/agentcc/org-configs/{older.id}/activate/")

        member = User.objects.create_user(
            email="history-member@example.com",
            password="synthetic-only",  # noqa: S106
            name="Member",
            organization=user.organization,
        )
        membership = OrganizationMembership.no_workspace_objects.create(
            user=member,
            organization=user.organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        WorkspaceMembership.objects.create(
            workspace=workspace,
            user=member,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=membership,
            is_active=True,
        )
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=member)
        client.set_workspace(workspace)
        try:
            for reader, person in ((auth_client, name or user.email), (client, None)):
                row = self._list(reader)[1]
                assert row["created_by"] == str(user.id)
                assert row["created_by_name"] == person
                assert row["last_activation"]["by"] == person
        finally:
            client.stop_workspace_injection()

    def test_another_organization_reads_none_of_it(
        self, mock_push, auth_client, user, secondary_org_context, secondary_org_client
    ):
        older = _make_config(user.organization, version=1, is_active=False)
        _make_config(user.organization, version=2, is_active=True)
        auth_client.post(f"/agentcc/org-configs/{older.id}/activate/")
        org_b, _ = secondary_org_context
        _make_config(org_b, version=1)
        assert self._list(secondary_org_client)[1]["last_activation"] is None

    def test_a_longer_history_takes_no_more_queries(
        self, mock_push, auth_client, user, django_assert_max_num_queries
    ):
        for version in range(1, 4):
            _make_config(user.organization, version=version, is_active=False)
        with CaptureQueriesContext(connection) as short:
            self._list(auth_client)
        for version in range(4, 12):
            _make_config(
                user.organization, version=version, is_active=False, created_by=user
            )
        with django_assert_max_num_queries(len(short)):
            self._list(auth_client)


@pytest.mark.integration
@pytest.mark.api
class TestOrgConfigRetrieve:
    def test_retrieve_returns_config(self, auth_client, user):
        config = _make_config(user.organization, version=1)
        response = auth_client.get(f"/agentcc/org-configs/{config.id}/")
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["id"] == str(config.id)
        assert data["version"] == 1

    def test_retrieve_cross_tenant_returns_404(
        self, user, secondary_org_context, secondary_org_client
    ):
        # Config lives in org A; client is scoped to org B.
        config = _make_config(user.organization, version=1)
        response = secondary_org_client.get(f"/agentcc/org-configs/{config.id}/")
        assert response.status_code == 404


@pytest.mark.integration
@pytest.mark.api
class TestOrgConfigCreate:
    @patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    )
    def test_create_new_version_deactivates_prior(self, mock_push, auth_client, user):
        prior = _make_config(user.organization, version=1, is_active=True)

        response = auth_client.post(
            "/agentcc/org-configs/",
            {"routing": {"strategy": "round_robin"}},
            format="json",
        )

        assert response.status_code == 200, response.json()
        prior.refresh_from_db()
        assert prior.is_active is False
        # New row is active with version 2.
        new_active = AgentccOrgConfig.no_workspace_objects.get(
            organization=user.organization, is_active=True, deleted=False
        )
        assert new_active.version == 2
        assert new_active.routing == {"strategy": "round_robin"}
        mock_push.assert_called_once()

    @patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    )
    def test_create_unknown_fields_are_silently_ignored(
        self, mock_push, auth_client, user
    ):
        # Unknown fields silently dropped (write serializer does not opt into reject_unknown_fields).
        response = auth_client.post(
            "/agentcc/org-configs/",
            {"not_a_real_field": {"x": 1}, "cache": {"enabled": True}},
            format="json",
        )
        assert response.status_code == 200, response.json()
        new_active = AgentccOrgConfig.no_workspace_objects.get(
            organization=user.organization, is_active=True, deleted=False
        )
        # normalize_cache_config backfills defaults; pin enabled=True only.
        assert new_active.cache.get("enabled") is True
        # Unknown key is dropped, not written into any slot.
        assert "not_a_real_field" not in {
            f.name for f in AgentccOrgConfig._meta.get_fields()
        }


@pytest.mark.integration
@pytest.mark.api
class TestOrgConfigImmutable:
    def test_put_returns_400_because_immutable(self, auth_client, user):
        config = _make_config(user.organization, version=1)
        response = auth_client.put(
            f"/agentcc/org-configs/{config.id}/",
            {"routing": {"strategy": "round_robin"}},
            format="json",
        )
        assert response.status_code == 400
        assert "immutable" in response.json()["message"].lower()

    def test_patch_returns_400_because_immutable(self, auth_client, user):
        config = _make_config(user.organization, version=1)
        response = auth_client.patch(
            f"/agentcc/org-configs/{config.id}/",
            {"routing": {"strategy": "round_robin"}},
            format="json",
        )
        assert response.status_code == 400


@pytest.mark.integration
@pytest.mark.api
class TestOrgConfigActivate:
    @patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    )
    def test_activate_swaps_active_and_pushes(self, mock_push, auth_client, user):
        old_active = _make_config(user.organization, version=1, is_active=True)
        new_version = _make_config(user.organization, version=2, is_active=False)

        response = auth_client.post(f"/agentcc/org-configs/{new_version.id}/activate/")

        assert response.status_code == 200, response.json()
        old_active.refresh_from_db()
        new_version.refresh_from_db()
        assert old_active.is_active is False
        assert new_version.is_active is True
        assert response.json()["result"]["gateway_synced"] is True
        mock_push.assert_called_once()

    @pytest.mark.parametrize(
        ("gateway_answer", "synced"),
        [
            ({"status": "ok", "applied": True}, True),
            # An older gateway does not say whether it applied the push.
            ({"status": "ok"}, True),
            # The gateway keeps the newer config that it holds.
            ({"status": "ok", "applied": False}, False),
        ],
    )
    @pytest.mark.parametrize("write", ["activate", "save"])
    def test_a_push_the_gateway_did_not_apply_is_reported(
        self, auth_client, user, write, gateway_answer, synced
    ):
        older = _make_config(user.organization, version=1, is_active=False)
        newer = _make_config(user.organization, version=2, is_active=True)

        with patch("agentcc.services.config_push.get_gateway_client") as client:
            client.return_value.set_org_config.return_value = gateway_answer
            if write == "activate":
                response = auth_client.post(
                    f"/agentcc/org-configs/{older.id}/activate/"
                )
            else:
                response = auth_client.post(
                    "/agentcc/org-configs/", {"cache": {}}, format="json"
                )

        assert response.status_code == 200, response.json()
        client.return_value.set_org_config.assert_called_once()
        # The gateway orders pushes by this time, so a rollback needs a new one.
        meta = client.return_value.set_org_config.call_args.args[1]["meta"]
        assert meta["version"] == (1 if write == "activate" else 3)
        assert datetime.fromisoformat(meta["pushed_at"]) > newer.updated_at
        result = response.json()["result"]
        assert result["gateway_synced"] is synced
        assert ("gateway_warning" in result) is not synced

    def test_activate_on_already_active_is_idempotent(self, auth_client, user):
        active = _make_config(user.organization, version=1, is_active=True)

        response = auth_client.post(f"/agentcc/org-configs/{active.id}/activate/")
        assert response.status_code == 200
        # Idempotent path returns the current config without touching the DB.
        active.refresh_from_db()
        assert active.is_active is True

    def test_activate_cross_tenant_returns_404(
        self, user, secondary_org_context, secondary_org_client
    ):
        config = _make_config(user.organization, version=1, is_active=False)
        response = secondary_org_client.post(
            f"/agentcc/org-configs/{config.id}/activate/"
        )
        assert response.status_code == 404


@pytest.mark.integration
@pytest.mark.api
class TestOrgConfigActive:
    def test_active_returns_current_config(self, auth_client, user):
        _make_config(user.organization, version=1, is_active=False)
        active = _make_config(user.organization, version=2, is_active=True)

        response = auth_client.get("/agentcc/org-configs/active/")
        assert response.status_code == 200
        data = response.json()["result"]
        assert data is not None
        assert data["id"] == str(active.id)
        assert data["version"] == 2

    def test_active_returns_none_when_no_config(self, auth_client, user):
        # No config seeded for this org.
        response = auth_client.get("/agentcc/org-configs/active/")
        assert response.status_code == 200
        assert response.json()["result"] is None

    def test_active_unauthenticated(self, api_client):
        response = api_client.get("/agentcc/org-configs/active/")
        assert response.status_code in (401, 403)


@pytest.mark.integration
@pytest.mark.api
class TestOrgConfigGuardrailChecks:
    @pytest.mark.parametrize("include_legacy_top_level_provider", [False, True])
    @patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    )
    def test_save_and_activate_tool_permissions_mcp_security_and_lakera_pass_contract(
        self,
        mock_push,
        auth_client,
        user,
        include_legacy_top_level_provider,
    ):
        from agentcc.contracts.gateway_admin import OrgConfig as GatewayOrgConfig
        from agentcc.services.config_push import _build_payload

        checks = {
            "tool-permissions": {
                "enabled": True,
                "action": "block",
                "confidence_threshold": 0.8,
                "config": {
                    "mode": "denylist",
                    "tools": "file_*, db_write",
                    "apply_to": "both",
                },
            },
            "mcp-security": {
                "enabled": True,
                "action": "block",
                "confidence_threshold": 0.8,
                "config": {
                    "allowed_servers": "trusted-mcp",
                    "validate_inputs": "true",
                    "validate_outputs": "true",
                    "max_calls_per_request": 10,
                },
            },
            "lakera-guard": {
                "enabled": True,
                "action": "warn",
                "confidence_threshold": 0.75,
                "config": {
                    "api_key": "synthetic-lakera-test-key",
                },
            },
        }
        if include_legacy_top_level_provider:
            checks["tool-permissions"]["provider"] = "tool_permission"
            checks["mcp-security"]["provider"] = "mcp_security"
            checks["lakera-guard"]["provider"] = "lakera"

        response = auth_client.post(
            "/agentcc/org-configs/",
            {
                "guardrails": {
                    "pipeline_mode": "parallel",
                    "fail_open": False,
                    "checks": checks,
                }
            },
            format="json",
        )
        assert response.status_code == 200, response.json()

        saved = AgentccOrgConfig.no_workspace_objects.get(
            organization=user.organization, is_active=True, deleted=False
        )
        for check_id in ("tool-permissions", "mcp-security", "lakera-guard"):
            assert check_id in saved.guardrails["checks"]
            assert "provider" not in saved.guardrails["checks"][check_id]

        # Build the exact gateway push payload and confirm strict contract + Go provider keys.
        with patch("agentcc.services.config_push._assemble_providers", return_value={}):
            payload = _build_payload(str(user.organization.id), saved)
        GatewayOrgConfig.model_validate(payload)

        pushed_checks = payload["guardrails"]["checks"]
        assert (
            pushed_checks["tool-permissions"]["config"]["provider"] == "tool_permission"
        )
        assert pushed_checks["mcp-security"]["config"]["provider"] == "mcp_security"
        assert pushed_checks["lakera-guard"]["config"]["provider"] == "lakera"
        assert (
            pushed_checks["lakera-guard"]["config"]["api_key"]
            == "synthetic-lakera-test-key"
        )

        # Reload via /active/ and verify configured checks stay enabled.
        active_resp = auth_client.get("/agentcc/org-configs/active/")
        assert active_resp.status_code == 200
        active_checks = active_resp.json()["result"]["guardrails"]["checks"]
        assert active_checks["tool-permissions"]["enabled"] is True
        assert active_checks["mcp-security"]["enabled"] is True
        assert active_checks["lakera-guard"]["enabled"] is True
        mock_push.assert_called_once()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "url", ["/agentcc/gateways/default/update-config/", "/agentcc/org-configs/"]
)
def test_stored_audit_and_a2a_settings_survive_a_save(auth_client, user, url):
    """The console shows these read-only; a config that holds them still saves."""
    stored = {
        "audit": {
            "enabled": True,
            "min_severity": "warn",
            "categories": ["auth", "config"],
            "sinks": [{"type": "file", "path": "/var/log/audit.log"}],
        },
        "a2a": {"enabled": True, "agents": {"helper": {"url": "https://a.example"}}},
    }
    _make_config(user.organization, **stored)
    body = {"routing": {"strategy": "round_robin"}}
    if url.endswith("/org-configs/"):
        # This route replaces the whole config, so its caller sends them back.
        body.update(stored)
    with (
        patch("agentcc.views.gateway.push_org_config", return_value=True),
        patch(
            "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
            return_value=True,
        ),
    ):
        response = auth_client.post(url, body, format="json")
    assert response.status_code == 200, response.json()
    saved = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    assert saved.version == 2
    assert saved.audit == stored["audit"]
    assert saved.a2a == stored["a2a"]
