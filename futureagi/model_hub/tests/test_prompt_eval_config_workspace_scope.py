import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import (
    PromptEvalConfig,
    PromptTemplate,
    PromptVersion,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

_PASSWORD = "testpassword123"
_PRIVATE_WS_B_CRITERIA = "PRIVATE_WS_B_SECRET_RUBRIC"
_OTHER_ORG_CRITERIA = "OTHER_ORG_SECRET_RUBRIC"


def _create_user(
    organization,
    *,
    email_prefix,
    name,
    org_role,
    org_level,
    workspace=None,
    workspace_role=None,
    workspace_level=None,
):
    user = User.objects.create_user(
        email=f"{email_prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=_PASSWORD,
        name=name,
        organization=organization,
        organization_role=org_role,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": org_role,
            "level": org_level,
            "is_active": True,
        },
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": workspace_role,
                "level": workspace_level,
                "organization_membership": org_membership,
                "is_active": True,
            },
        )
    return user


def _jwt_client(user, organization, workspace):
    client = APIClient()
    login_resp = client.post(
        "/accounts/token/",
        {"email": user.email, "password": _PASSWORD},
        format="json",
    )
    assert login_resp.status_code == status.HTTP_200_OK, login_resp.content
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login_resp.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _create_eval_template(
    *,
    name,
    owner,
    organization=None,
    workspace=None,
    criteria="standard-criteria",
):
    clear_workspace_context()
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        description="",
        owner=owner,
        organization=organization,
        workspace=workspace,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "criteria": criteria,
            "required_keys": ["output"],
        },
        eval_tags=["llm"],
    )


def _eval_payload(eval_template, binding_name, *, user_eval_id=None):
    payload = {
        "id": str(eval_template.id),
        "name": binding_name,
        "mapping": {"output": "model_output"},
        "config": {},
    }
    if user_eval_id is not None:
        payload["user_eval_id"] = str(user_eval_id)
    return payload


