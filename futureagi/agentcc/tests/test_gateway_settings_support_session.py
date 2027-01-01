"""Support sessions may read organization gateway settings, not change them.

On guardrail policies and feedback, blocklists, custom properties and shadow
experiments, every request other than a read needs the Member role or above and a
caller that is not a session support started for the user. The expression and
property checks save nothing and follow the same rule.
"""

from unittest.mock import Mock, patch

import pytest
from rest_framework import status

from accounts.models import OrgApiKey
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from agentcc.models.blocklist import AgentccBlocklist
from agentcc.models.custom_property import AgentccCustomPropertySchema
from agentcc.models.guardrail_feedback import AgentccGuardrailFeedback
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.request_log import AgentccRequestLog
from agentcc.models.shadow_experiment import AgentccShadowExperiment
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.integration, pytest.mark.api]

# Every saved row has this id, except the paused experiment.
ROW_ID = "00000000-0000-4000-8000-000000000001"
PAUSED_ID = "00000000-0000-4000-8000-000000000002"

POLICIES = "/agentcc/guardrail-policies/"
CONFIGS = "/agentcc/guardrail-configs/"
FEEDBACK = "/agentcc/guardrail-feedback/"
BLOCKLISTS = "/agentcc/blocklists/"
PROPERTIES = "/agentcc/custom-properties/"
EXPERIMENTS = "/agentcc/shadow-experiments/"

CHECK = {"name": "injection-detector", "action": "block"}
POLICY_BODY = {"name": "new-policy", "checks": [CHECK]}
BLOCKLIST_BODY = {"name": "new-blocklist", "words": ["beta"]}
PROPERTY_BODY = {"name": "team", "property_type": "string"}
FEEDBACK_BODY = {
    "request_log": ROW_ID,
    "check_name": "pii-detection",
    "feedback": "correct",
}
EXPERIMENT_BODY = {
    "name": "new-experiment",
    "source_model": "gpt-4o",
    "shadow_model": "gpt-4o-mini",
    "shadow_provider": "openai",
}

# Requests that save something, as (method, path, body).
CHANGES = {
    "policy-create": ("post", POLICIES, POLICY_BODY),
    "policy-update": ("put", f"{POLICIES}{ROW_ID}/", POLICY_BODY),
    "policy-partial-update": ("patch", f"{POLICIES}{ROW_ID}/", {"mode": "monitor"}),
    "policy-destroy": ("delete", f"{POLICIES}{ROW_ID}/", None),
    "policy-apply": ("post", f"{POLICIES}{ROW_ID}/apply/", {"project_ids": []}),
    "policy-sync": ("post", f"{POLICIES}sync/", {}),
    "feedback-create": ("post", FEEDBACK, FEEDBACK_BODY),
    "feedback-update": ("put", f"{FEEDBACK}{ROW_ID}/", {"feedback": "unsure"}),
    "feedback-partial-update": ("patch", f"{FEEDBACK}{ROW_ID}/", {"comment": "ok"}),
    "feedback-destroy": ("delete", f"{FEEDBACK}{ROW_ID}/", None),
    "blocklist-create": ("post", BLOCKLISTS, BLOCKLIST_BODY),
    "blocklist-update": ("put", f"{BLOCKLISTS}{ROW_ID}/", BLOCKLIST_BODY),
    "blocklist-partial-update": ("patch", f"{BLOCKLISTS}{ROW_ID}/", {"words": []}),
    "blocklist-destroy": ("delete", f"{BLOCKLISTS}{ROW_ID}/", None),
    "add-words": ("post", f"{BLOCKLISTS}{ROW_ID}/add-words/", {"words": ["beta"]}),
    "remove-words": (
        "post",
        f"{BLOCKLISTS}{ROW_ID}/remove-words/",
        {"words": ["alpha"]},
    ),
    "property-create": ("post", PROPERTIES, PROPERTY_BODY),
    "property-update": ("put", f"{PROPERTIES}{ROW_ID}/", PROPERTY_BODY),
    "property-partial-update": (
        "patch",
        f"{PROPERTIES}{ROW_ID}/",
        {"description": "Where the caller runs"},
    ),
    "property-destroy": ("delete", f"{PROPERTIES}{ROW_ID}/", None),
    "experiment-create": ("post", EXPERIMENTS, EXPERIMENT_BODY),
    "experiment-update": ("put", f"{EXPERIMENTS}{ROW_ID}/", EXPERIMENT_BODY),
    "experiment-partial-update": (
        "patch",
        f"{EXPERIMENTS}{ROW_ID}/",
        {"sample_rate": 0.5},
    ),
    "experiment-destroy": ("delete", f"{EXPERIMENTS}{ROW_ID}/", None),
    "experiment-pause": ("patch", f"{EXPERIMENTS}{ROW_ID}/pause/", {}),
    "experiment-resume": ("patch", f"{EXPERIMENTS}{PAUSED_ID}/resume/", {}),
    "experiment-complete": ("patch", f"{EXPERIMENTS}{ROW_ID}/complete/", {}),
}

