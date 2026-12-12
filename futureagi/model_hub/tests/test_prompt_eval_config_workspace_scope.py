import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.eval_groups import EvalGroup
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import (
    PromptEvalConfig,
    PromptTemplate,
    PromptVersion,
)
from model_hub.services.eval_group import apply_eval_group_to_prompt_template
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


def _jwt_client_without_workspace_header(user, organization):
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
    prompt_a_v1 = PromptVersion.no_workspace_objects.create(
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
    prompt_legacy_null = PromptTemplate.no_workspace_objects.create(
        name="Legacy Null Workspace Prompt",
        organization=org,
        workspace=None,
        created_by=owner,
    )
    assert prompt_legacy_null.workspace_id is None
    PromptVersion.no_workspace_objects.create(
        original_template=prompt_legacy_null,
        template_version="v1",
        prompt_config_snapshot={
            "messages": [],
            "configuration": {"model_detail": {"type": "chat"}},
        },
        variable_names={"input": ["hello"]},
        output=["world"],
        is_draft=True,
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
        "prompt_a_v1": prompt_a_v1,
        "prompt_default": prompt_default,
        "prompt_legacy_null": prompt_legacy_null,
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
    expected_error = f"Evaluation template with ID {eval_b.id} does not exist."
    assert expected_error in str(swap_resp.json())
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
    expected_error = f"Evaluation template with ID {target_eval.id} does not exist."
    assert expected_error in str(response.json())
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
    expected_error = f"Evaluation template with ID {eval_b.id} does not exist."
    assert expected_error in str(private_resp.json())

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
    assert str(cross_ws_config.id) in str(run_resp.json())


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
    expected_error = f"Evaluation template with ID {eval_b.id} does not exist."
    assert expected_error in str(cross_resp.json())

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


@pytest.mark.django_db
def test_apply_eval_group_does_not_bind_or_return_other_workspace_evaluator(
    eval_scope_env,
):
    env = eval_scope_env
    clear_workspace_context()
    sample_group_b = EvalGroup.no_workspace_objects.create(
        name="ws_b_sample_group",
        description="Sample group holding another workspace evaluator",
        organization=env["org"],
        workspace=env["workspace_b"],
        created_by=env["owner"],
        is_sample=True,
    )
    sample_group_b.eval_templates.add(env["eval_b"], env["eval_system"])

    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])
    prompt_a = env["prompt_a"]

    apply_resp = client.post(
        "/model-hub/eval-groups/apply-eval-group/",
        data={
            "eval_group_id": str(sample_group_b.id),
            "page_id": "PROMPT",
            "filters": {"prompt_template_id": str(prompt_a.id)},
            "mapping": {"output": "model_output"},
        },
        format="json",
    )

    assert apply_resp.status_code == status.HTTP_200_OK, apply_resp.content
    rows = apply_resp.json()["result"]
    assert [row["eval_template_id"] for row in rows] == [str(env["eval_system"].id)]
    assert _PRIVATE_WS_B_CRITERIA not in apply_resp.content.decode()
    assert not PromptEvalConfig.no_workspace_objects.filter(
        prompt_template=prompt_a,
        eval_template=env["eval_b"],
    ).exists()
    assert PromptEvalConfig.no_workspace_objects.filter(
        prompt_template=prompt_a,
        eval_template=env["eval_system"],
        deleted=False,
    ).exists()


@pytest.mark.django_db
def test_apply_eval_group_from_non_default_workspace_skips_legacy_null_evaluator(
    eval_scope_env,
):
    env = eval_scope_env
    clear_workspace_context()
    group_a = EvalGroup.no_workspace_objects.create(
        name="ws_a_legacy_eval_group",
        description="Workspace A group with a legacy null-workspace evaluator",
        organization=env["org"],
        workspace=env["workspace_a"],
        created_by=env["member_a"],
        is_sample=False,
    )
    group_a.eval_templates.add(env["eval_a"], env["eval_legacy_null"])

    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])
    prompt_a = env["prompt_a"]

    apply_resp = client.post(
        "/model-hub/eval-groups/apply-eval-group/",
        data={
            "eval_group_id": str(group_a.id),
            "page_id": "PROMPT",
            "filters": {"prompt_template_id": str(prompt_a.id)},
            "mapping": {"output": "model_output"},
        },
        format="json",
    )

    assert apply_resp.status_code == status.HTTP_200_OK, apply_resp.content
    rows = apply_resp.json()["result"]
    assert [row["eval_template_id"] for row in rows] == [str(env["eval_a"].id)]
    assert not PromptEvalConfig.no_workspace_objects.filter(
        prompt_template=prompt_a,
        eval_template=env["eval_legacy_null"],
    ).exists()
    assert PromptEvalConfig.no_workspace_objects.filter(
        prompt_template=prompt_a,
        eval_template=env["eval_a"],
        deleted=False,
    ).exists()