@pytest.fixture
def eval_scope_env(db):
    clear_workspace_context()
    org = Organization.objects.create(name="Prompt Eval Scope Org")
    owner = _create_user(
        org,
        email_prefix="eval-scope-owner",
        name="Org Owner",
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
    owner_org_membership = OrganizationMembership.no_workspace_objects.get(
        user=owner, organization=org
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner,
        workspace=default_ws,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        organization_membership=owner_org_membership,
        is_active=True,
    )
    workspace_a = Workspace.objects.create(
        name="Workspace Alpha",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    workspace_b = Workspace.objects.create(
        name="Workspace Beta",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    member_a = _create_user(
        org,
        email_prefix="eval-scope-member-a",
        name="Workspace A Member",
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace_a,
        workspace_role=OrganizationRoles.WORKSPACE_MEMBER,
        workspace_level=Level.WORKSPACE_MEMBER,
    )

    other_org = Organization.objects.create(name="Other Eval Scope Org")
    other_owner = _create_user(
        other_org,
        email_prefix="eval-scope-other-owner",
        name="Other Owner",
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
    )
    other_ws = Workspace.objects.create(
        name="Other Org Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_owner,
    )

    clear_workspace_context()
    prompt_a = PromptTemplate.no_workspace_objects.create(
        name="Workspace A Prompt",
        organization=org,
        workspace=workspace_a,
        created_by=member_a,
    )
    PromptVersion.no_workspace_objects.create(
        original_template=prompt_a,
        template_version="v1",
        prompt_config_snapshot={
            "messages": [],
            "configuration": {"model_detail": {"type": "chat"}},
        },
        variable_names={"input": ["hello"]},
        output=["world"],
        is_draft=True,
    )
    prompt_default = PromptTemplate.no_workspace_objects.create(
        name="Default Workspace Prompt",
        organization=org,
        workspace=default_ws,
        created_by=owner,
    )

    eval_a = _create_eval_template(
        name="ws-a-custom-eval",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=workspace_a,
        criteria="ws-a-criteria",
    )
    eval_b = _create_eval_template(
        name="ws-b-private-eval",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=workspace_b,
        criteria=_PRIVATE_WS_B_CRITERIA,
    )
    eval_default = _create_eval_template(
        name="default-ws-custom-eval",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=default_ws,
        criteria="default-ws-criteria",
    )
    eval_legacy_null = _create_eval_template(
        name="legacy-null-ws-eval",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=None,
        criteria="legacy-null-criteria",
    )
    assert eval_legacy_null.workspace_id is None

    eval_system = _create_eval_template(
        name="system-shared-eval",
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=None,
        criteria="system-criteria",
    )
    assert eval_system.workspace_id is None

    eval_other_org = _create_eval_template(
        name="other-org-custom-eval",
        owner=OwnerChoices.USER.value,
        organization=other_org,
        workspace=other_ws,
        criteria=_OTHER_ORG_CRITERIA,
    )
    eval_deleted = _create_eval_template(
        name="ws-a-deleted-eval",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=workspace_a,
        criteria="deleted-criteria",
    )
    eval_deleted.delete()

    clear_workspace_context()
    return {
        "org": org,
        "owner": owner,
        "member_a": member_a,
        "default_ws": default_ws,
        "workspace_a": workspace_a,
        "workspace_b": workspace_b,
        "prompt_a": prompt_a,
        "prompt_default": prompt_default,
        "eval_a": eval_a,
        "eval_b": eval_b,
        "eval_default": eval_default,
        "eval_legacy_null": eval_legacy_null,
        "eval_system": eval_system,
        "eval_other_org": eval_other_org,
        "eval_deleted": eval_deleted,
    }


@pytest.mark.django_db
def test_member_cannot_save_sibling_workspace_evaluator_on_create(eval_scope_env):
    env = eval_scope_env
    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])
    prompt_a = env["prompt_a"]
    eval_b = env["eval_b"]

    save_resp = client.post(
        f"/model-hub/prompt-templates/{prompt_a.id}/update-evaluation-configs/",
        data=_eval_payload(eval_b, "cross_ws_attempt"),
        format="json",
    )

    assert save_resp.status_code == status.HTTP_400_BAD_REQUEST, save_resp.content
    expected_error = f"Evaluation template with ID {eval_b.id} does not exist."
    assert expected_error in str(save_resp.json())
    assert _PRIVATE_WS_B_CRITERIA not in save_resp.content.decode()
    assert not PromptEvalConfig.no_workspace_objects.filter(
        prompt_template=prompt_a,
    ).exists()

    read_resp = client.get(
        f"/model-hub/prompt-templates/{prompt_a.id}/evaluation-configs/"
    )
    assert read_resp.status_code == status.HTTP_200_OK, read_resp.content
    assert read_resp.json()["result"]["evaluation_configs"] == []
    assert _PRIVATE_WS_B_CRITERIA not in read_resp.content.decode()


@pytest.mark.django_db
def test_member_cannot_swap_existing_eval_config_to_sibling_workspace_evaluator(
    eval_scope_env,
):
    env = eval_scope_env
    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])
    prompt_a = env["prompt_a"]
    eval_a = env["eval_a"]
    eval_b = env["eval_b"]

    create_resp = client.post(
        f"/model-hub/prompt-templates/{prompt_a.id}/update-evaluation-configs/",
        data=_eval_payload(eval_a, "own_binding"),
        format="json",
    )
    assert create_resp.status_code == status.HTTP_200_OK, create_resp.content
    binding_id = create_resp.json()["result"]["prompt_eval_config_id"]

    swap_resp = client.post(
        f"/model-hub/prompt-templates/{prompt_a.id}/update-evaluation-configs/",
        data=_eval_payload(eval_b, "own_binding", user_eval_id=binding_id),
        format="json",
    )

    assert swap_resp.status_code == status.HTTP_400_BAD_REQUEST, swap_resp.content
    binding = PromptEvalConfig.no_workspace_objects.get(id=binding_id)
    assert binding.eval_template_id == eval_a.id

    read_resp = client.get(
        f"/model-hub/prompt-templates/{prompt_a.id}/evaluation-configs/"
    )
    assert read_resp.status_code == status.HTTP_200_OK, read_resp.content
    configs = read_resp.json()["result"]["evaluation_configs"]
    assert len(configs) == 1
    assert configs[0]["eval_template_id"] == str(eval_a.id)
    assert _PRIVATE_WS_B_CRITERIA not in read_resp.content.decode()