# Requests that answer from the body and save nothing.
CHECKS = {
    "validate-cel": ("post", f"{CONFIGS}validate-cel/", {"expression": "true"}),
    "validate-properties": ("post", f"{PROPERTIES}validate/", {"properties": {}}),
}

READS = [
    POLICIES,
    f"{POLICIES}{ROW_ID}/",
    f"{CONFIGS}pii-entities/",
    f"{CONFIGS}topics/",
    FEEDBACK,
    f"{FEEDBACK}{ROW_ID}/",
    f"{FEEDBACK}summary/",
    BLOCKLISTS,
    f"{BLOCKLISTS}{ROW_ID}/",
    PROPERTIES,
    f"{PROPERTIES}{ROW_ID}/",
    EXPERIMENTS,
    f"{EXPERIMENTS}{ROW_ID}/",
    f"{EXPERIMENTS}{ROW_ID}/stats/",
]

SAVED_MODELS = (
    AgentccOrgConfig,
    AgentccGuardrailPolicy,
    AgentccGuardrailFeedback,
    AgentccBlocklist,
    AgentccCustomPropertySchema,
    AgentccShadowExperiment,
)

ROLES = {
    "member": {
        "org_role": OrganizationRoles.MEMBER,
        "org_level": Level.MEMBER,
        "ws_role": OrganizationRoles.WORKSPACE_MEMBER,
        "ws_level": Level.WORKSPACE_MEMBER,
    },
    "admin": {
        "org_role": OrganizationRoles.ADMIN,
        "org_level": Level.ADMIN,
        "ws_role": OrganizationRoles.WORKSPACE_ADMIN,
        "ws_level": Level.WORKSPACE_ADMIN,
    },
}


def _params(requests):
    return [pytest.param(*sent, id=name) for name, sent in requests.items()]


@pytest.fixture
def caller(request, organization, workspace):
    """A Member, or the role the test names."""
    role = ROLES[getattr(request, "param", "member")]
    return _make_workspace_user(
        organization, workspace, prefix="gateway-settings", **role
    )


@pytest.fixture(autouse=True)
def saved(organization, workspace, caller):
    """One row of each setting. The caller gave the feedback, so may change it."""
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True
    )
    AgentccGuardrailPolicy.no_workspace_objects.create(
        id=ROW_ID, organization=organization, name="saved-policy", checks=[CHECK]
    )
    AgentccBlocklist.no_workspace_objects.create(
        id=ROW_ID, organization=organization, name="saved-blocklist", words=["alpha"]
    )
    AgentccCustomPropertySchema.no_workspace_objects.create(
        id=ROW_ID, organization=organization, name="region"
    )
    request_log = AgentccRequestLog.no_workspace_objects.create(
        id=ROW_ID, organization=organization, workspace=workspace, model="gpt-4o"
    )
    AgentccGuardrailFeedback.no_workspace_objects.create(
        id=ROW_ID,
        organization=organization,
        request_log=request_log,
        check_name="injection-detector",
        feedback=AgentccGuardrailFeedback.CORRECT,
        created_by=caller,
    )
    for row_id, state in (
        (ROW_ID, AgentccShadowExperiment.STATUS_ACTIVE),
        (PAUSED_ID, AgentccShadowExperiment.STATUS_PAUSED),
    ):
        AgentccShadowExperiment.no_workspace_objects.create(
            id=row_id,
            organization=organization,
            workspace=workspace,
            name=f"{state}-experiment",
            source_model="gpt-4o",
            shadow_model="gpt-4o-mini",
            shadow_provider="openai",
            status=state,
        )