@pytest.mark.django_db
def test_member_cannot_edit_delete_or_collide_with_hidden_cross_workspace_binding(
    eval_scope_env,
):
    env = eval_scope_env
    prompt_a = env["prompt_a"]
    eval_a = env["eval_a"]
    eval_b = env["eval_b"]
    hidden_name = "ws_b_hidden_binding"

    hidden_binding = PromptEvalConfig.no_workspace_objects.create(
        name=hidden_name,
        prompt_template=prompt_a,
        eval_template=eval_b,
        mapping={"output": "model_output"},
        config={},
    )

    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])
    base = f"/model-hub/prompt-templates/{prompt_a.id}"
    hidden_id = hidden_binding.id
    expected_missing = f"Evaluation config with ID {hidden_id} does not exist."

    edit_resp = client.post(
        f"{base}/update-evaluation-configs/",
        data=_eval_payload(eval_a, "rebound_name", user_eval_id=hidden_id),
        format="json",
    )
    assert edit_resp.status_code == status.HTTP_400_BAD_REQUEST, edit_resp.content
    assert expected_missing in str(edit_resp.json())
    assert _PRIVATE_WS_B_CRITERIA not in edit_resp.content.decode()
    hidden_binding.refresh_from_db()
    assert hidden_binding.eval_template_id == eval_b.id
    assert hidden_binding.name == hidden_name

    del_resp = client.delete(f"{base}/delete-evaluation-config/?id={hidden_id}")
    assert del_resp.status_code == status.HTTP_400_BAD_REQUEST, del_resp.content
    assert expected_missing in str(del_resp.json())
    assert _PRIVATE_WS_B_CRITERIA not in del_resp.content.decode()
    hidden_binding.refresh_from_db()
    assert hidden_binding.deleted is False

    create_resp = client.post(
        f"{base}/update-evaluation-configs/",
        data=_eval_payload(eval_a, hidden_name),
        format="json",
    )
    assert create_resp.status_code == status.HTTP_200_OK, create_resp.content
    new_id = create_resp.json()["result"]["prompt_eval_config_id"]
    assert new_id != str(hidden_binding.id)
    new_binding = PromptEvalConfig.no_workspace_objects.get(id=new_id)
    assert new_binding.eval_template_id == eval_a.id
    assert new_binding.name == hidden_name


