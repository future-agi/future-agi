"""Tests for listing organization-level custom models across workspaces.

An organization-level custom model (``workspace=None``) is usable from every
workspace of its organization. Settings and the custom model list endpoints in
both default and non-default workspaces list it as read-only with no
credentials, enforce read-only on write and edit endpoints, and isolate it from
other organizations and from members without workspace access.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.metric import Metric
from model_hub.views.custom_model import (
    ORG_LEVEL_CUSTOM_MODEL_READ_ONLY_MESSAGE,
    CustomAIModelListView,
    CustomAIModelView,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db

LIST_URL = "/model-hub/custom-models/"
SIMPLIFIED_LIST_URL = "/model-hub/custom-models/list/"
EDIT_URL = "/model-hub/custom_models/edit/"
DELETE_URL = "/model-hub/custom_models/delete/"
MODELS_LIST_URL = "/model-hub/api/models_list/"

TEST_PASSWORD = "Synthetic-Password-123!"
# The last four characters of each fake key below hold a letter outside a-f.
ORG_OPENAI_CRED = "synth-org-openai-cred-alpha9q76"
ORG_CUSTOM_URL = "https://org-endpoint.example/v1/chat?token=org-query-secret-7777"
ORG_CUSTOM_TOKEN = "Bearer org-custom-header-token-4k21"
ORG_PROVIDER_KEY = "synth-org-provider-key-charlie5w78"
WS_PROVIDER_KEY = "synth-ws-provider-key-echo6m43"
WS_OPENAI_CRED = "synth-ws-openai-cred-bravo1234"
FOREIGN_ORG_CRED = "synth-foreign-org-cred-zulu8888"


def _detail_url(model_id) -> str:
    return f"/model-hub/custom-models/{model_id}/"


def _baseline_url(model_id) -> str:
    return f"/model-hub/custom_models/update-baseline/{model_id}/"


def _metric_url(model_id) -> str:
    return f"/model-hub/custom_models/update-metric/{model_id}/"


@pytest.fixture(autouse=True)
def _stub_clickhouse_volume_and_clear_context():
    clear_workspace_context()
    with patch("model_hub.views.custom_model.get_model_volume", return_value=(0, 0)):
        yield
    clear_workspace_context()


def _create_user(
    organization: Organization,
    *,
    org_role: str,
    org_level: int,
    workspaces: tuple[tuple[Workspace, str, int], ...] = (),
) -> User:
    user = User.objects.create_user(
        email=f"org-model-{uuid.uuid4().hex[:8]}@example.invalid",
        password=TEST_PASSWORD,
        name="Synthetic Workspace User",
        organization=organization,
        organization_role=org_role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    for workspace, ws_role, ws_level in workspaces:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": ws_role,
                "level": ws_level,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


def _jwt_client(
    user: User, organization: Organization, workspace: Workspace
) -> APIClient:
    """Authenticate via real JWT login and workspace selection headers."""
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": TEST_PASSWORD},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _api_key_client(
    user: User, organization: Organization, workspace: Workspace
) -> APIClient:
    """Authenticate via real OrgApiKey bound to ``workspace``."""
    clear_workspace_context()
    key = OrgApiKey.no_workspace_objects.create(
        name=f"Synthetic Key {uuid.uuid4().hex[:8]}",
        api_key=f"synth-api-{uuid.uuid4().hex}",
        secret_key=f"synth-secret-{uuid.uuid4().hex}",
        type="user",
        user=user,
        organization=organization,
        workspace=workspace,
        enabled=True,
    )
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
    )
    return client


def _create_custom_model(
    organization: Organization,
    *,
    workspace: Workspace | None,
    user: User,
    name: str,
    provider: str = "openai",
    key_config: dict | None = None,
    deleted: bool = False,
) -> CustomAIModel:
    clear_workspace_context()
    model = CustomAIModel.no_workspace_objects.create(
        user_model_id=name,
        provider=provider,
        input_token_cost=0.001,
        output_token_cost=0.002,
        organization=organization,
        workspace=workspace,
        user=user,
        key_config=key_config,
        deleted=deleted,
    )
    if workspace is None:
        CustomAIModel.all_objects.filter(pk=model.pk).update(workspace=None)
        model = CustomAIModel.all_objects.get(pk=model.pk)
        assert model.workspace_id is None
    return model


def _create_provider_key(
    organization: Organization,
    *,
    workspace: Workspace | None,
    user: User,
    provider: str,
    key: str,
) -> ApiKey:
    clear_workspace_context()
    api_key = ApiKey.no_workspace_objects.create(
        provider=provider,
        organization=organization,
        workspace=workspace,
        user=user,
        key=key,
    )
    if workspace is None:
        ApiKey.no_workspace_objects.filter(pk=api_key.pk).update(workspace=None)
        api_key.refresh_from_db()
        assert api_key.workspace_id is None
    return api_key


def _row_by_id(results: list[dict], model_id) -> dict:
    matches = [row for row in results if str(row["id"]) == str(model_id)]
    assert len(matches) == 1, f"Expected model {model_id} once, got {results}"
    return matches[0]


@pytest.fixture
def org_model_env():
    """Two organizations, default and non-default workspaces, org-level and
    workspace-owned custom models, and provider keys for fallback checks."""
    org = Organization.objects.create(name=f"Org A {uuid.uuid4().hex[:6]}")
    other_org = Organization.objects.create(name=f"Org B {uuid.uuid4().hex[:6]}")

    owner = _create_user(
        org,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
    )
    other_owner = _create_user(
        other_org,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
    )

    default_ws = Workspace.objects.create(
        name="Default Workspace",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    non_default_ws = Workspace.objects.create(
        name="Secondary Workspace",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    other_default_ws = Workspace.objects.create(
        name="Other Org Default",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_owner,
    )

    owner_org_membership = OrganizationMembership.no_workspace_objects.get(
        user=owner, organization=org
    )
    for ws in (default_ws, non_default_ws):
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=owner,
            workspace=ws,
            defaults={
                "role": OrganizationRoles.WORKSPACE_ADMIN,
                "level": Level.WORKSPACE_ADMIN,
                "organization_membership": owner_org_membership,
                "is_active": True,
            },
        )

    other_owner_membership = OrganizationMembership.no_workspace_objects.get(
        user=other_owner, organization=other_org
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=other_owner,
        workspace=other_default_ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "organization_membership": other_owner_membership,
            "is_active": True,
        },
    )

    # Non-default workspace user seated ONLY in non_default_ws.
    non_default_member = _create_user(
        org,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspaces=(
            (
                non_default_ws,
                OrganizationRoles.WORKSPACE_ADMIN,
                Level.WORKSPACE_ADMIN,
            ),
        ),
    )

    org_openai_model = _create_custom_model(
        org,
        workspace=None,
        user=owner,
        name=f"org-shared-openai-{uuid.uuid4().hex[:6]}",
        provider="openai",
        key_config={"key": ORG_OPENAI_CRED},
    )
    org_custom_model = _create_custom_model(
        org,
        workspace=None,
        user=owner,
        name=f"org-shared-custom-{uuid.uuid4().hex[:6]}",
        provider="custom",
        key_config={
            "api_base": ORG_CUSTOM_URL,
            "headers": {"Authorization": ORG_CUSTOM_TOKEN},
            "custom_provider": True,
        },
    )
    org_fallback_model = _create_custom_model(
        org,
        workspace=None,
        user=owner,
        name=f"org-shared-fallback-{uuid.uuid4().hex[:6]}",
        provider="openai",
        key_config=None,
    )
    deleted_org_model = _create_custom_model(
        org,
        workspace=None,
        user=owner,
        name=f"org-shared-deleted-{uuid.uuid4().hex[:6]}",
        provider="openai",
        key_config={"key": ORG_OPENAI_CRED},
        deleted=True,
    )

    default_ws_model = _create_custom_model(
        org,
        workspace=default_ws,
        user=owner,
        name=f"default-ws-model-{uuid.uuid4().hex[:6]}",
        provider="openai",
        key_config={"key": WS_OPENAI_CRED},
    )
    non_default_ws_model = _create_custom_model(
        org,
        workspace=non_default_ws,
        user=non_default_member,
        name=f"non-default-ws-model-{uuid.uuid4().hex[:6]}",
        provider="openai",
        key_config={"key": WS_OPENAI_CRED},
    )
    foreign_org_model = _create_custom_model(
        other_org,
        workspace=None,
        user=other_owner,
        name=f"foreign-org-model-{uuid.uuid4().hex[:6]}",
        provider="openai",
        key_config={"key": FOREIGN_ORG_CRED},
    )

    # Provider keys at org level and in both workspaces verify the settings
    # list never falls back to provider credentials for org-level models.
    _create_provider_key(
        org,
        workspace=None,
        user=owner,
        provider="openai",
        key=ORG_PROVIDER_KEY,
    )
    _create_provider_key(
        org,
        workspace=default_ws,
        user=owner,
        provider="openai",
        key=WS_PROVIDER_KEY,
    )
    _create_provider_key(
        org,
        workspace=non_default_ws,
        user=non_default_member,
        provider="openai",
        key=WS_PROVIDER_KEY,
    )

    return SimpleNamespace(
        org=org,
        other_org=other_org,
        owner=owner,
        other_owner=other_owner,
        non_default_member=non_default_member,
        default_ws=default_ws,
        non_default_ws=non_default_ws,
        other_default_ws=other_default_ws,
        org_openai_model=org_openai_model,
        org_custom_model=org_custom_model,
        org_fallback_model=org_fallback_model,
        deleted_org_model=deleted_org_model,
        default_ws_model=default_ws_model,
        non_default_ws_model=non_default_ws_model,
        foreign_org_model=foreign_org_model,
    )


def _assert_no_org_credentials_in_payload(payload) -> None:
    # The reply is masked to the last four characters of a key, so those four
    # are what must not appear. Each key's last four hold a letter outside a-f
    # (see the constants above): the ids in a payload are random hex and
    # timestamps, and a tail of hex digits turns up in them by chance.
    serialized = json.dumps(payload)
    for secret_fragment in (
        ORG_OPENAI_CRED,
        ORG_OPENAI_CRED[-4:],
        ORG_CUSTOM_URL,
        "org-endpoint.example",
        "org-query-secret-7777",
        ORG_CUSTOM_TOKEN,
        ORG_CUSTOM_TOKEN[-4:],
        ORG_PROVIDER_KEY,
        ORG_PROVIDER_KEY[-4:],
        WS_PROVIDER_KEY,
        WS_PROVIDER_KEY[-4:],
        "******",
        "********",
    ):
        assert secret_fragment not in serialized


def test_default_workspace_lists_org_models_read_only_without_credentials(
    org_model_env,
):
    """Default workspace lists org-level custom models read-only with no credentials."""
    env = org_model_env
    client = _jwt_client(env.owner, env.org, env.default_ws)

    full_resp = client.get(LIST_URL)
    assert full_resp.status_code == status.HTTP_200_OK, full_resp.data
    full_rows = full_resp.data["results"]
    full_ids = {str(row["id"]) for row in full_rows}

    for org_model in (
        env.org_openai_model,
        env.org_custom_model,
        env.org_fallback_model,
    ):
        row = _row_by_id(full_rows, org_model.id)
        assert row["read_only"] is True
        assert row["config_json"] is None
        _assert_no_org_credentials_in_payload(row)

    own_row = _row_by_id(full_rows, env.default_ws_model.id)
    assert own_row["read_only"] is False
    assert own_row["config_json"] == {"key": "synt******1234"}

    assert str(env.non_default_ws_model.id) not in full_ids
    assert str(env.foreign_org_model.id) not in full_ids
    assert str(env.deleted_org_model.id) not in full_ids

    simple_resp = client.get(SIMPLIFIED_LIST_URL)
    assert simple_resp.status_code == status.HTTP_200_OK, simple_resp.data
    simple_rows = simple_resp.data["results"]
    simple_ids = {str(row["id"]) for row in simple_rows}
    assert _row_by_id(simple_rows, env.org_openai_model.id)["read_only"] is True
    assert _row_by_id(simple_rows, env.org_custom_model.id)["read_only"] is True
    assert _row_by_id(simple_rows, env.org_fallback_model.id)["read_only"] is True
    assert _row_by_id(simple_rows, env.default_ws_model.id)["read_only"] is False
    assert str(env.non_default_ws_model.id) not in simple_ids
    assert str(env.foreign_org_model.id) not in simple_ids
    assert str(env.deleted_org_model.id) not in simple_ids

    detail_resp = client.get(_detail_url(env.org_openai_model.id))
    assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.data
    assert detail_resp.data["read_only"] is True
    assert detail_resp.data["config_json"] is None
    _assert_no_org_credentials_in_payload(detail_resp.data)

    foreign_detail = client.get(_detail_url(env.foreign_org_model.id))
    assert foreign_detail.status_code == status.HTTP_404_NOT_FOUND


def test_non_default_workspace_lists_org_models_read_only_without_credentials(
    org_model_env,
):
    """Non-default workspace lists org-level models read-only with no credentials."""
    env = org_model_env
    client = _jwt_client(env.non_default_member, env.org, env.non_default_ws)

    full_resp = client.get(LIST_URL)
    assert full_resp.status_code == status.HTTP_200_OK, full_resp.data
    full_rows = full_resp.data["results"]
    full_ids = {str(row["id"]) for row in full_rows}

    for org_model in (
        env.org_openai_model,
        env.org_custom_model,
        env.org_fallback_model,
    ):
        row = _row_by_id(full_rows, org_model.id)
        assert row["read_only"] is True
        assert row["config_json"] is None
        _assert_no_org_credentials_in_payload(row)

    own_row = _row_by_id(full_rows, env.non_default_ws_model.id)
    assert own_row["read_only"] is False
    assert own_row["config_json"] == {"key": "synt******1234"}

    assert str(env.default_ws_model.id) not in full_ids
    assert str(env.foreign_org_model.id) not in full_ids
    assert str(env.deleted_org_model.id) not in full_ids

    simple_resp = client.get(SIMPLIFIED_LIST_URL)
    assert simple_resp.status_code == status.HTTP_200_OK, simple_resp.data
    simple_rows = simple_resp.data["results"]
    simple_ids = {str(row["id"]) for row in simple_rows}
    assert _row_by_id(simple_rows, env.org_openai_model.id)["read_only"] is True
    assert _row_by_id(simple_rows, env.org_custom_model.id)["read_only"] is True
    assert _row_by_id(simple_rows, env.org_fallback_model.id)["read_only"] is True
    assert _row_by_id(simple_rows, env.non_default_ws_model.id)["read_only"] is False
    assert str(env.default_ws_model.id) not in simple_ids
    assert str(env.foreign_org_model.id) not in simple_ids
    assert str(env.deleted_org_model.id) not in simple_ids

    detail_resp = client.get(_detail_url(env.org_custom_model.id))
    assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.data
    assert detail_resp.data["read_only"] is True
    assert detail_resp.data["config_json"] is None
    _assert_no_org_credentials_in_payload(detail_resp.data)

    sibling_detail = client.get(_detail_url(env.default_ws_model.id))
    assert sibling_detail.status_code == status.HTTP_404_NOT_FOUND
    foreign_detail = client.get(_detail_url(env.foreign_org_model.id))
    assert foreign_detail.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize("workspace_kind", ["default", "non_default"])
def test_model_picker_offers_an_org_level_custom_model_in_every_workspace(
    org_model_env, workspace_kind
):
    """No provider key is saved for the model's provider: its own row makes it
    available, in the default workspace and in any other one."""
    env = org_model_env
    workspace = env.default_ws if workspace_kind == "default" else env.non_default_ws
    client = _jwt_client(env.owner, env.org, workspace)

    resp = client.get(MODELS_LIST_URL, {"name": env.org_custom_model.user_model_id})

    assert resp.status_code == status.HTTP_200_OK, resp.data
    (row,) = resp.data["results"]
    assert row["model_name"] == env.org_custom_model.user_model_id
    assert row["is_available"] is True


def test_model_picker_ignores_custom_models_of_a_sibling_workspace(org_model_env):
    """A custom model is available only by name in its own workspace and never
    marks built-in models of that provider available in any workspace."""
    env = org_model_env
    custom_name = f"default-ws-claude-{uuid.uuid4().hex[:6]}"
    _create_custom_model(
        env.org,
        workspace=env.default_ws,
        user=env.owner,
        name=custom_name,
        provider="anthropic",
        key_config={"key": WS_OPENAI_CRED},
    )

    default_client = _jwt_client(env.owner, env.org, env.default_ws)
    non_default_client = _jwt_client(env.owner, env.org, env.non_default_ws)

    own_resp = default_client.get(MODELS_LIST_URL, {"name": custom_name})
    assert own_resp.status_code == status.HTTP_200_OK, own_resp.data
    (own_row,) = own_resp.data["results"]
    assert own_row["model_name"] == custom_name
    assert own_row["is_available"] is True

    sibling_resp = non_default_client.get(MODELS_LIST_URL, {"name": custom_name})
    assert sibling_resp.status_code == status.HTTP_200_OK, sibling_resp.data
    assert sibling_resp.data["results"] == []

    def builtin_availability(client):
        resp = client.get(MODELS_LIST_URL, {"search": "anthropic/claude"})
        assert resp.status_code == status.HTTP_200_OK, resp.data
        return {
            row["is_available"]
            for row in resp.data["results"]
            if row["providers"] == "anthropic" and row["model_name"] != custom_name
        }

    assert builtin_availability(default_client) == {False}
    assert builtin_availability(non_default_client) == {False}


@pytest.mark.parametrize("workspace_kind", ["default", "non_default"])
def test_org_api_key_lists_org_models_read_only_and_isolates_foreign_orgs(
    org_model_env, workspace_kind
):
    """OrgApiKey requests in default and non-default workspaces match JWT listing."""
    env = org_model_env
    if workspace_kind == "default":
        client = _api_key_client(env.owner, env.org, env.default_ws)
        own_model = env.default_ws_model
        sibling_model = env.non_default_ws_model
    else:
        client = _api_key_client(env.non_default_member, env.org, env.non_default_ws)
        own_model = env.non_default_ws_model
        sibling_model = env.default_ws_model

    full_resp = client.get(LIST_URL)
    assert full_resp.status_code == status.HTTP_200_OK, full_resp.data
    full_rows = full_resp.data["results"]
    full_ids = {str(row["id"]) for row in full_rows}

    org_row = _row_by_id(full_rows, env.org_openai_model.id)
    assert org_row["read_only"] is True
    assert org_row["config_json"] is None
    _assert_no_org_credentials_in_payload(org_row)

    own_row = _row_by_id(full_rows, own_model.id)
    assert own_row["read_only"] is False
    assert own_row["config_json"] == {"key": "synt******1234"}
    assert str(sibling_model.id) not in full_ids
    assert str(env.foreign_org_model.id) not in full_ids

    simple_resp = client.get(SIMPLIFIED_LIST_URL)
    assert simple_resp.status_code == status.HTTP_200_OK, simple_resp.data
    assert (
        _row_by_id(simple_resp.data["results"], env.org_openai_model.id)["read_only"]
        is True
    )

    foreign_client = _api_key_client(
        env.other_owner, env.other_org, env.other_default_ws
    )
    foreign_list = foreign_client.get(LIST_URL)
    assert foreign_list.status_code == status.HTTP_200_OK, foreign_list.data
    foreign_ids = {str(row["id"]) for row in foreign_list.data["results"]}
    assert str(env.foreign_org_model.id) in foreign_ids
    assert str(env.org_openai_model.id) not in foreign_ids
    assert str(env.org_custom_model.id) not in foreign_ids


@pytest.mark.parametrize("workspace_kind", ["default", "non_default"])
def test_org_models_are_read_only_on_all_write_and_edit_endpoints(
    org_model_env, workspace_kind
):
    """Workspace requests cannot inspect edit credentials, update, or delete
    organization-level custom models, while own workspace models stay editable."""
    env = org_model_env
    if workspace_kind == "default":
        client = _jwt_client(env.owner, env.org, env.default_ws)
        own_model = env.default_ws_model
        active_ws = env.default_ws
    else:
        client = _jwt_client(env.non_default_member, env.org, env.non_default_ws)
        own_model = env.non_default_ws_model
        active_ws = env.non_default_ws

    org_model = env.org_openai_model
    original_name = org_model.user_model_id

    clear_workspace_context()
    ai_model = AIModel.objects.create(
        id=org_model.id,
        user_model_id=f"ai-{org_model.user_model_id}",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        organization=env.org,
        workspace=active_ws,
    )
    metric = Metric.objects.create(
        name="synthetic-metric",
        text_prompt="Score output.",
        model=ai_model,
        metric_type=Metric.MetricTypes.WHOLE_USER_OUTPUT,
        used_in=Metric.UsedIn.MODEL,
        datasets=[],
    )

    edit_get = client.get(f"{EDIT_URL}?id={org_model.id}")
    assert edit_get.status_code == status.HTTP_403_FORBIDDEN, edit_get.data
    assert ORG_LEVEL_CUSTOM_MODEL_READ_ONLY_MESSAGE in str(edit_get.data)
    _assert_no_org_credentials_in_payload(edit_get.data)

    with patch("model_hub.views.custom_model.validate_model_working") as mock_validate:
        edit_patch = client.patch(
            EDIT_URL,
            {
                "id": str(org_model.id),
                "model_name": "renamed-org-model",
                "input_token_cost": 0.99,
                "config_json": {"key": "synth-replaced-cred-0000"},
            },
            format="json",
        )
        assert edit_patch.status_code == status.HTTP_403_FORBIDDEN, edit_patch.data
        mock_validate.assert_not_called()

    details_post = client.post(
        _detail_url(org_model.id),
        {"model_name": "renamed-via-details", "input_token_cost": 0.5},
        format="json",
    )
    assert details_post.status_code == status.HTTP_403_FORBIDDEN, details_post.data

    baseline_post = client.post(
        _baseline_url(org_model.id),
        {"environment": "Production", "model_version": "v1"},
        format="json",
    )
    assert baseline_post.status_code == status.HTTP_403_FORBIDDEN, baseline_post.data

    metric_post = client.post(
        _metric_url(org_model.id),
        {"metric_id": str(metric.id)},
        format="json",
    )
    assert metric_post.status_code == status.HTTP_403_FORBIDDEN, metric_post.data

    delete_single = client.delete(
        DELETE_URL,
        {"ids": [str(org_model.id)]},
        format="json",
    )
    assert delete_single.status_code == status.HTTP_403_FORBIDDEN, delete_single.data

    delete_mixed = client.delete(
        DELETE_URL,
        {"ids": [str(own_model.id), str(org_model.id)]},
        format="json",
    )
    assert delete_mixed.status_code == status.HTTP_403_FORBIDDEN, delete_mixed.data

    refreshed_org = CustomAIModel.no_workspace_objects.get(id=org_model.id)
    assert refreshed_org.workspace_id is None
    assert refreshed_org.user_model_id == original_name
    assert refreshed_org.input_token_cost == 0.001
    assert refreshed_org.actual_json == {"key": ORG_OPENAI_CRED}
    assert refreshed_org.baseline_model_environment is None
    assert refreshed_org.default_metric_id is None
    assert refreshed_org.deleted is False

    refreshed_own = CustomAIModel.no_workspace_objects.get(id=own_model.id)
    assert refreshed_own.deleted is False

    # Positive control: the workspace's own custom model remains editable.
    own_edit_get = client.get(f"{EDIT_URL}?id={own_model.id}")
    assert own_edit_get.status_code == status.HTTP_200_OK, own_edit_get.data
    own_update = client.post(
        _detail_url(own_model.id),
        {"input_token_cost": 0.05},
        format="json",
    )
    assert own_update.status_code == status.HTTP_200_OK, own_update.data
    own_delete = client.delete(
        DELETE_URL,
        {"ids": [str(own_model.id)]},
        format="json",
    )
    assert own_delete.status_code == status.HTTP_200_OK, own_delete.data
    clear_workspace_context()
    assert CustomAIModel.all_objects.get(id=own_model.id).deleted is True


def test_no_workspace_member_still_lists_zero_models_even_with_org_models(
    org_model_env,
):
    """Preserves no-workspace isolation: a member without a workspace lists no
    custom models, while an org admin without a workspace lists org models."""
    env = org_model_env
    unbound_member = _create_user(
        env.org,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
    )
    org_admin = _create_user(
        env.org,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
    )

    def _call(view, path, actor):
        clear_workspace_context()
        request = APIRequestFactory().get(path)
        request.organization = env.org
        request.workspace = None
        force_authenticate(request, user=actor)
        set_workspace_context(workspace=None, organization=env.org, user=actor)
        try:
            return view(request)
        finally:
            clear_workspace_context()

    member_full = _call(CustomAIModelView.as_view(), LIST_URL, unbound_member)
    member_simple = _call(
        CustomAIModelListView.as_view(), SIMPLIFIED_LIST_URL, unbound_member
    )
    assert member_full.status_code == status.HTTP_200_OK
    assert member_full.data["results"] == []
    assert member_simple.status_code == status.HTTP_200_OK
    assert member_simple.data["results"] == []

    admin_full = _call(CustomAIModelView.as_view(), LIST_URL, org_admin)
    assert admin_full.status_code == status.HTTP_200_OK
    admin_ids = {str(row["id"]) for row in admin_full.data["results"]}
    assert str(env.org_openai_model.id) in admin_ids
    assert str(env.default_ws_model.id) in admin_ids
    assert str(env.non_default_ws_model.id) in admin_ids
    admin_org_row = _row_by_id(admin_full.data["results"], env.org_openai_model.id)
    assert admin_org_row["read_only"] is False


def test_the_credential_check_ignores_digits_that_ids_contain_by_chance():
    # Ids are random hex, so a run of digits like a key's last four characters
    # turns up in them now and then; that is not a leak.
    ids = [
        "00009876-0000-0000-0000-000000004321",
        "00005678-0000-0000-0000-000000006543",
    ]
    _assert_no_org_credentials_in_payload({"results": [{"id": i} for i in ids]})


@pytest.mark.parametrize(
    "leaked",
    [
        ORG_OPENAI_CRED[-4:],
        ORG_PROVIDER_KEY[-4:],
        WS_PROVIDER_KEY[-4:],
        ORG_CUSTOM_TOKEN[-4:],
    ],
)
def test_the_credential_check_still_sees_a_masked_key_tail(leaked):
    with pytest.raises(AssertionError):
        _assert_no_org_credentials_in_payload({"api_key": f"****{leaked}"})
