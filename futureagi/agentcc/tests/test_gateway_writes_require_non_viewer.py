"""Changing gateway settings needs the Member role or above in the organization,
and the gateway's own configuration needs an organization Owner or Admin.

Gateway settings belong to the whole organization: the gateway, its config
versions, provider credentials, gateway keys, outbound webhooks and their
deliveries, email alerts, routing policies, guardrail policies, blocklists,
custom property schemas, guardrail feedback, shadow experiments, prompt
templates and the guardrail config checks. Reading them stays open to every
signed-in member. Every other request, the health probe included, needs
GATEWAY_SETTINGS_WRITE_PERMISSION (agentcc/permissions.py): the Member role or
above in the organization, since the organization role decides who may change
organization-wide settings.

The gateway's own configuration is stricter: the gateway settings writes
(config, providers, guardrails, budgets, reload and the MCP server and MCP
guardrail writes), an MCP tool run, every org-config version change and every provider
credential change also need an organization Owner or Admin (IsOrgGatewayAdmin
in agentcc/permissions.py). A Viewer is refused by the role check first, with
its message; a Member is refused by the Owner/Admin check, with its own.

Two layers answer a write. The ``test_signed_in_*`` tests log in for real, so
the sign-in step runs first: it refuses a write to a workspace the user can
only read, with its own message. The ``test_view_permission_alone_*`` tests
use ``force_authenticate``, which skips the sign-in step, so they check the
viewsets' own permission by itself.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.authentication import WORKSPACE_WRITE_DENIED
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from accounts.tests.test_rbac_regressions import (
    _admin_client,
    _jwt_client,
    _make_workspace_user,
    _member_client,
    _viewer_client,
)
from agentcc.models import AgentccAPIKey
from agentcc.models.blocklist import AgentccBlocklist
from agentcc.models.custom_property import AgentccCustomPropertySchema
from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.models.guardrail_feedback import AgentccGuardrailFeedback
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.prompt_template import AgentccPromptTemplate
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.models.routing_policy import AgentccRoutingPolicy
from agentcc.models.shadow_experiment import AgentccShadowExperiment
from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.permissions import (
    GATEWAY_ADMIN_MESSAGE,
    IsOrganizationAdminOrAbove,
    IsOrganizationMemberOrAbove,
)
from agentcc.views.gateway import AgentccGatewayViewSet
from agentcc.views.prompt_template import AgentccPromptTemplateViewSet
from agentcc.views.provider_credential import AgentccProviderCredentialViewSet
from conftest import WorkspaceAwareAPIClient
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = [pytest.mark.integration, pytest.mark.api]

GATEWAY = "/agentcc/gateways/default"
ORG_CONFIGS = "/agentcc/org-configs"
API_KEYS = "/agentcc/api-keys"
PROVIDERS = "/agentcc/provider-credentials"
WEBHOOKS = "/agentcc/webhooks"
WEBHOOK_EVENTS = "/agentcc/webhook-events"
EMAIL_ALERTS = "/agentcc/email-alerts"
ROUTING_POLICIES = "/agentcc/routing-policies"
GUARDRAIL_POLICIES = "/agentcc/guardrail-policies"
BLOCKLISTS = "/agentcc/blocklists"
CUSTOM_PROPERTIES = "/agentcc/custom-properties"
GUARDRAIL_FEEDBACK = "/agentcc/guardrail-feedback"
GUARDRAIL_CONFIGS = "/agentcc/guardrail-configs"
SHADOW_EXPERIMENTS = "/agentcc/shadow-experiments"

# A row id no test saves: the permission answers before the row is looked up.
MISSING_ID = "00000000-0000-4000-8000-000000000000"

SWITCH = "agentcc.permissions.GATEWAY_SETTINGS_WRITE_PERMISSION"
ORG_CONFIG_PUSH = (
    "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
)
PROVIDER_PUSH = (
    "agentcc.views.provider_credential.AgentccProviderCredentialViewSet"
    "._push_config_to_gateway"
)
ORG_ROLE_REFUSAL = IsOrganizationMemberOrAbove.message

ROLES = {
    "viewer": (
        Level.VIEWER,
        OrganizationRoles.MEMBER_VIEW_ONLY,
        Level.WORKSPACE_VIEWER,
        OrganizationRoles.WORKSPACE_VIEWER,
    ),
    # The Viewer role in the organization: the organization role decides.
    "organization_viewer": (
        Level.VIEWER,
        OrganizationRoles.MEMBER_VIEW_ONLY,
        Level.WORKSPACE_MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
    ),
    "member": (
        Level.MEMBER,
        OrganizationRoles.MEMBER,
        Level.WORKSPACE_MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
    ),
    "admin": (
        Level.ADMIN,
        OrganizationRoles.ADMIN,
        Level.WORKSPACE_ADMIN,
        OrganizationRoles.WORKSPACE_ADMIN,
    ),
    "owner": (
        Level.OWNER,
        OrganizationRoles.OWNER,
        Level.WORKSPACE_ADMIN,
        OrganizationRoles.WORKSPACE_ADMIN,
    ),
}

GATEWAY_WRITES = [
    ("update-config", {"cache": {"enabled": True}}),
    (
        "update-provider",
        {
            "name": "anthropic",
            "config": {"api_key": "sk-test-placeholder", "models": ["claude-test"]},
        },
    ),
    ("remove-provider", {"name": "openai"}),
    ("toggle-guardrail", {"name": "pii-detection", "enabled": True}),
    ("update-guardrail", {"name": "pii-detection", "config": {"action": "warn"}}),
    ("set-budget", {"level": "org", "config": {"limit": 50}}),
    ("remove-budget", {"level": "org"}),
    (
        "update-alert-channel",
        {"name": "ops", "channel": {"name": "ops", "type": "log"}},
    ),
    ("test-alert-channel", {"name": "ops"}),
    (
        "update-mcp-server",
        {"server_id": "search", "config": {"url": "https://mcp.example.com/search"}},
    ),
    ("remove-mcp-server", {"server_id": "docs"}),
    ("update-mcp-guardrails", {"config": {"enabled": True}}),
    ("reload", {}),
    ("submit-batch", {"requests": [{"model": "gpt-4o", "messages": []}]}),
    ("cancel-batch", {"batch_id": "batch-test-1"}),
    ("test-playground", {"prompt": "Hello", "model": "gpt-4o"}),
    ("test-playground-stream", {"prompt": "Hello", "model": "gpt-4o"}),
    ("test-mcp-tool", {"name": "search", "arguments": {}}),
    # Sent as POST, the health probe gets the same rule as every change.
    ("health_check", {}),
]


def _model_viewset_writes(name, base, detail_actions=(), list_actions=()):
    """create, update, partial update and delete, then the extra POST actions.

    ``{row}`` in a path is the id of a saved row, or MISSING_ID.
    """
    params = [
        pytest.param("post", f"{base}/", {}, id=f"{name}-create"),
        pytest.param("put", f"{base}/{{row}}/", {}, id=f"{name}-update"),
        pytest.param("patch", f"{base}/{{row}}/", {}, id=f"{name}-partial-update"),
        pytest.param("delete", f"{base}/{{row}}/", None, id=f"{name}-destroy"),
    ]
    params += [
        pytest.param("post", f"{base}/{{row}}/{action}/", {}, id=f"{name}-{action}")
        for action in detail_actions
    ]
    params += [
        pytest.param("post", f"{base}/{action}/", {}, id=f"{name}-{action}")
        for action in list_actions
    ]
    return params


# (name, method, saved row, path after the row id, body). Pause and complete
# act on the active experiment, resume on the paused one.
SHADOW_EXPERIMENT_WRITES = [
    ("update", "put", "experiment", "", {}),
    ("partial-update", "patch", "experiment", "", {}),
    ("destroy", "delete", "experiment", "", None),
    ("pause", "patch", "experiment", "pause/", {}),
    ("resume", "patch", "paused_experiment", "resume/", {}),
    ("complete", "patch", "experiment", "complete/", {}),
]

# (method, path, body). Every request method but GET, HEAD and OPTIONS that the
# gateway settings viewsets route.
WRITES = [
    *[
        pytest.param("post", f"{GATEWAY}/{name}/", body, id=f"gateway-{name}")
        for name, body in GATEWAY_WRITES
    ],
    # DELETE on the update-guardrail route removes the rule.
    pytest.param(
        "delete",
        f"{GATEWAY}/update-guardrail/",
        {"name": "pii-detection"},
        id="gateway-remove-guardrail",
    ),
    pytest.param(
        "post",
        f"{ORG_CONFIGS}/",
        {"routing": {"strategy": "round_robin"}},
        id="org-config-create",
    ),
    pytest.param("delete", f"{ORG_CONFIGS}/{{older}}/", None, id="org-config-destroy"),
    pytest.param(
        "post", f"{ORG_CONFIGS}/{{older}}/activate/", {}, id="org-config-activate"
    ),
    pytest.param("put", f"{ORG_CONFIGS}/{{older}}/", {}, id="org-config-update"),
    pytest.param(
        "patch", f"{ORG_CONFIGS}/{{older}}/", {}, id="org-config-partial-update"
    ),
    *_model_viewset_writes(
        "api-key", API_KEYS, detail_actions=["revoke"], list_actions=["sync"]
    ),
    *_model_viewset_writes(
        "provider-credential",
        PROVIDERS,
        detail_actions=["rotate"],
        list_actions=["fetch_models"],
    ),
    *_model_viewset_writes("webhook", WEBHOOKS, detail_actions=["test"]),
    *_model_viewset_writes("email-alert", EMAIL_ALERTS, detail_actions=["test"]),
    *_model_viewset_writes(
        "routing-policy",
        ROUTING_POLICIES,
        detail_actions=["activate"],
        list_actions=["sync"],
    ),
    *_model_viewset_writes(
        "guardrail-policy",
        GUARDRAIL_POLICIES,
        detail_actions=["apply"],
        list_actions=["sync"],
    ),
    pytest.param(
        "post", f"{WEBHOOK_EVENTS}/{{event}}/retry/", {}, id="webhook-event-retry"
    ),
    *_model_viewset_writes(
        "blocklist", BLOCKLISTS, detail_actions=["add-words", "remove-words"]
    ),
    *_model_viewset_writes(
        "custom-property", CUSTOM_PROPERTIES, list_actions=["validate"]
    ),
    *_model_viewset_writes("guardrail-feedback", GUARDRAIL_FEEDBACK),
    pytest.param("post", f"{SHADOW_EXPERIMENTS}/", {}, id="shadow-experiment-create"),
    *[
        pytest.param(
            method,
            f"{SHADOW_EXPERIMENTS}/{{{row}}}/{suffix}",
            body,
            id=f"shadow-experiment-{name}",
        )
        for name, method, row, suffix, body in SHADOW_EXPERIMENT_WRITES
    ],
    pytest.param(
        "post",
        f"{GUARDRAIL_CONFIGS}/validate-cel/",
        {"expression": "true"},
        id="guardrail-config-validate-cel",
    ),
]

# The writes that also need an organization Owner or Admin (IsOrgGatewayAdmin):
# the gateway's own configuration, every org-config version change, API key
# bulk sync, and every provider credential change. The ids are WRITES ids.
ADMIN_ONLY_WRITE_IDS = frozenset(
    {
        *(
            f"gateway-{name}"
            for name in (
                "update-config",
                "update-provider",
                "remove-provider",
                "toggle-guardrail",
                "update-guardrail",
                "remove-guardrail",
                "set-budget",
                "remove-budget",
                "update-alert-channel",
                "test-alert-channel",
                "update-mcp-server",
                "remove-mcp-server",
                "update-mcp-guardrails",
                # Runs a tool with the organization's own MCP keys.
                "test-mcp-tool",
                "reload",
            )
        ),
        "org-config-create",
        "org-config-destroy",
        "org-config-activate",
        "org-config-update",
        "org-config-partial-update",
        "api-key-sync",
        "provider-credential-create",
        "provider-credential-update",
        "provider-credential-partial-update",
        "provider-credential-destroy",
        "provider-credential-rotate",
    }
)
ADMIN_ONLY_WRITES = [w for w in WRITES if w.id in ADMIN_ONLY_WRITE_IDS]
MEMBER_WRITES = [w for w in WRITES if w.id not in ADMIN_ONLY_WRITE_IDS]
assert len(ADMIN_ONLY_WRITES) == len(ADMIN_ONLY_WRITE_IDS)

# One change per viewset: a create, or the one POST a viewset has.
ONE_WRITE_PER_VIEWSET = [
    pytest.param(f"{GATEWAY}/update-config/", {"cache": {"enabled": True}}, id="gw"),
    pytest.param(f"{ORG_CONFIGS}/", {"cache": {"enabled": True}}, id="org-config"),
    pytest.param(f"{API_KEYS}/", {"name": "synthetic key"}, id="api-key"),
    pytest.param(
        f"{PROVIDERS}/",
        {
            "provider_name": "perplexity",
            "credentials": {"api_key": "sk-test-perplexity"},
            "api_format": "openai",
        },
        id="provider-credential",
    ),
    pytest.param(
        f"{WEBHOOKS}/",
        {"name": "synthetic hook", "url": "https://hooks.example.com/in"},
        id="webhook",
    ),
    pytest.param(
        f"{EMAIL_ALERTS}/",
        {
            "name": "synthetic alert",
            "recipients": ["alerts@example.com"],
            "events": ["error.occurred"],
        },
        id="email-alert",
    ),
    pytest.param(
        f"{ROUTING_POLICIES}/",
        {"name": "synthetic routing", "config": {"strategy": "round_robin"}},
        id="routing-policy",
    ),
    pytest.param(
        f"{GUARDRAIL_POLICIES}/",
        {"name": "synthetic guardrails", "checks": []},
        id="guardrail-policy",
    ),
    pytest.param(f"{WEBHOOK_EVENTS}/{MISSING_ID}/retry/", {}, id="webhook-event"),
    pytest.param(
        f"{BLOCKLISTS}/",
        {"name": "synthetic list", "words": ["alpha"]},
        id="blocklist",
    ),
    pytest.param(
        f"{CUSTOM_PROPERTIES}/",
        {"name": "team", "property_type": "string"},
        id="custom-property",
    ),
    pytest.param(
        f"{GUARDRAIL_FEEDBACK}/",
        {"check_name": "pii-detection", "feedback": "correct"},
        id="guardrail-feedback",
    ),
    pytest.param(
        f"{SHADOW_EXPERIMENTS}/",
        {"name": "synthetic shadow"},
        id="shadow-experiment",
    ),
    pytest.param(
        f"{GUARDRAIL_CONFIGS}/validate-cel/",
        {"expression": "true"},
        id="guardrail-config",
    ),
]

READS = [
    "/agentcc/gateways/",
    f"{GATEWAY}/config/",
    f"{ORG_CONFIGS}/",
    f"{ORG_CONFIGS}/active/",
    f"{API_KEYS}/",
    f"{PROVIDERS}/",
    f"{WEBHOOKS}/",
    f"{EMAIL_ALERTS}/",
    f"{ROUTING_POLICIES}/",
    f"{GUARDRAIL_POLICIES}/",
    f"{WEBHOOK_EVENTS}/",
    f"{BLOCKLISTS}/",
    f"{CUSTOM_PROPERTIES}/",
    f"{GUARDRAIL_FEEDBACK}/",
    f"{SHADOW_EXPERIMENTS}/",
    f"{GUARDRAIL_CONFIGS}/pii-entities/",
    f"{GUARDRAIL_CONFIGS}/topics/",
]

CONFIG_FIELDS = (
    "id",
    "version",
    "is_active",
    "deleted",
    "routing",
    "cache",
    "budgets",
    "mcp",
)
PROVIDER_FIELDS = ("id", "provider_name", "deleted", "models_list")
COUNTED_MODELS = (
    AgentccAPIKey,
    AgentccWebhook,
    AgentccEmailAlert,
    AgentccRoutingPolicy,
    AgentccGuardrailPolicy,
    AgentccWebhookEvent,
    AgentccBlocklist,
    AgentccCustomPropertySchema,
    AgentccGuardrailFeedback,
    AgentccShadowExperiment,
    AgentccPromptTemplate,
)
# Rows whose status an action changes.
STATUS_MODELS = (AgentccWebhookEvent, AgentccShadowExperiment)


def _role_user(organization, role, workspace=None):
    org_level, org_role, workspace_level, workspace_role = ROLES[role]
    user = User.objects.create_user(
        email=f"gateway-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=f"gateway {role}",
        organization=organization,
        organization_role=org_role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": workspace_role,
                "level": workspace_level,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


def _send(client, method, path, body, rows):
    url = path.format(**rows)
    if body is None:
        return getattr(client, method)(url)
    return getattr(client, method)(url, body, format="json")


def _saved_state(organization):
    existing_tables = set(connection.introspection.table_names())
    configs = AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
    providers = AgentccProviderCredential.no_workspace_objects.filter(
        organization=organization
    )
    counts = [
        model.no_workspace_objects.filter(organization=organization).count()
        for model in COUNTED_MODELS
        if model._meta.db_table in existing_tables
    ]
    statuses = []
    for model in STATUS_MODELS:
        rows = model.no_workspace_objects.filter(organization=organization)
        statuses.append(sorted(rows.values_list("id", "status"), key=str))
    return (
        sorted(configs.values_list(*CONFIG_FIELDS), key=str),
        sorted(providers.values_list(*PROVIDER_FIELDS), key=str),
        counts,
        statuses,
    )


@pytest.fixture
def client_as(organization, workspace):
    def _client(role):
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=_role_user(organization, role, workspace))
        client.set_workspace(workspace)
        return client

    return _client


@pytest.fixture
def saved_settings(organization):
    older = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=False
    )
    active = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=2,
        is_active=True,
        routing={"strategy": "round_robin"},
    )
    provider = AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="openai",
        display_name="OpenAI",
        encrypted_credentials=CredentialManager.encrypt(
            {"api_key": "sk-test-placeholder"}
        ),
        api_format="openai",
        models_list=["gpt-4o"],
    )
    webhook = AgentccWebhook.no_workspace_objects.create(
        organization=organization,
        name="synthetic hook",
        url="https://hooks.example.com/in",
    )
    event = AgentccWebhookEvent.no_workspace_objects.create(
        organization=organization,
        webhook=webhook,
        event_type="request.completed",
        status=AgentccWebhookEvent.FAILED,
        attempts=3,
    )
    experiment = AgentccShadowExperiment.no_workspace_objects.create(
        organization=organization,
        name="synthetic shadow",
        source_model="gpt-4o",
        shadow_model="gpt-4o-mini",
        shadow_provider="openai",
        status=AgentccShadowExperiment.STATUS_ACTIVE,
    )
    paused_experiment = AgentccShadowExperiment.no_workspace_objects.create(
        organization=organization,
        name="synthetic paused shadow",
        source_model="gpt-4o",
        shadow_model="gpt-4o-mini",
        shadow_provider="openai",
        status=AgentccShadowExperiment.STATUS_PAUSED,
    )
    return SimpleNamespace(
        older=older,
        active=active,
        provider=provider,
        event=event,
        experiment=experiment,
        paused_experiment=paused_experiment,
    )


@pytest.fixture
def outbound():
    """Every call these views make to the gateway, a provider or a mail server."""
    with (
        patch("agentcc.views.gateway.get_gateway_client") as gateway_client,
        patch("agentcc.views.gateway.push_org_config", return_value=True) as push,
        patch("agentcc.views.gateway.push_all_org_configs_activity") as resync,
        patch(ORG_CONFIG_PUSH, return_value=True) as org_config_push,
        patch(PROVIDER_PUSH, return_value=True) as provider_push,
        patch("agentcc.views.api_key.auth_bridge") as auth_bridge,
        patch(
            "agentcc.views.guardrail_policy.push_org_config", return_value=True
        ) as guardrail_push,
        patch(
            "agentcc.views.guardrail_policy.sync_guardrail_policies",
            return_value=True,
        ) as guardrail_sync,
        # Routing sync and the shadow-experiment actions import it at call time.
        patch(
            "agentcc.services.config_push.push_org_config", return_value=True
        ) as config_push,
        patch("agentcc.views.email_alert.send_test_email") as send_email,
    ):
        gateway_client.return_value.health_check.return_value = {"status": "ok"}
        auth_bridge.sync_keys.return_value = 0
        send_email.return_value = {"success": True}
        yield SimpleNamespace(
            gateway_client=gateway_client,
            push=push,
            resync=resync,
            org_config_push=org_config_push,
            provider_push=provider_push,
            auth_bridge=auth_bridge,
            guardrail_push=guardrail_push,
            guardrail_sync=guardrail_sync,
            config_push=config_push,
            send_email=send_email,
        )


def _assert_nothing_sent(outbound):
    outbound.gateway_client.assert_not_called()
    outbound.push.assert_not_called()
    outbound.resync.apply_async.assert_not_called()
    outbound.org_config_push.assert_not_called()
    outbound.provider_push.assert_not_called()
    assert outbound.auth_bridge.mock_calls == []
    outbound.guardrail_push.assert_not_called()
    outbound.guardrail_sync.assert_not_called()
    outbound.config_push.assert_not_called()
    outbound.send_email.assert_not_called()


def _real_rows(saved):
    return {
        "older": saved.older.id,
        "row": saved.provider.id,
        "event": saved.event.id,
        "experiment": saved.experiment.id,
        "paused_experiment": saved.paused_experiment.id,
    }


def _missing_rows(saved):
    """Saved rows for the webhook retry and the shadow experiment, so a Member
    reaches those actions; every other row is missing."""
    return {**_real_rows(saved), "row": MISSING_ID}


# -- signed in for real: the sign-in step answers first ---------------------


@pytest.mark.parametrize(
    "path,body",
    [
        pytest.param(
            f"{GATEWAY}/update-config/",
            {"cache": {"enabled": True}},
            id="gateway-update-config",
        ),
        pytest.param(f"{GATEWAY}/health_check/", {}, id="gateway-health-probe"),
        pytest.param(
            f"{ORG_CONFIGS}/",
            {"cache": {"enabled": True}},
            id="org-config-create",
        ),
    ],
)
def test_signed_in_viewer_is_refused_a_gateway_change(
    organization, workspace, saved_settings, outbound, path, body
):
    viewer = _viewer_client(organization, workspace)
    before = _saved_state(organization)

    response = viewer.post(path, body, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["code"] == "permission_denied"
    assert response.data["detail"] == WORKSPACE_WRITE_DENIED
    assert _saved_state(organization) == before
    _assert_nothing_sent(outbound)


@pytest.mark.parametrize(
    "path,body",
    [
        pytest.param(
            f"{GATEWAY}/update-config/",
            {"cache": {"enabled": True}},
            id="gateway-update-config",
        ),
        pytest.param(
            f"{PROVIDERS}/",
            {
                "provider_name": "perplexity",
                "credentials": {"api_key": "sk-test-perplexity"},
                "api_format": "openai",
            },
            id="provider-credential-create",
        ),
    ],
)
def test_signed_in_organization_viewer_is_refused(
    organization, workspace, saved_settings, outbound, path, body
):
    # The organization role decides who may change gateway settings.
    org_level, org_role, ws_level, ws_role = ROLES["organization_viewer"]
    user = _make_workspace_user(
        organization,
        workspace,
        org_role=org_role,
        org_level=org_level,
        ws_role=ws_role,
        ws_level=ws_level,
        prefix="gateway-org-viewer",
    )
    client = _jwt_client(user, organization, workspace)
    before = _saved_state(organization)

    response = client.post(path, body, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["detail"] == ORG_ROLE_REFUSAL
    assert _saved_state(organization) == before
    _assert_nothing_sent(outbound)


@pytest.mark.parametrize("path", [f"{GATEWAY}/config/", f"{ORG_CONFIGS}/"])
def test_signed_in_viewer_reads_gateway_settings(
    organization, workspace, saved_settings, outbound, path
):
    response = _viewer_client(organization, workspace).get(path)

    assert response.status_code == status.HTTP_200_OK, response.data


def test_signed_in_member_is_refused_a_gateway_settings_change(
    organization, workspace, saved_settings, outbound
):
    # The gateway's own configuration is Owner or Admin only.
    before = _saved_state(organization)

    response = _member_client(organization, workspace).post(
        f"{GATEWAY}/update-config/", {"cache": {"enabled": True}}, format="json"
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["detail"] == GATEWAY_ADMIN_MESSAGE
    assert _saved_state(organization) == before
    _assert_nothing_sent(outbound)


def test_signed_in_member_is_refused_a_gateway_config_version(
    organization, workspace, saved_settings, outbound
):
    before = _saved_state(organization)

    response = _member_client(organization, workspace).post(
        f"{ORG_CONFIGS}/", {"cache": {"enabled": True}}, format="json"
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["detail"] == GATEWAY_ADMIN_MESSAGE
    assert _saved_state(organization) == before
    _assert_nothing_sent(outbound)


def test_signed_in_admin_changes_gateway_settings(
    organization, workspace, saved_settings, outbound
):
    response = _admin_client(organization, workspace).post(
        f"{GATEWAY}/update-config/", {"cache": {"enabled": True}}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )
    assert active.version == 3
    assert active.cache.get("enabled") is True
    outbound.push.assert_called_once()


def test_signed_in_admin_saves_a_gateway_config_version(
    organization, workspace, saved_settings, outbound
):
    response = _admin_client(organization, workspace).post(
        f"{ORG_CONFIGS}/", {"cache": {"enabled": True}}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )
    assert active.version == 3
    outbound.org_config_push.assert_called_once()


# -- the viewsets' own permission alone (sign-in step skipped) --------------


@pytest.mark.parametrize("method,path,body", WRITES)
def test_view_permission_alone_refuses_a_viewer_every_change(
    client_as, organization, saved_settings, outbound, method, path, body
):
    before = _saved_state(organization)

    response = _send(
        client_as("viewer"), method, path, body, _real_rows(saved_settings)
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert response.json()["detail"] == ORG_ROLE_REFUSAL
    assert _saved_state(organization) == before
    _assert_nothing_sent(outbound)


@pytest.mark.parametrize("path,body", ONE_WRITE_PER_VIEWSET)
def test_view_permission_alone_refuses_an_organization_viewer(
    client_as, organization, saved_settings, outbound, path, body
):
    before = _saved_state(organization)

    response = client_as("organization_viewer").post(path, body, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert response.json()["detail"] == ORG_ROLE_REFUSAL
    assert _saved_state(organization) == before
    _assert_nothing_sent(outbound)


@pytest.mark.parametrize("method,path,body", MEMBER_WRITES)
def test_view_permission_alone_lets_a_member_change(
    client_as, saved_settings, outbound, method, path, body
):
    # Bodies are minimal and rows other than the older config version are
    # missing: a 400 or 404 is fine here.
    minimal = None if body is None else {}

    response = _send(
        client_as("member"), method, path, minimal, _missing_rows(saved_settings)
    )

    assert response.status_code != status.HTTP_403_FORBIDDEN, response.json()


@pytest.mark.parametrize("method,path,body", ADMIN_ONLY_WRITES)
def test_view_permission_alone_refuses_a_member_an_admin_only_change(
    client_as, organization, saved_settings, outbound, method, path, body
):
    before = _saved_state(organization)

    response = _send(
        client_as("member"), method, path, body, _real_rows(saved_settings)
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert response.json()["detail"] == GATEWAY_ADMIN_MESSAGE
    assert _saved_state(organization) == before
    _assert_nothing_sent(outbound)


@pytest.mark.parametrize("role", ["admin", "owner"])
@pytest.mark.parametrize("method,path,body", ADMIN_ONLY_WRITES)
def test_view_permission_alone_lets_an_owner_or_admin_make_an_admin_only_change(
    client_as, saved_settings, outbound, role, method, path, body
):
    # As for a Member's changes: minimal bodies and missing rows, so a 400 or
    # 404 is fine; only the permission's 403 is not.
    minimal = None if body is None else {}

    response = _send(
        client_as(role), method, path, minimal, _missing_rows(saved_settings)
    )

    assert response.status_code != status.HTTP_403_FORBIDDEN, response.json()


def test_view_permission_alone_lets_a_member_retry_a_delivery(
    client_as, organization, saved_settings, outbound
):
    # A Member reads the deliveries of the workspace's own keys.
    AgentccAPIKey.no_workspace_objects.create(
        organization=organization, gateway_key_id="key-delivery", name="delivery key"
    )
    event = saved_settings.event
    event.payload = {"event": event.event_type, "api_key_id": "key-delivery"}
    event.save(update_fields=["payload"])

    response = client_as("member").post(
        f"{WEBHOOK_EVENTS}/{event.id}/retry/", {}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    event.refresh_from_db()
    assert event.status == AgentccWebhookEvent.PENDING
    assert event.attempts == 0


@pytest.mark.parametrize(
    "action,row,after",
    [
        ("pause", "experiment", AgentccShadowExperiment.STATUS_PAUSED),
        ("resume", "paused_experiment", AgentccShadowExperiment.STATUS_ACTIVE),
        ("complete", "experiment", AgentccShadowExperiment.STATUS_COMPLETED),
    ],
)
def test_view_permission_alone_lets_a_member_change_a_shadow_experiment(
    client_as, organization, saved_settings, outbound, action, row, after
):
    experiment = getattr(saved_settings, row)

    response = client_as("member").patch(
        f"{SHADOW_EXPERIMENTS}/{experiment.id}/{action}/", {}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["result"]["gateway_synced"] is True
    experiment.refresh_from_db()
    assert experiment.status == after
    outbound.config_push.assert_called_once_with(
        str(organization.id), saved_settings.active
    )


@pytest.mark.parametrize("path", READS)
def test_view_permission_alone_lets_a_viewer_read(
    client_as, saved_settings, outbound, path
):
    response = client_as("viewer").get(path)

    assert response.status_code == status.HTTP_200_OK, response.json()


def test_view_permission_alone_lets_an_admin_change_gateway_settings(
    client_as, organization, saved_settings, outbound
):
    response = client_as("admin").post(
        f"{GATEWAY}/update-config/", {"cache": {"enabled": True}}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["result"]["version"] == 3
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )
    assert active.version == 3
    assert active.cache.get("enabled") is True
    outbound.push.assert_called_once()


def test_view_permission_alone_lets_an_admin_save_a_config_version(
    client_as, organization, saved_settings, outbound
):
    response = client_as("admin").post(
        f"{ORG_CONFIGS}/", {"cache": {"enabled": True}}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )
    assert active.version == 3
    assert active.cache.get("enabled") is True
    saved_settings.active.refresh_from_db()
    assert saved_settings.active.is_active is False
    outbound.org_config_push.assert_called_once()


@pytest.mark.parametrize(
    "path,body,expected,pushed",
    [
        pytest.param(
            f"{GATEWAY}/update-config/",
            {"cache": {"enabled": True}},
            status.HTTP_200_OK,
            "push",
            id="gateway-update-config",
        ),
        pytest.param(
            f"{PROVIDERS}/",
            {
                "provider_name": "perplexity",
                "credentials": {"api_key": "sk-test-perplexity"},
                "api_format": "openai",
            },
            status.HTTP_201_CREATED,
            "provider_push",
            id="provider-credential-create",
        ),
    ],
)
def test_view_permission_alone_set_to_admins_refuses_members(
    client_as, organization, saved_settings, outbound, path, body, expected, pushed
):
    # The one switch in agentcc/permissions.py, set to Admins and Owners only.
    with patch(SWITCH, IsOrganizationAdminOrAbove):
        before = _saved_state(organization)
        refused = client_as("member").post(path, body, format="json")
        unchanged = _saved_state(organization) == before
        allowed = client_as("admin").post(path, body, format="json")

    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
    assert refused.json()["detail"] == IsOrganizationAdminOrAbove.message
    assert unchanged
    assert allowed.status_code == expected, allowed.json()
    assert _saved_state(organization) != before
    getattr(outbound, pushed).assert_called_once()


def _client_without_membership_row(organization, workspace, organization_role):
    """An account from before membership rows: its role is read from the user."""
    user = User.objects.create_user(
        email=f"gateway-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="gateway account",
        organization=organization,
        organization_role=organization_role,
    )
    assert not OrganizationMembership._base_manager.filter(user=user).exists()
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


def test_view_permission_alone_refuses_a_member_without_a_membership_row(
    organization, workspace, saved_settings, outbound
):
    # The role is read from the user, and a Member is not an Owner or Admin.
    client = _client_without_membership_row(
        organization, workspace, OrganizationRoles.MEMBER
    )
    before = _saved_state(organization)

    response = client.post(
        f"{GATEWAY}/update-config/", {"cache": {"enabled": True}}, format="json"
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert response.json()["detail"] == GATEWAY_ADMIN_MESSAGE
    assert _saved_state(organization) == before
    _assert_nothing_sent(outbound)


def test_view_permission_alone_lets_an_owner_without_a_membership_row(
    organization, workspace, saved_settings, outbound
):
    client = _client_without_membership_row(
        organization, workspace, OrganizationRoles.OWNER
    )

    response = client.post(
        f"{GATEWAY}/update-config/", {"cache": {"enabled": True}}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )
    assert active.version == 3
    outbound.push.assert_called_once()


def test_view_permission_alone_set_to_admins_lets_an_owner_without_a_membership_row(
    organization, workspace, saved_settings, outbound
):
    client = _client_without_membership_row(
        organization, workspace, OrganizationRoles.OWNER
    )

    with patch(SWITCH, IsOrganizationAdminOrAbove):
        response = client.post(
            f"{GATEWAY}/update-config/", {"cache": {"enabled": True}}, format="json"
        )

    assert response.status_code == status.HTTP_200_OK, response.json()
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )
    assert active.version == 3
    outbound.push.assert_called_once()


# No URL routes to the prompt-template viewset, so these call it directly.
PROMPT_TEMPLATE_WRITES = [
    pytest.param("post", "create", {}, id="create"),
    pytest.param("put", "update", {"pk": MISSING_ID}, id="update"),
    pytest.param("patch", "partial_update", {"pk": MISSING_ID}, id="partial-update"),
    pytest.param("delete", "destroy", {"pk": MISSING_ID}, id="destroy"),
    pytest.param("post", "render", {"pk": MISSING_ID}, id="render"),
    pytest.param("post", "promote", {"pk": MISSING_ID}, id="promote"),
]


def _call_prompt_templates(method, action, user, organization, workspace, **kwargs):
    clear_workspace_context()
    factory = APIRequestFactory()
    path = "/agentcc/prompt-templates/"
    if method == "get":
        request = factory.get(path)
    else:
        request = getattr(factory, method)(path, {}, format="json")
    request.organization = organization
    request.workspace = workspace
    force_authenticate(request, user=user)
    view = AgentccPromptTemplateViewSet.as_view({method: action})
    return view(request, **kwargs)


@pytest.mark.parametrize("method,action,kwargs", PROMPT_TEMPLATE_WRITES)
@pytest.mark.parametrize("role", ["viewer", "organization_viewer"])
def test_view_permission_alone_refuses_a_viewer_every_prompt_template_change(
    organization, workspace, saved_settings, outbound, role, method, action, kwargs
):
    viewer = _role_user(organization, role, workspace)
    before = _saved_state(organization)

    response = _call_prompt_templates(
        method, action, viewer, organization, workspace, **kwargs
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["detail"] == ORG_ROLE_REFUSAL
    assert _saved_state(organization) == before


@pytest.mark.parametrize("method,action,kwargs", PROMPT_TEMPLATE_WRITES)
def test_view_permission_alone_lets_a_member_change_prompt_templates(
    organization, workspace, saved_settings, outbound, method, action, kwargs
):
    member = _role_user(organization, "member", workspace)

    response = _call_prompt_templates(
        method, action, member, organization, workspace, **kwargs
    )

    assert response.status_code != status.HTTP_403_FORBIDDEN, response.data


def test_view_permission_alone_lets_a_viewer_list_prompt_templates(
    organization, workspace, saved_settings, outbound
):
    viewer = _role_user(organization, "viewer", workspace)

    if AgentccPromptTemplate._meta.db_table in connection.introspection.table_names():
        response = _call_prompt_templates(
            "get", "list", viewer, organization, workspace
        )
    else:
        with patch.object(
            AgentccPromptTemplateViewSet,
            "get_queryset",
            return_value=AgentccPromptTemplate.no_workspace_objects.none(),
        ):
            response = _call_prompt_templates(
                "get", "list", viewer, organization, workspace
            )

    assert response.status_code == status.HTTP_200_OK, response.data


def _post_without_workspace(viewset, action, path, user, organization, **kwargs):
    """Post as sign-in leaves a request with an organization and no workspace."""
    clear_workspace_context()
    request = APIRequestFactory().post(path, {}, format="json")
    request.organization = organization
    request.workspace = None
    force_authenticate(request, user=user)
    return viewset.as_view({"post": action})(request, **kwargs)


@pytest.mark.parametrize(
    "viewset,action,path,kwargs",
    [
        pytest.param(
            AgentccGatewayViewSet,
            "reload",
            f"{GATEWAY}/reload/",
            {"pk": "default"},
            id="gateway-reload",
        ),
        pytest.param(
            AgentccProviderCredentialViewSet,
            "create",
            f"{PROVIDERS}/",
            {},
            id="provider-credential-create",
        ),
    ],
)
def test_view_permission_alone_refuses_a_viewer_without_a_workspace(
    organization, saved_settings, outbound, viewset, action, path, kwargs
):
    viewer = _role_user(organization, "viewer")
    before = _saved_state(organization)

    response = _post_without_workspace(
        viewset, action, path, viewer, organization, **kwargs
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["detail"] == ORG_ROLE_REFUSAL
    assert _saved_state(organization) == before
    _assert_nothing_sent(outbound)