@pytest.mark.django_db
def test_member_can_save_and_read_own_workspace_and_system_evaluators(eval_scope_env):
    env = eval_scope_env
    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])
    prompt_a = env["prompt_a"]
    eval_a = env["eval_a"]
    eval_system = env["eval_system"]

    own_resp = client.post(
        f"/model-hub/prompt-templates/{prompt_a.id}/update-evaluation-configs/",
        data=_eval_payload(eval_a, "ws_a_binding"),
        format="json",
    )
    assert own_resp.status_code == status.HTTP_200_OK, own_resp.content

    sys_resp = client.post(
        f"/model-hub/prompt-templates/{prompt_a.id}/update-evaluation-configs/",
        data=_eval_payload(eval_system, "system_binding"),
        format="json",
    )
    assert sys_resp.status_code == status.HTTP_200_OK, sys_resp.content

    read_resp = client.get(
        f"/model-hub/prompt-templates/{prompt_a.id}/evaluation-configs/"
    )
    assert read_resp.status_code == status.HTTP_200_OK, read_resp.content
    configs = read_resp.json()["result"]["evaluation_configs"]
    by_name = {row["name"]: row for row in configs}
    assert set(by_name.keys()) == {"ws_a_binding", "system_binding"}
    assert by_name["ws_a_binding"]["eval_template_id"] == str(eval_a.id)
    assert by_name["ws_a_binding"]["config"]["criteria"] == "ws-a-criteria"
    assert by_name["system_binding"]["eval_template_id"] == str(eval_system.id)
    assert by_name["system_binding"]["config"]["criteria"] == "system-criteria"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "eval_key",
    ["eval_default", "eval_legacy_null", "eval_other_org", "eval_deleted"],
)
def test_non_default_workspace_member_cannot_attach_out_of_scope_evaluator(
    eval_scope_env, eval_key
):
    env = eval_scope_env
    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])
    prompt_a = env["prompt_a"]
    target_eval = env[eval_key]

    response = client.post(
        f"/model-hub/prompt-templates/{prompt_a.id}/update-evaluation-configs/",
        data=_eval_payload(target_eval, f"attempt_{eval_key}"),
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert _OTHER_ORG_CRITERIA not in response.content.decode()
    assert not PromptEvalConfig.no_workspace_objects.filter(
        prompt_template=prompt_a,
    ).exists()


@pytest.mark.django_db
def test_default_workspace_caller_sees_default_and_legacy_but_not_private_workspace(
    eval_scope_env,
):
    env = eval_scope_env
    client = _jwt_client(env["owner"], env["org"], env["default_ws"])
    prompt_default = env["prompt_default"]
    eval_default = env["eval_default"]
    eval_legacy_null = env["eval_legacy_null"]
    eval_b = env["eval_b"]

    default_resp = client.post(
        f"/model-hub/prompt-templates/{prompt_default.id}/update-evaluation-configs/",
        data=_eval_payload(eval_default, "default_binding"),
        format="json",
    )
    assert default_resp.status_code == status.HTTP_200_OK, default_resp.content

    legacy_resp = client.post(
        f"/model-hub/prompt-templates/{prompt_default.id}/update-evaluation-configs/",
        data=_eval_payload(eval_legacy_null, "legacy_binding"),
        format="json",
    )
    assert legacy_resp.status_code == status.HTTP_200_OK, legacy_resp.content

    private_resp = client.post(
        f"/model-hub/prompt-templates/{prompt_default.id}/update-evaluation-configs/",
        data=_eval_payload(eval_b, "private_ws_b_binding"),
        format="json",
    )
    assert private_resp.status_code == status.HTTP_400_BAD_REQUEST, private_resp.content

    read_resp = client.get(
        f"/model-hub/prompt-templates/{prompt_default.id}/evaluation-configs/"
    )
    assert read_resp.status_code == status.HTTP_200_OK, read_resp.content
    returned_ids = {
        row["eval_template_id"]
        for row in read_resp.json()["result"]["evaluation_configs"]
    }
    assert returned_ids == {str(eval_default.id), str(eval_legacy_null.id)}
    assert _PRIVATE_WS_B_CRITERIA not in read_resp.content.decode()


@pytest.mark.django_db
def test_read_and_run_endpoints_hide_preexisting_cross_workspace_eval_config(
    eval_scope_env,
):
    env = eval_scope_env
    prompt_a = env["prompt_a"]
    eval_a = env["eval_a"]
    eval_b = env["eval_b"]

    own_config = PromptEvalConfig.no_workspace_objects.create(
        name="ws_a_existing",
        prompt_template=prompt_a,
        eval_template=eval_a,
        mapping={"output": "model_output"},
        config={},
    )
    cross_ws_config = PromptEvalConfig.no_workspace_objects.create(
        name="ws_b_leaked",
        prompt_template=prompt_a,
        eval_template=eval_b,
        mapping={"output": "model_output"},
        config={},
    )

    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])

    configs_resp = client.get(
        f"/model-hub/prompt-templates/{prompt_a.id}/evaluation-configs/"
    )
    assert configs_resp.status_code == status.HTTP_200_OK, configs_resp.content
    config_rows = configs_resp.json()["result"]["evaluation_configs"]
    assert [row["id"] for row in config_rows] == [str(own_config.id)]
    assert _PRIVATE_WS_B_CRITERIA not in configs_resp.content.decode()

    evals_resp = client.get(
        f"/model-hub/prompt-templates/{prompt_a.id}/evaluations/",
        {"versions": '["v1"]'},
    )
    assert evals_resp.status_code == status.HTTP_200_OK, evals_resp.content
    eval_names = evals_resp.json()["result"]["v1"]["eval_names"]
    assert [str(row["id"]) for row in eval_names] == [str(own_config.id)]
    assert _PRIVATE_WS_B_CRITERIA not in evals_resp.content.decode()

    run_resp = client.post(
        f"/model-hub/prompt-templates/{prompt_a.id}/run-evals-on-multiple-versions/",
        data={
            "version_to_run": ["v1"],
            "prompt_eval_config_ids": [str(cross_ws_config.id)],
        },
        format="json",
    )
    assert run_resp.status_code == status.HTTP_400_BAD_REQUEST, run_resp.content
    assert "do not exist for this prompt template" in str(run_resp.json())