@pytest.mark.django_db
def test_legacy_null_workspace_prompt_without_workspace_context_blocks_private_eval(
    eval_scope_env,
):
    env = eval_scope_env
    prompt_legacy_null = env["prompt_legacy_null"]
    eval_b = env["eval_b"]
    eval_default = env["eval_default"]
    eval_legacy_null = env["eval_legacy_null"]

    clear_workspace_context()
    owner_client = APIClient()
    owner_client.force_authenticate(user=env["owner"])
    base = f"/model-hub/prompt-templates/{prompt_legacy_null.id}"

    cross_resp = owner_client.post(
        f"{base}/update-evaluation-configs/",
        data=_eval_payload(eval_b, "missing_ctx_ws_b_attempt"),
        format="json",
    )
    assert cross_resp.status_code == status.HTTP_400_BAD_REQUEST, cross_resp.content
    expected_error = f"Evaluation template with ID {eval_b.id} does not exist."
    assert expected_error in str(cross_resp.json())
    assert _PRIVATE_WS_B_CRITERIA not in cross_resp.content.decode()
    assert not PromptEvalConfig.no_workspace_objects.filter(
        prompt_template=prompt_legacy_null,
        eval_template=eval_b,
    ).exists()

    default_resp = owner_client.post(
        f"{base}/update-evaluation-configs/",
        data=_eval_payload(eval_default, "missing_ctx_default_binding"),
        format="json",
    )
    assert default_resp.status_code == status.HTTP_200_OK, default_resp.content

    legacy_resp = owner_client.post(
        f"{base}/update-evaluation-configs/",
        data=_eval_payload(eval_legacy_null, "missing_ctx_legacy_binding"),
        format="json",
    )
    assert legacy_resp.status_code == status.HTTP_200_OK, legacy_resp.content

    clear_workspace_context()
    sample_group_b = EvalGroup.no_workspace_objects.create(
        name="ws_b_sample_no_ctx",
        description="Sample group for missing workspace context check",
        organization=env["org"],
        workspace=env["workspace_b"],
        created_by=env["owner"],
        is_sample=True,
    )
    sample_group_b.eval_templates.add(eval_b, env["eval_system"])

    applied = apply_eval_group_to_prompt_template(
        sample_group_b,
        {"prompt_template_id": str(prompt_legacy_null.id)},
        {"output": "model_output"},
        env["owner"],
        [],
        None,
        {},
    )
    applied_ids = [row["eval_template_id"] for row in applied]
    assert applied_ids == [str(env["eval_system"].id)]
    assert _PRIVATE_WS_B_CRITERIA not in str(applied)
    assert not PromptEvalConfig.no_workspace_objects.filter(
        prompt_template=prompt_legacy_null,
        eval_template=eval_b,
    ).exists()


@pytest.mark.django_db
def test_default_workspace_caller_on_legacy_null_prompt_cannot_bind_private_eval(
    eval_scope_env,
):
    env = eval_scope_env
    prompt_legacy_null = env["prompt_legacy_null"]
    eval_b = env["eval_b"]
    eval_default = env["eval_default"]
    eval_legacy_null = env["eval_legacy_null"]

    client = _jwt_client(env["owner"], env["org"], env["default_ws"])
    base = f"/model-hub/prompt-templates/{prompt_legacy_null.id}"

    cross_resp = client.post(
        f"{base}/update-evaluation-configs/",
        data=_eval_payload(eval_b, "default_caller_ws_b_attempt"),
        format="json",
    )
    assert cross_resp.status_code == status.HTTP_400_BAD_REQUEST, cross_resp.content
    expected_error = f"Evaluation template with ID {eval_b.id} does not exist."
    assert expected_error in str(cross_resp.json())
    assert _PRIVATE_WS_B_CRITERIA not in cross_resp.content.decode()
    assert not PromptEvalConfig.no_workspace_objects.filter(
        prompt_template=prompt_legacy_null,
        eval_template=eval_b,
    ).exists()

    default_resp = client.post(
        f"{base}/update-evaluation-configs/",
        data=_eval_payload(eval_default, "default_caller_default_eval"),
        format="json",
    )
    assert default_resp.status_code == status.HTTP_200_OK, default_resp.content

    legacy_resp = client.post(
        f"{base}/update-evaluation-configs/",
        data=_eval_payload(eval_legacy_null, "default_caller_legacy_eval"),
        format="json",
    )
    assert legacy_resp.status_code == status.HTTP_200_OK, legacy_resp.content


@pytest.mark.django_db
def test_real_jwt_login_without_workspace_header_blocks_private_eval_on_legacy_prompt(
    eval_scope_env,
):
    env = eval_scope_env
    prompt_legacy_null = env["prompt_legacy_null"]
    eval_b = env["eval_b"]
    eval_default = env["eval_default"]

    client = _jwt_client_without_workspace_header(env["owner"], env["org"])
    base = f"/model-hub/prompt-templates/{prompt_legacy_null.id}"

    cross_resp = client.post(
        f"{base}/update-evaluation-configs/",
        data=_eval_payload(eval_b, "jwt_no_ws_header_ws_b_attempt"),
        format="json",
    )
    assert cross_resp.status_code == status.HTTP_400_BAD_REQUEST, cross_resp.content
    expected_error = f"Evaluation template with ID {eval_b.id} does not exist."
    assert expected_error in str(cross_resp.json())
    assert _PRIVATE_WS_B_CRITERIA not in cross_resp.content.decode()

    default_resp = client.post(
        f"{base}/update-evaluation-configs/",
        data=_eval_payload(eval_default, "jwt_no_ws_header_default_eval"),
        format="json",
    )
    assert default_resp.status_code == status.HTTP_200_OK, default_resp.content

    PromptEvalConfig.no_workspace_objects.create(
        name="jwt_no_ws_header_hidden_b",
        prompt_template=prompt_legacy_null,
        eval_template=eval_b,
        mapping={"output": "model_output"},
        config={},
    )

    read_resp = client.get(f"{base}/evaluation-configs/")
    assert read_resp.status_code == status.HTTP_200_OK, read_resp.content
    configs = read_resp.json()["result"]["evaluation_configs"]
    assert [row["eval_template_id"] for row in configs] == [str(eval_default.id)]
    assert _PRIVATE_WS_B_CRITERIA not in read_resp.content.decode()


