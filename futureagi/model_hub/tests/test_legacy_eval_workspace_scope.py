"""Legacy workspace-less USER evaluators follow ``workspace_filter`` across
evaluator listing and attachment endpoints.

A default workspace lists and can attach legacy ``workspace=None`` USER
evaluators owned by its organization. A non-default workspace neither lists
nor attaches them, while system evaluators remain visible and attachable in
both workspaces.
"""

import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import OwnerChoices
from model_hub.models.eval_groups import EvalGroup, History
from model_hub.models.evals_metric import EvalTemplate
from model_hub.services.eval_group import (
    filter_eval_templates_for_group_scope,
    get_accessible_eval_templates_by_ids,
)
from model_hub.utils.eval_list import build_eval_list_queryset
from model_hub.utils.workspace_scope import workspace_filter
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

_PASSWORD = "testpassword123"
_SEARCH_PREFIX = "legacy_scope_eval"
_EVAL_LIST_URL = "/model-hub/eval-templates/list/"
_EVAL_NAMES_URL = "/model-hub/get-eval-template-names"
_EVAL_GROUPS_URL = "/model-hub/eval-groups/"
_EVAL_GROUPS_EDIT_URL = "/model-hub/eval-groups/edit-eval-list/"
_CUSTOM_EVAL_CONFIG_URL = "/tracer/custom-eval-config/"


def _create_user(
    organization,
    *,
    email_prefix: str,
    name: str,
    org_role: str,
    org_level: int,
    workspaces=(),
    workspace_role: str | None = None,
    workspace_level: int | None = None,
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
    for ws in workspaces:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=ws,
            defaults={
                "role": workspace_role or org_role,
                "level": workspace_level if workspace_level is not None else org_level,
                "organization_membership": org_membership,
                "is_active": True,
            },
        )
    return user


def _jwt_client(user, organization, workspace) -> APIClient:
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
    name: str,
    owner: str,
    organization=None,
    workspace=None,
) -> EvalTemplate:
    clear_workspace_context()
    template = EvalTemplate.no_workspace_objects.create(
        name=name,
        description=f"Template {name}",
        owner=owner,
        organization=organization,
        workspace=workspace,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["response"],
        },
        eval_tags=["llm"],
        visible_ui=True,
        output_type_normalized="pass_fail",
    )
    if workspace is None:
        EvalTemplate.no_workspace_objects.filter(id=template.id).update(workspace=None)
        template.refresh_from_db()
        assert template.workspace_id is None
    return template


def _create_project(organization, workspace, name: str) -> Project:
    clear_workspace_context()
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
        metadata={"key": "value"},
        config=[
            {"id": "input", "name": "Input", "is_visible": True},
            {"id": "output", "name": "Output", "is_visible": True},
        ],
    )