@pytest.mark.django_db
def test_org_owner_without_workspace_header_cannot_bind_or_read_other_workspace_eval(
    eval_scope_env,
):
    env = eval_scope_env
    prompt_a = env["prompt_a"]
    eval_a = env["eval_a"]
    eval_b = env["eval_b"]

    clear_workspace_context()
    owner_client = APIClient()
    owner_client.force_authenticate(user=env["owner"])

    cross_resp = owner_client.post(
        f"/model-hub/prompt-templates/{prompt_a.id}/update-evaluation-configs/",
        data=_eval_payload(eval_b, "owner_cross_ws_attempt"),
        format="json",
    )
    assert cross_resp.status_code == status.HTTP_400_BAD_REQUEST, cross_resp.content

    same_ws_resp = owner_client.post(
        f"/model-hub/prompt-templates/{prompt_a.id}/update-evaluation-configs/",
        data=_eval_payload(eval_a, "owner_same_ws_binding"),
        format="json",
    )
    assert same_ws_resp.status_code == status.HTTP_200_OK, same_ws_resp.content

    PromptEvalConfig.no_workspace_objects.create(
        name="legacy_cross_ws_row",
        prompt_template=prompt_a,
        eval_template=eval_b,
        mapping={"output": "model_output"},
        config={},
    )

    read_resp = owner_client.get(
        f"/model-hub/prompt-templates/{prompt_a.id}/evaluation-configs/"
    )
    assert read_resp.status_code == status.HTTP_200_OK, read_resp.content
    configs = read_resp.json()["result"]["evaluation_configs"]
    assert [row["eval_template_id"] for row in configs] == [str(eval_a.id)]
    assert _PRIVATE_WS_B_CRITERIA not in read_resp.content.decode()