@pytest.mark.django_db
def test_soft_deleted_evaluator_binding_is_hidden_on_read_and_refused_on_run(
    eval_scope_env, monkeypatch
):
    env = eval_scope_env
    prompt_a = env["prompt_a"]
    own_config = PromptEvalConfig.no_workspace_objects.create(
        name="active_eval_binding",
        prompt_template=prompt_a,
        eval_template=env["eval_a"],
        mapping={"output": "model_output"},
        config={},
    )
    deleted_eval_config = PromptEvalConfig.no_workspace_objects.create(
        name="soft_deleted_eval_binding",
        prompt_template=prompt_a,
        eval_template=env["eval_deleted"],
        mapping={"output": "model_output"},
        config={},
    )

    submitted = []
    tracked_counts = []
    monkeypatch.setattr(
        "model_hub.views.prompt_template.track_running_eval_count",
        lambda **kwargs: tracked_counts.append(kwargs),
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        lambda *args, **kwargs: submitted.append((args, kwargs)),
    )

    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])
    base = f"/model-hub/prompt-templates/{prompt_a.id}"

    configs_resp = client.get(f"{base}/evaluation-configs/")
    assert configs_resp.status_code == status.HTTP_200_OK, configs_resp.content
    config_rows = configs_resp.json()["result"]["evaluation_configs"]
    assert [row["id"] for row in config_rows] == [str(own_config.id)]

    evals_resp = client.get(f"{base}/evaluations/", {"versions": '["v1"]'})
    assert evals_resp.status_code == status.HTTP_200_OK, evals_resp.content
    eval_names = evals_resp.json()["result"]["v1"]["eval_names"]
    assert [str(row["id"]) for row in eval_names] == [str(own_config.id)]

    run_resp = client.post(
        f"{base}/run-evals-on-multiple-versions/",
        data={
            "version_to_run": ["v1"],
            "prompt_eval_config_ids": [str(deleted_eval_config.id)],
        },
        format="json",
    )
    assert run_resp.status_code == status.HTTP_400_BAD_REQUEST, run_resp.content
    assert "do not exist for this prompt template" in str(run_resp.json())
    assert str(deleted_eval_config.id) in str(run_resp.json())
    assert submitted == []
    assert tracked_counts == []


@pytest.mark.django_db
def test_run_evals_mixed_request_refuses_only_cross_workspace_id_without_queuing(
    eval_scope_env, monkeypatch
):
    env = eval_scope_env
    prompt_a = env["prompt_a"]
    prompt_a_v1 = env["prompt_a_v1"]

    own_config = PromptEvalConfig.no_workspace_objects.create(
        name="ws_a_mixed_own",
        prompt_template=prompt_a,
        eval_template=env["eval_a"],
        mapping={"output": "model_output"},
        config={},
    )
    cross_ws_config = PromptEvalConfig.no_workspace_objects.create(
        name="ws_b_mixed_cross",
        prompt_template=prompt_a,
        eval_template=env["eval_b"],
        mapping={"output": "model_output"},
        config={},
    )
    prompt_a_v1.evaluation_results = {
        str(own_config.id): {"results": [{"status": StatusType.COMPLETED.value}]},
    }
    prompt_a_v1.save(update_fields=["evaluation_results"])

    submitted = []
    tracked_counts = []
    monkeypatch.setattr(
        "model_hub.views.prompt_template.track_running_eval_count",
        lambda **kwargs: tracked_counts.append(kwargs),
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        lambda *args, **kwargs: submitted.append((args, kwargs)),
    )

    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])
    run_resp = client.post(
        f"/model-hub/prompt-templates/{prompt_a.id}/run-evals-on-multiple-versions/",
        data={
            "version_to_run": ["v1"],
            "prompt_eval_config_ids": [str(own_config.id), str(cross_ws_config.id)],
        },
        format="json",
    )

    assert run_resp.status_code == status.HTTP_400_BAD_REQUEST, run_resp.content
    body = str(run_resp.json())
    assert "do not exist for this prompt template" in body
    assert str(cross_ws_config.id) in body
    assert str(own_config.id) not in body
    assert _PRIVATE_WS_B_CRITERIA not in run_resp.content.decode()
    assert submitted == []
    assert tracked_counts == []
    prompt_a_v1.refresh_from_db()
    own_results = prompt_a_v1.evaluation_results[str(own_config.id)]["results"]
    assert own_results[0]["status"] == StatusType.COMPLETED.value