@pytest.fixture
def legacy_eval_env(db):
    clear_workspace_context()
    org = Organization.objects.create(name="Legacy Eval Scope Org")
    owner = _create_user(
        org,
        email_prefix="legacy-eval-owner",
        name="Legacy Eval Owner",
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
    owner_org_membership = OrganizationMembership.no_workspace_objects.get(
        user=owner, organization=org
    )
    for ws in (default_ws, non_default_ws):
        WorkspaceMembership.no_workspace_objects.create(
            user=owner,
            workspace=ws,
            role=OrganizationRoles.OWNER,
            level=Level.OWNER,
            organization_membership=owner_org_membership,
            is_active=True,
        )

    non_default_member = _create_user(
        org,
        email_prefix="legacy-eval-member",
        name="Secondary Workspace Member",
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspaces=(non_default_ws,),
        workspace_role=OrganizationRoles.WORKSPACE_MEMBER,
        workspace_level=Level.WORKSPACE_MEMBER,
    )

    other_org = Organization.objects.create(name="Other Legacy Eval Org")

    suffix = uuid.uuid4().hex[:6]
    legacy_null_ws = _create_eval_template(
        name=f"{_SEARCH_PREFIX}_null_ws_{suffix}",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=None,
    )
    default_ws_eval = _create_eval_template(
        name=f"{_SEARCH_PREFIX}_default_ws_{suffix}",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=default_ws,
    )
    non_default_ws_eval = _create_eval_template(
        name=f"{_SEARCH_PREFIX}_non_default_ws_{suffix}",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=non_default_ws,
    )
    system_eval = _create_eval_template(
        name=f"{_SEARCH_PREFIX}_system_{suffix}",
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=None,
    )
    other_org_null_ws = _create_eval_template(
        name=f"{_SEARCH_PREFIX}_other_org_{suffix}",
        owner=OwnerChoices.USER.value,
        organization=other_org,
        workspace=None,
    )

    default_project = _create_project(org, default_ws, f"Default Project {suffix}")
    non_default_project = _create_project(
        org, non_default_ws, f"Secondary Project {suffix}"
    )

    yield {
        "org": org,
        "owner": owner,
        "non_default_member": non_default_member,
        "default_ws": default_ws,
        "non_default_ws": non_default_ws,
        "legacy_null_ws": legacy_null_ws,
        "default_ws_eval": default_ws_eval,
        "non_default_ws_eval": non_default_ws_eval,
        "system_eval": system_eval,
        "other_org_null_ws": other_org_null_ws,
        "default_project": default_project,
        "non_default_project": non_default_project,
        "suffix": suffix,
    }
    clear_workspace_context()


def _listed_template_ids(
    client: APIClient, *, owner_filter: str, search: str
) -> set[str]:
    resp = client.post(
        _EVAL_LIST_URL,
        {"owner_filter": owner_filter, "search": search, "page_size": 50},
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.content
    return {item["id"] for item in resp.data["result"]["items"]}


def _picker_template_ids(client: APIClient, *, search: str) -> set[str]:
    resp = client.post(
        _EVAL_NAMES_URL,
        {"search_text": search},
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.content
    return {row["id"] for row in resp.data["result"]}


def test_legacy_no_workspace_eval_list_and_attach_agree_across_workspaces(
    legacy_eval_env,
):
    """Default workspace lists and attaches a legacy no-workspace USER evaluator;
    non-default workspace excludes it from every list and attach surface, matching
    ``workspace_filter``."""
    env = legacy_eval_env
    org = env["org"]
    default_ws = env["default_ws"]
    non_default_ws = env["non_default_ws"]
    legacy = env["legacy_null_ws"]
    default_eval = env["default_ws_eval"]
    non_default_eval = env["non_default_ws_eval"]
    system_eval = env["system_eval"]
    other_org_eval = env["other_org_null_ws"]
    search = env["suffix"]

    # Confirm workspace_filter itself matches the expected legacy rule.
    assert EvalTemplate.no_workspace_objects.filter(
        workspace_filter(default_ws),
        owner=OwnerChoices.USER.value,
        organization=org,
        id=legacy.id,
    ).exists()
    assert not EvalTemplate.no_workspace_objects.filter(
        workspace_filter(non_default_ws),
        owner=OwnerChoices.USER.value,
        organization=org,
        id=legacy.id,
    ).exists()

    default_client = _jwt_client(env["owner"], org, default_ws)
    non_default_owner_client = _jwt_client(env["owner"], org, non_default_ws)
    non_default_member_client = _jwt_client(
        env["non_default_member"], org, non_default_ws
    )

    # Default workspace: lists legacy + default-ws + system; excludes others.
    default_all_ids = _listed_template_ids(
        default_client, owner_filter="all", search=search
    )
    default_user_ids = _listed_template_ids(
        default_client, owner_filter="user", search=search
    )
    default_picker_ids = _picker_template_ids(default_client, search=search)

    assert str(legacy.id) in default_all_ids
    assert str(legacy.id) in default_user_ids
    assert str(legacy.id) in default_picker_ids
    assert str(default_eval.id) in default_all_ids
    assert str(system_eval.id) in default_all_ids
    assert str(non_default_eval.id) not in default_all_ids
    assert str(other_org_eval.id) not in default_all_ids

    # Default workspace: can attach legacy evaluator via eval group and custom config.
    group_resp = default_client.post(
        _EVAL_GROUPS_URL,
        {
            "name": f"default_legacy_group_{env['suffix']}",
            "description": "Default workspace group attaching legacy evaluator.",
            "eval_template_ids": [str(legacy.id)],
        },
        format="json",
    )
    assert group_resp.status_code == status.HTTP_200_OK, group_resp.content

    config_resp = default_client.post(
        _CUSTOM_EVAL_CONFIG_URL,
        {
            "project": str(env["default_project"].id),
            "eval_template": str(legacy.id),
            "name": f"default_legacy_cfg_{env['suffix']}",
            "mapping": {"response": "output"},
        },
        format="json",
    )
    assert config_resp.status_code == status.HTTP_200_OK, config_resp.content
    assert CustomEvalConfig.no_workspace_objects.filter(
        id=config_resp.data["result"]["id"],
        eval_template=legacy,
    ).exists()

    # Non-default workspace (both owner and workspace member): excludes legacy
    # from eval list ("all" & "user") and name picker, while keeping own + system.
    for client in (non_default_owner_client, non_default_member_client):
        secondary_all_ids = _listed_template_ids(
            client, owner_filter="all", search=search
        )
        secondary_user_ids = _listed_template_ids(
            client, owner_filter="user", search=search
        )
        secondary_picker_ids = _picker_template_ids(client, search=search)

        assert str(legacy.id) not in secondary_all_ids
        assert str(legacy.id) not in secondary_user_ids
        assert str(legacy.id) not in secondary_picker_ids
        assert str(default_eval.id) not in secondary_all_ids
        assert str(other_org_eval.id) not in secondary_all_ids
        assert str(non_default_eval.id) in secondary_all_ids
        assert str(non_default_eval.id) in secondary_user_ids
        assert str(non_default_eval.id) in secondary_picker_ids
        assert str(system_eval.id) in secondary_all_ids
        assert str(system_eval.id) in secondary_picker_ids

    # Non-default workspace: attaching legacy evaluator via eval group is rejected.
    rejected_group_name = f"secondary_legacy_group_{env['suffix']}"
    secondary_group_resp = non_default_member_client.post(
        _EVAL_GROUPS_URL,
        {
            "name": rejected_group_name,
            "description": "Secondary workspace group attempting legacy attach.",
            "eval_template_ids": [str(legacy.id)],
        },
        format="json",
    )
    assert secondary_group_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert not EvalGroup.all_objects.filter(
        name=rejected_group_name,
        organization=org,
        workspace=non_default_ws,
    ).exists()

    # Non-default workspace: attaching legacy evaluator via custom config is rejected.
    rejected_cfg_name = f"secondary_legacy_cfg_{env['suffix']}"
    secondary_config_resp = non_default_member_client.post(
        _CUSTOM_EVAL_CONFIG_URL,
        {
            "project": str(env["non_default_project"].id),
            "eval_template": str(legacy.id),
            "name": rejected_cfg_name,
            "mapping": {"response": "output"},
        },
        format="json",
    )
    assert secondary_config_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert not CustomEvalConfig.all_objects.filter(
        name=rejected_cfg_name,
        project=env["non_default_project"],
    ).exists()

    # Non-default workspace: attaching its own evaluator and a system one succeeds.
    own_group_resp = non_default_member_client.post(
        _EVAL_GROUPS_URL,
        {
            "name": f"secondary_own_group_{env['suffix']}",
            "description": "Secondary workspace group with own + system evaluators.",
            "eval_template_ids": [str(non_default_eval.id), str(system_eval.id)],
        },
        format="json",
    )
    assert own_group_resp.status_code == status.HTTP_200_OK, own_group_resp.content

    own_config_resp = non_default_member_client.post(
        _CUSTOM_EVAL_CONFIG_URL,
        {
            "project": str(env["non_default_project"].id),
            "eval_template": str(non_default_eval.id),
            "name": f"secondary_own_cfg_{env['suffix']}",
            "mapping": {"response": "output"},
        },
        format="json",
    )
    assert own_config_resp.status_code == status.HTTP_200_OK, own_config_resp.content


def test_eval_group_edit_list_and_retrieve_apply_workspace_filter_to_legacy_evals(
    legacy_eval_env,
):
    """Editing, listing, and retrieving eval groups agree with ``workspace_filter``
    for legacy workspace-less USER evaluators."""
    env = legacy_eval_env
    org = env["org"]
    owner = env["owner"]
    default_ws = env["default_ws"]
    non_default_ws = env["non_default_ws"]
    legacy = env["legacy_null_ws"]
    default_eval = env["default_ws_eval"]
    non_default_eval = env["non_default_ws_eval"]
    suffix = env["suffix"]

    default_client = _jwt_client(owner, org, default_ws)
    secondary_client = _jwt_client(env["non_default_member"], org, non_default_ws)

    # Seed one group in each workspace containing its own workspace evaluator.
    default_create = default_client.post(
        _EVAL_GROUPS_URL,
        {
            "name": f"edit_default_group_{suffix}",
            "description": "Default group for edit test.",
            "eval_template_ids": [str(default_eval.id)],
        },
        format="json",
    )
    assert default_create.status_code == status.HTTP_200_OK, default_create.content
    default_group_id = default_create.data["result"]["id"]

    secondary_create = secondary_client.post(
        _EVAL_GROUPS_URL,
        {
            "name": f"edit_secondary_group_{suffix}",
            "description": "Secondary group for edit test.",
            "eval_template_ids": [str(non_default_eval.id)],
        },
        format="json",
    )
    assert secondary_create.status_code == status.HTTP_200_OK, secondary_create.content
    secondary_group_id = secondary_create.data["result"]["id"]

    # Adding the legacy no-workspace evaluator succeeds in the default workspace.
    default_edit = default_client.post(
        _EVAL_GROUPS_EDIT_URL,
        {
            "eval_group_id": default_group_id,
            "added_template_ids": [str(legacy.id)],
        },
        format="json",
    )
    assert default_edit.status_code == status.HTTP_200_OK, default_edit.content

    # Adding the legacy no-workspace evaluator is rejected in the non-default workspace.
    secondary_edit = secondary_client.post(
        _EVAL_GROUPS_EDIT_URL,
        {
            "eval_group_id": secondary_group_id,
            "added_template_ids": [str(legacy.id)],
        },
        format="json",
    )
    assert secondary_edit.status_code == status.HTTP_400_BAD_REQUEST
    secondary_group = EvalGroup.no_workspace_objects.get(id=secondary_group_id)
    assert list(secondary_group.eval_templates.values_list("id", flat=True)) == [
        non_default_eval.id
    ]

    # Even if a pre-existing M2M link + ADD history exist on a non-default workspace
    # group, eval-group list and retrieve exclude the legacy evaluator there while
    # the default workspace still displays it.
    clear_workspace_context()
    secondary_group.eval_templates.add(legacy)
    History.no_workspace_objects.create(
        source_id=secondary_group.id,
        source_type="EVAL_GROUP",
        action="ADD",
        action_by=owner,
        organization=org,
        workspace=non_default_ws,
        reference_id=legacy.id,
    )

    default_list = default_client.get(
        _EVAL_GROUPS_URL,
        {"name": f"edit_default_group_{suffix}"},
    )
    assert default_list.status_code == status.HTTP_200_OK, default_list.content
    default_rows = {row["id"]: row for row in default_list.data["result"]["data"]}
    assert default_rows[default_group_id]["evals_count"] == 2

    default_detail = default_client.get(f"{_EVAL_GROUPS_URL}{default_group_id}/")
    assert default_detail.status_code == status.HTTP_200_OK, default_detail.content
    default_members = default_detail.data["result"]["members"]
    default_member_ids = {m["eval_template_id"] for m in default_members}
    assert default_member_ids == {str(default_eval.id), str(legacy.id)}

    secondary_list = secondary_client.get(
        _EVAL_GROUPS_URL,
        {"name": f"edit_secondary_group_{suffix}"},
    )
    assert secondary_list.status_code == status.HTTP_200_OK, secondary_list.content
    secondary_rows = {row["id"]: row for row in secondary_list.data["result"]["data"]}
    assert secondary_rows[secondary_group_id]["evals_count"] == 1

    secondary_detail = secondary_client.get(f"{_EVAL_GROUPS_URL}{secondary_group_id}/")
    assert secondary_detail.status_code == status.HTTP_200_OK, secondary_detail.content
    secondary_members = secondary_detail.data["result"]["members"]
    secondary_member_ids = {m["eval_template_id"] for m in secondary_members}
    assert secondary_member_ids == {str(non_default_eval.id)}


def test_queryset_and_group_scope_helpers_match_workspace_filter_directly(
    legacy_eval_env,
):
    """Direct queryset helper parity across default, secondary, and None workspaces."""
    env = legacy_eval_env
    org = env["org"]
    default_ws = env["default_ws"]
    non_default_ws = env["non_default_ws"]
    legacy = env["legacy_null_ws"]
    other_org_eval = env["other_org_null_ws"]

    for ws, expected in ((default_ws, True), (non_default_ws, False)):
        via_filter = EvalTemplate.no_workspace_objects.filter(
            workspace_filter(ws),
            owner=OwnerChoices.USER.value,
            organization=org,
            id=legacy.id,
        ).exists()
        assert via_filter is expected
        qs_all = build_eval_list_queryset(org, ws, owner_filter="all")
        qs_user = build_eval_list_queryset(org, ws, owner_filter="user")
        assert qs_all.filter(id=legacy.id).exists() is expected
        assert qs_user.filter(id=legacy.id).exists() is expected
        scoped_group_qs = filter_eval_templates_for_group_scope(
            EvalTemplate.no_workspace_objects.filter(id=legacy.id),
            org,
            ws,
        )
        assert scoped_group_qs.exists() is expected
        if expected:
            matched = get_accessible_eval_templates_by_ids([legacy.id], org, ws)
            assert list(matched.values_list("id", flat=True)) == [legacy.id]
        else:
            with pytest.raises(ValueError, match="unavailable for this workspace"):
                get_accessible_eval_templates_by_ids([legacy.id], org, ws)

    # Organization-only calls with workspace=None keep existing org-wide behavior.
    org_user_qs = build_eval_list_queryset(org, None, owner_filter="user")
    org_all_qs = build_eval_list_queryset(org, None, owner_filter="all")
    assert org_user_qs.filter(id=legacy.id).exists()
    assert not org_all_qs.filter(id=other_org_eval.id).exists()
    assert filter_eval_templates_for_group_scope(
        EvalTemplate.no_workspace_objects.filter(id=legacy.id),
        org,
        None,
    ).exists()
    assert not filter_eval_templates_for_group_scope(
        EvalTemplate.no_workspace_objects.filter(id=other_org_eval.id),
        org,
        None,
    ).exists()