@pytest.fixture(autouse=True)
def gateway_push():
    """Every config push these views make, under both names they call it by."""
    push = Mock(return_value=True)
    with (
        patch("agentcc.views.guardrail_policy.push_org_config", push),
        patch("agentcc.services.config_push.push_org_config", push),
        patch("tfc.ee_gating.check_ee_can_create"),
    ):
        yield push


def _support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _send(client, method, path, body):
    return getattr(client, method)(path, body, format="json")


def _saved_rows(organization):
    rows = {}
    for model in SAVED_MODELS:
        saved_rows = model.no_workspace_objects.filter(organization=organization)
        rows[model.__name__] = list(saved_rows.order_by("id").values())
    return rows


@pytest.mark.parametrize("caller", sorted(ROLES), indirect=True)
@pytest.mark.parametrize("method,path,body", _params(CHANGES | CHECKS))
def test_support_session_is_refused_every_request_but_a_read(
    organization, workspace, caller, gateway_push, method, path, body
):
    rows = _saved_rows(organization)

    response = _send(_support_client(caller, workspace), method, path, body)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"
    assert response.json()["detail"] == RefusesSupportSession.message
    assert _saved_rows(organization) == rows
    gateway_push.assert_not_called()


REFUSED_BLOCKLIST_WRITES = {
    "blocklist-create",
    "blocklist-update",
    "blocklist-partial-update",
    "add-words",
    "remove-words",
}


@pytest.mark.parametrize(
    "name,method,path,body",
    [pytest.param(name, *sent, id=name) for name, sent in CHANGES.items()],
)
def test_signed_in_member_changes_settings(
    organization, workspace, caller, name, method, path, body
):
    rows = _saved_rows(organization)

    response = _send(sign_in(caller, workspace=workspace), method, path, body)

    if name in REFUSED_BLOCKLIST_WRITES:
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "config.words" in response.text
        assert "config.patterns" in response.text
        assert _saved_rows(organization) == rows
        return

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _saved_rows(organization) != rows


@pytest.mark.parametrize("name", ["policy-apply", "policy-sync", "experiment-pause"])
def test_signed_in_member_change_reaches_the_gateway(
    workspace, caller, gateway_push, name
):
    response = _send(sign_in(caller, workspace=workspace), *CHANGES[name])

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["gateway_synced"] is True
    gateway_push.assert_called_once()


@pytest.mark.parametrize("method,path,body", _params(CHECKS))
def test_signed_in_member_runs_the_checks(workspace, caller, method, path, body):
    response = _send(sign_in(caller, workspace=workspace), method, path, body)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["valid"] is True


@pytest.mark.parametrize("client_for", [_support_client, sign_in])
@pytest.mark.parametrize("path", READS)
def test_support_and_signed_in_sessions_read_settings(
    workspace, caller, client_for, path
):
    response = client_for(caller, workspace=workspace).get(path)

    assert response.status_code == status.HTTP_200_OK, response.content


@pytest.mark.parametrize("method", ["head", "options"])
def test_support_session_keeps_the_other_safe_methods(workspace, caller, method):
    response = getattr(_support_client(caller, workspace), method)(BLOCKLISTS)

    assert response.status_code == status.HTTP_200_OK, response.content


def test_api_key_of_a_member_creates_a_blocklist(organization, workspace, caller):
    key = OrgApiKey.no_workspace_objects.create(
        name="gateway settings key",
        organization=organization,
        workspace=workspace,
        type="user",
        user=caller,
    )
    client = SignedInClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)

    response = client.post(BLOCKLISTS, BLOCKLIST_BODY, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "config.words" in response.text
    assert "config.patterns" in response.text
    assert not AgentccBlocklist.no_workspace_objects.filter(
        organization=organization, name=BLOCKLIST_BODY["name"]
    ).exists()