@pytest.mark.django_db
def test_member_can_edit_run_and_delete_accessible_eval_config(
    eval_scope_env, monkeypatch
):
    env = eval_scope_env
    prompt_a = env["prompt_a"]
    eval_a = env["eval_a"]
    eval_system = env["eval_system"]

    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])
    base = f"/model-hub/prompt-templates/{prompt_a.id}"

    create_resp = client.post(
        f"{base}/update-evaluation-configs/",
        data=_eval_payload(eval_a, "editable_binding"),
        format="json",
    )
    assert create_resp.status_code == status.HTTP_200_OK, create_resp.content
    binding_id = create_resp.json()["result"]["prompt_eval_config_id"]

    edit_payload = _eval_payload(
        eval_system, "editable_binding_v2", user_eval_id=binding_id
    )
    edit_payload["mapping"] = {"output": "revised_output"}
    edit_resp = client.post(
        f"{base}/update-evaluation-configs/",
        data=edit_payload,
        format="json",
    )
    assert edit_resp.status_code == status.HTTP_200_OK, edit_resp.content
    assert edit_resp.json()["result"]["prompt_eval_config_id"] == binding_id
    binding = PromptEvalConfig.no_workspace_objects.get(id=binding_id)
    assert binding.name == "editable_binding_v2"
    assert binding.eval_template_id == eval_system.id
    assert binding.mapping == {"output": "revised_output"}

    submitted = []
    tracked_counts = []

    def fake_track_running_eval_count(**kwargs):
        tracked_counts.append(kwargs)

    def fake_submit_with_retry(
        _executor, func, template, executions, config_ids, run_index, **kw
    ):
        submitted.append(
            {
                "func_name": func.__name__,
                "template_id": template.id,
                "execution_versions": [e.template_version for e in executions],
                "prompt_eval_config_ids": list(config_ids),
                "run_index": run_index,
                "user_id": kw["user_id"],
            }
        )

    monkeypatch.setattr(
        "model_hub.views.prompt_template.track_running_eval_count",
        fake_track_running_eval_count,
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        fake_submit_with_retry,
    )

    run_resp = client.post(
        f"{base}/run-evals-on-multiple-versions/",
        data={
            "version_to_run": ["v1"],
            "prompt_eval_config_ids": [binding_id],
        },
        format="json",
    )
    assert run_resp.status_code == status.HTTP_200_OK, run_resp.content
    assert "Evaluation started" in str(run_resp.json())
    assert submitted == [
        {
            "func_name": "run_evals_task",
            "template_id": prompt_a.id,
            "execution_versions": ["v1"],
            "prompt_eval_config_ids": [binding_id],
            "run_index": None,
            "user_id": str(env["member_a"].id),
        }
    ]
    assert tracked_counts == [
        {
            "start": True,
            "prompt_config_eval_id": binding_id,
            "operation": "set",
            "num": 1,
        }
    ]

    delete_resp = client.delete(f"{base}/delete-evaluation-config/?id={binding_id}")
    assert delete_resp.status_code == status.HTTP_200_OK, delete_resp.content
    binding.refresh_from_db()
    assert binding.deleted is True
