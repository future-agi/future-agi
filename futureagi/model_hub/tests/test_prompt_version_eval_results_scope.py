import uuid
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import (
    PromptEvalConfig,
    PromptTemplate,
    PromptVersion,
)
from model_hub.serializers.prompt_template import (
    PromptHistoryExecutionSerializer,
    filter_prompt_version_evaluation_results,
)
from model_hub.views.prompt_template import PromptTemplateViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    restored_workspace_context,
)

_PASSWORD = "testpassword123"
_WS_B_SIGNAL = "WS_B_PRIVATE_EVAL_SIGNAL"
_DEFAULT_WS_SIGNAL = "DEFAULT_WS_PRIVATE_EVAL_SIGNAL"
_OTHER_ORG_SIGNAL = "OTHER_ORG_PRIVATE_EVAL_SIGNAL"
_DELETED_BINDING_SIGNAL = "DELETED_BINDING_SIGNAL"
_DELETED_EVAL_SIGNAL = "DELETED_EVAL_TEMPLATE_SIGNAL"
_OTHER_PROMPT_SIGNAL = "OTHER_PROMPT_BINDING_SIGNAL"


def _prompt_config(text="Hello {{name}}"):
    return {
        "messages": [
            {"role": "system", "content": [{"type": "text", "text": "Be concise."}]},
            {"role": "user", "content": [{"type": "text", "text": text}]},
        ],
        "configuration": {
            "model": "gpt-4o-mini",
            "model_detail": {
                "type": "chat",
                "model_name": "gpt-4o-mini",
                "providers": "openai",
                "is_available": True,
                "logo_url": None,
            },
            "template_format": "mustache",
        },
    }


def _eval_result_entry(name, signal):
    return {
        "name": name,
        "average_score": 0.75,
        "results": [
            {
                "output": signal,
                "value": "pass",
                "status": StatusType.COMPLETED.value,
                "meta": {"reason": signal},
            }
        ],
    }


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


def _jwt_client(user, organization, workspace=None):
    client = APIClient()
    login_resp = client.post(
        "/accounts/token/",
        {"email": user.email, "password": _PASSWORD},
        format="json",
    )
    assert login_resp.status_code == status.HTTP_200_OK, login_resp.content
    headers = {
        "HTTP_AUTHORIZATION": f"Bearer {login_resp.data['access']}",
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
    }
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**headers)
    return client


def _org_api_key_client(user, organization, workspace):
    clear_workspace_context()
    key = OrgApiKey.no_workspace_objects.create(
        name=f"prompt-eval-results-key-{uuid.uuid4().hex[:8]}",
        api_key=f"ak-{uuid.uuid4().hex}",
        secret_key=f"sk-{uuid.uuid4().hex}",
        type="user",
        user=user,
        organization=organization,
        workspace=workspace,
        enabled=True,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _create_eval_template(
    *,
    name,
    owner,
    organization=None,
    workspace=None,
    deleted=False,
):
    clear_workspace_context()
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        description="",
        owner=owner,
        organization=organization,
        workspace=workspace,
        deleted=deleted,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "criteria": f"criteria-{name}",
            "required_keys": ["output"],
        },
        eval_tags=["llm"],
    )


def _create_binding(prompt_template, eval_template, name, *, deleted=False):
    clear_workspace_context()
    return PromptEvalConfig.no_workspace_objects.create(
        name=name,
        prompt_template=prompt_template,
        eval_template=eval_template,
        mapping={"output": "model_output"},
        config={},
        deleted=deleted,
    )


def _create_prompt_with_versions(organization, workspace, user, name):
    clear_workspace_context()
    template = PromptTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        created_by=user,
        variable_names={"name": ["Ada"]},
    )
    v1 = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
        prompt_config_snapshot=_prompt_config("v1 {{name}}"),
        variable_names={"name": ["Ada"]},
        is_default=True,
        is_draft=False,
        commit_message="initial",
    )
    v2 = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v2",
        prompt_config_snapshot=_prompt_config("v2 {{name}}"),
        variable_names={"name": ["Ada"]},
        is_default=False,
        is_draft=True,
    )
    return template, v1, v2


@pytest.fixture
def prompt_eval_results_env(db):
    clear_workspace_context()
    org = Organization.objects.create(name="Prompt Version Results Org")
    owner = _create_user(
        org,
        email_prefix="pv-owner",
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
        email_prefix="pv-member-a",
        name="Workspace A Member",
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace_a,
        workspace_role=OrganizationRoles.WORKSPACE_MEMBER,
        workspace_level=Level.WORKSPACE_MEMBER,
    )

    other_org = Organization.objects.create(name="Other Prompt Version Results Org")
    other_owner = _create_user(
        other_org,
        email_prefix="pv-other-owner",
        name="Other Org Owner",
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

    eval_a = _create_eval_template(
        name="eval_ws_a",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=workspace_a,
    )
    eval_b = _create_eval_template(
        name="eval_ws_b",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=workspace_b,
    )
    eval_default = _create_eval_template(
        name="eval_default_ws",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=default_ws,
    )
    eval_legacy_null = _create_eval_template(
        name="eval_legacy_null_ws",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=None,
    )
    eval_system = _create_eval_template(
        name="eval_system_shared",
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=None,
    )
    eval_other_org = _create_eval_template(
        name="eval_other_org",
        owner=OwnerChoices.USER.value,
        organization=other_org,
        workspace=other_ws,
    )
    eval_deleted_a = _create_eval_template(
        name="eval_deleted_ws_a",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=workspace_a,
        deleted=True,
    )

    prompt_a, prompt_a_v1, prompt_a_v2 = _create_prompt_with_versions(
        org, workspace_a, member_a, "Prompt A"
    )
    other_prompt_a, _, _ = _create_prompt_with_versions(
        org, workspace_a, member_a, "Other Prompt A"
    )
    prompt_default, prompt_default_v1, prompt_default_v2 = _create_prompt_with_versions(
        org, default_ws, owner, "Prompt Default"
    )
    prompt_legacy, prompt_legacy_v1, prompt_legacy_v2 = _create_prompt_with_versions(
        org, None, owner, "Prompt Legacy"
    )

    own_config = _create_binding(prompt_a, eval_a, "own_ws_a_eval")
    system_config = _create_binding(prompt_a, eval_system, "system_eval")
    cross_ws_config = _create_binding(prompt_a, eval_b, "cross_ws_b_eval")
    default_ws_config = _create_binding(prompt_a, eval_default, "default_ws_eval")
    other_org_config = _create_binding(prompt_a, eval_other_org, "other_org_eval")
    deleted_config = _create_binding(prompt_a, eval_a, "deleted_binding", deleted=True)
    deleted_eval_config = _create_binding(
        prompt_a, eval_deleted_a, "deleted_eval_binding"
    )
    other_prompt_config = _create_binding(
        other_prompt_a, eval_a, "other_prompt_binding"
    )

    preexisting_results = {
        str(own_config.id): _eval_result_entry("own_ws_a_eval", "OWN_WS_A_OK"),
        str(system_config.id): _eval_result_entry("system_eval", "SYSTEM_OK"),
        str(cross_ws_config.id): _eval_result_entry("cross_ws_b_eval", _WS_B_SIGNAL),
        str(default_ws_config.id): _eval_result_entry(
            "default_ws_eval", _DEFAULT_WS_SIGNAL
        ),
        str(other_org_config.id): _eval_result_entry(
            "other_org_eval", _OTHER_ORG_SIGNAL
        ),
        str(deleted_config.id): _eval_result_entry(
            "deleted_binding", _DELETED_BINDING_SIGNAL
        ),
        str(deleted_eval_config.id): _eval_result_entry(
            "deleted_eval_binding", _DELETED_EVAL_SIGNAL
        ),
        str(other_prompt_config.id): _eval_result_entry(
            "other_prompt_binding", _OTHER_PROMPT_SIGNAL
        ),
        "not-a-valid-uuid": _eval_result_entry("invalid_key", "INVALID_KEY_SIGNAL"),
    }
    prompt_a_v1.evaluation_results = dict(preexisting_results)
    prompt_a_v1.save(update_fields=["evaluation_results"])

    yield {
        "org": org,
        "owner": owner,
        "member_a": member_a,
        "default_ws": default_ws,
        "workspace_a": workspace_a,
        "workspace_b": workspace_b,
        "eval_a": eval_a,
        "eval_b": eval_b,
        "eval_default": eval_default,
        "eval_legacy_null": eval_legacy_null,
        "eval_system": eval_system,
        "prompt_a": prompt_a,
        "prompt_a_v1": prompt_a_v1,
        "prompt_a_v2": prompt_a_v2,
        "prompt_default": prompt_default,
        "prompt_default_v1": prompt_default_v1,
        "prompt_default_v2": prompt_default_v2,
        "prompt_legacy": prompt_legacy,
        "prompt_legacy_v1": prompt_legacy_v1,
        "prompt_legacy_v2": prompt_legacy_v2,
        "own_config": own_config,
        "system_config": system_config,
        "cross_ws_config": cross_ws_config,
        "preexisting_results": preexisting_results,
    }
    clear_workspace_context()


def _assert_only_ws_a_and_system_results(eval_results, response_text, env):
    own_id = str(env["own_config"].id)
    system_id = str(env["system_config"].id)
    assert set(eval_results.keys()) == {own_id, system_id}
    assert eval_results[own_id]["name"] == "own_ws_a_eval"
    assert eval_results[system_id]["name"] == "system_eval"
    for secret in (
        _WS_B_SIGNAL,
        _DEFAULT_WS_SIGNAL,
        _OTHER_ORG_SIGNAL,
        _DELETED_BINDING_SIGNAL,
        _DELETED_EVAL_SIGNAL,
        _OTHER_PROMPT_SIGNAL,
        "INVALID_KEY_SIGNAL",
    ):
        assert secret not in response_text


@pytest.mark.django_db
def test_prompt_evaluations_and_configs_share_binding_scope(prompt_eval_results_env):
    env = prompt_eval_results_env
    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])
    base = f"/model-hub/prompt-templates/{env['prompt_a'].id}"
    own_id = str(env["own_config"].id)
    system_id = str(env["system_config"].id)
    expected = {own_id, system_id}

    evaluations = client.get(f"{base}/evaluations/", {"versions": '["v1"]'})
    assert evaluations.status_code == status.HTTP_200_OK, evaluations.content
    version = evaluations.json()["result"]["v1"]
    assert set(version["eval_output"]) == set(version["eval_status"]) == expected
    assert version["eval_output"][own_id][0]["output"] == "OWN_WS_A_OK"
    assert version["eval_output"][system_id][0]["output"] == "SYSTEM_OK"

    configs = client.get(f"{base}/evaluation-configs/")
    assert configs.status_code == status.HTTP_200_OK, configs.content
    for rows in (version["eval_names"], configs.json()["result"]["evaluation_configs"]):
        assert {row["id"] for row in rows} == expected
        assert {row["config"]["criteria"] for row in rows} == {
            "criteria-eval_ws_a",
            "criteria-eval_system_shared",
        }
    for response in (evaluations, configs):
        assert _WS_B_SIGNAL not in response.content.decode()
        assert "criteria-eval_ws_b" not in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("editing", [False, True])
def test_prompt_binding_requires_visible_evaluator(prompt_eval_results_env, editing):
    env = prompt_eval_results_env
    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])
    binding = env["own_config"]
    payload = {
        "id": str(env["eval_b"].id),
        "name": "sibling_evaluator",
        "mapping": {"output": "model_output"},
        "is_run": False,
    }
    if editing:
        payload["user_eval_id"] = str(binding.id)
    response = client.post(
        f"/model-hub/prompt-templates/{env['prompt_a'].id}/update-evaluation-configs/",
        data=payload,
        format="json",
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert not PromptEvalConfig.no_workspace_objects.filter(
        prompt_template=env["prompt_a"], name="sibling_evaluator"
    ).exists()
    binding.refresh_from_db()
    assert binding.eval_template_id == env["eval_a"].id


@pytest.mark.django_db
def test_repoint_discards_only_prior_evaluator_results(
    prompt_eval_results_env, monkeypatch
):
    env = prompt_eval_results_env
    binding = env["cross_ws_config"]
    v1, v2 = env["prompt_a_v1"], env["prompt_a_v2"]
    old = str(binding.id)
    own = str(env["own_config"].id)
    v2.evaluation_results = {
        binding.id.urn: v1.evaluation_results[old],
        "{" + old + "}": v1.evaluation_results[old],
        own: v1.evaluation_results[own],
    }
    v2.save(update_fields=["evaluation_results"])
    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])
    response = client.post(
        f"/model-hub/prompt-templates/{env['prompt_a'].id}/update-evaluation-configs/",
        data={
            "user_eval_id": old,
            "id": str(env["eval_system"].id),
            "name": "replacement_evaluator",
            "is_run": False,
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["prompt_eval_config_id"] == old
    updated = PromptEvalConfig.no_workspace_objects.get(pk=binding.pk)
    assert updated.eval_template_id == env["eval_system"].id

    # The old evaluator finished after the edit. It cannot restore its result.
    monkeypatch.setattr(
        "model_hub.views.prompt_template.track_running_eval_count", lambda **_: None
    )
    PromptTemplateViewSet()._update_eval_result_atomically(
        v1.id, binding, {"output": _WS_B_SIGNAL}, 0
    )
    v1.refresh_from_db()
    v2.refresh_from_db()
    expected = dict(env["preexisting_results"])
    del expected[old]
    assert v1.evaluation_results == expected
    assert v2.evaluation_results == {own: expected[own]}


@pytest.mark.django_db
def test_multiple_versions_share_binding_lookup_and_normalize_legacy_results(
    prompt_eval_results_env,
):
    env = prompt_eval_results_env
    v1, v2 = env["prompt_a_v1"], env["prompt_a_v2"]
    binding_id = env["own_config"].id
    v2.evaluation_results = {
        binding_id.urn: _eval_result_entry("own", "VISIBLE"),
        "{" + str(env["cross_ws_config"].id) + "}": _eval_result_entry(
            "other", _WS_B_SIGNAL
        ),
    }
    with CaptureQueriesContext(connection) as queries:
        rows = PromptHistoryExecutionSerializer([v1, v2], many=True).data
    table = PromptEvalConfig._meta.db_table
    assert sum(table in query["sql"] for query in queries) == 1
    assert rows[1]["evaluation_results"] == {
        str(binding_id): _eval_result_entry("own", "VISIBLE")
    }
    assert filter_prompt_version_evaluation_results(v1, [_WS_B_SIGNAL]) == {}


@pytest.mark.django_db
def test_compare_versions_and_read_endpoints_filter_cross_workspace_eval_results_jwt(
    prompt_eval_results_env,
):
    env = prompt_eval_results_env
    prompt_a = env["prompt_a"]
    v1 = env["prompt_a_v1"]
    client = _jwt_client(env["member_a"], env["org"], env["workspace_a"])

    compare_resp = client.post(
        f"/model-hub/prompt-templates/{prompt_a.id}/compare-versions/",
        data={"versions": ["v1", "v2"]},
        format="json",
    )
    assert compare_resp.status_code == status.HTTP_200_OK, compare_resp.content
    compare_rows = compare_resp.json()["result"]["data"]
    compare_v1 = next(row for row in compare_rows if row["template_version"] == "v1")
    _assert_only_ws_a_and_system_results(
        compare_v1["evaluation_results"], compare_resp.content.decode(), env
    )

    versions_resp = client.get(f"/model-hub/prompt-templates/{prompt_a.id}/versions/")
    assert versions_resp.status_code == status.HTTP_200_OK, versions_resp.content
    versions_v1 = next(
        row
        for row in versions_resp.json()["results"]
        if row["template_version"] == "v1"
    )
    _assert_only_ws_a_and_system_results(
        versions_v1["evaluation_results"], versions_resp.content.decode(), env
    )

    status_resp = client.get(
        f"/model-hub/prompt-templates/{prompt_a.id}/get-run-status/",
        {"template_version": "v1"},
    )
    assert status_resp.status_code == status.HTTP_200_OK, status_resp.content
    status_v1 = status_resp.json()["result"]["executions_result"]
    _assert_only_ws_a_and_system_results(
        status_v1["evaluation_results"], status_resp.content.decode(), env
    )

    set_default_resp = client.post(
        f"/model-hub/prompt-templates/{prompt_a.id}/set_default/",
        data={"version_name": "v1"},
        format="json",
    )
    assert set_default_resp.status_code == status.HTTP_200_OK, set_default_resp.content
    _assert_only_ws_a_and_system_results(
        set_default_resp.json()["result"]["evaluation_results"],
        set_default_resp.content.decode(),
        env,
    )

    list_resp = client.get(
        "/model-hub/prompt-history-executions/",
        {"template_id": str(prompt_a.id), "page_size": 25, "page": 1},
    )
    assert list_resp.status_code == status.HTTP_200_OK, list_resp.content
    history_payload = list_resp.json()
    history_payload = history_payload.get("result", history_payload)
    history_v1 = next(
        row for row in history_payload["results"] if row["id"] == str(v1.id)
    )
    _assert_only_ws_a_and_system_results(
        history_v1["evaluation_results"], list_resp.content.decode(), env
    )

    detail_resp = client.get(f"/model-hub/prompt-history-executions/{v1.id}/")
    assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.content
    _assert_only_ws_a_and_system_results(
        detail_resp.json()["evaluation_results"],
        detail_resp.content.decode(),
        env,
    )

    exec_resp = client.get(
        f"/model-hub/prompt-history-executions/execution-details/{v1.id}/"
    )
    assert exec_resp.status_code == status.HTTP_200_OK, exec_resp.content
    _assert_only_ws_a_and_system_results(
        exec_resp.json()["result"]["evaluation_results"],
        exec_resp.content.decode(),
        env,
    )

    # Read serialization must not mutate stored rows in place.
    v1.refresh_from_db()
    assert set(v1.evaluation_results.keys()) == set(env["preexisting_results"].keys())


@pytest.mark.django_db
def test_org_api_key_read_endpoints_filter_cross_workspace_eval_results(
    prompt_eval_results_env,
):
    env = prompt_eval_results_env
    prompt_a = env["prompt_a"]
    v1 = env["prompt_a_v1"]
    client = _org_api_key_client(env["member_a"], env["org"], env["workspace_a"])

    compare_resp = client.post(
        f"/model-hub/prompt-templates/{prompt_a.id}/compare-versions/",
        data={"versions": ["v1", "v2"]},
        format="json",
    )
    assert compare_resp.status_code == status.HTTP_200_OK, compare_resp.content
    compare_rows = compare_resp.json()["result"]["data"]
    compare_v1 = next(row for row in compare_rows if row["template_version"] == "v1")
    _assert_only_ws_a_and_system_results(
        compare_v1["evaluation_results"], compare_resp.content.decode(), env
    )

    versions_resp = client.get(f"/model-hub/prompt-templates/{prompt_a.id}/versions/")
    assert versions_resp.status_code == status.HTTP_200_OK, versions_resp.content
    versions_v1 = next(
        row
        for row in versions_resp.json()["results"]
        if row["template_version"] == "v1"
    )
    _assert_only_ws_a_and_system_results(
        versions_v1["evaluation_results"], versions_resp.content.decode(), env
    )

    detail_resp = client.get(f"/model-hub/prompt-history-executions/{v1.id}/")
    assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.content
    _assert_only_ws_a_and_system_results(
        detail_resp.json()["evaluation_results"], detail_resp.content.decode(), env
    )


@pytest.mark.django_db
def test_default_and_legacy_prompts_filter_private_workspace_eval_results(
    prompt_eval_results_env,
):
    env = prompt_eval_results_env
    prompt_default = env["prompt_default"]
    prompt_default_v1 = env["prompt_default_v1"]
    prompt_legacy = env["prompt_legacy"]
    prompt_legacy_v1 = env["prompt_legacy_v1"]

    default_own = _create_binding(prompt_default, env["eval_default"], "default_own")
    default_legacy = _create_binding(
        prompt_default, env["eval_legacy_null"], "default_legacy"
    )
    default_system = _create_binding(
        prompt_default, env["eval_system"], "default_system"
    )
    default_cross_b = _create_binding(prompt_default, env["eval_b"], "default_cross_b")

    prompt_default_v1.evaluation_results = {
        str(default_own.id): _eval_result_entry("default_own", "DEFAULT_OWN_OK"),
        str(default_legacy.id): _eval_result_entry(
            "default_legacy", "DEFAULT_LEGACY_OK"
        ),
        str(default_system.id): _eval_result_entry("default_system", "DEFAULT_SYS_OK"),
        str(default_cross_b.id): _eval_result_entry("default_cross_b", _WS_B_SIGNAL),
    }
    prompt_default_v1.save(update_fields=["evaluation_results"])

    legacy_own = _create_binding(prompt_legacy, env["eval_legacy_null"], "legacy_own")
    legacy_default = _create_binding(
        prompt_legacy, env["eval_default"], "legacy_default"
    )
    legacy_system = _create_binding(prompt_legacy, env["eval_system"], "legacy_system")
    legacy_cross_b = _create_binding(prompt_legacy, env["eval_b"], "legacy_cross_b")

    prompt_legacy_v1.evaluation_results = {
        str(legacy_own.id): _eval_result_entry("legacy_own", "LEGACY_OWN_OK"),
        str(legacy_default.id): _eval_result_entry(
            "legacy_default", "LEGACY_DEFAULT_OK"
        ),
        str(legacy_system.id): _eval_result_entry("legacy_system", "LEGACY_SYS_OK"),
        str(legacy_cross_b.id): _eval_result_entry("legacy_cross_b", _WS_B_SIGNAL),
    }
    prompt_legacy_v1.save(update_fields=["evaluation_results"])

    owner_client = _jwt_client(env["owner"], env["org"])

    default_resp = owner_client.post(
        f"/model-hub/prompt-templates/{prompt_default.id}/compare-versions/",
        data={"versions": ["v1", "v2"]},
        format="json",
    )
    assert default_resp.status_code == status.HTTP_200_OK, default_resp.content
    default_v1 = next(
        row
        for row in default_resp.json()["result"]["data"]
        if row["template_version"] == "v1"
    )
    assert set(default_v1["evaluation_results"].keys()) == {
        str(default_own.id),
        str(default_legacy.id),
        str(default_system.id),
    }
    assert _WS_B_SIGNAL not in default_resp.content.decode()

    legacy_resp = owner_client.post(
        f"/model-hub/prompt-templates/{prompt_legacy.id}/compare-versions/",
        data={"versions": ["v1", "v2"]},
        format="json",
    )
    assert legacy_resp.status_code == status.HTTP_200_OK, legacy_resp.content
    legacy_v1 = next(
        row
        for row in legacy_resp.json()["result"]["data"]
        if row["template_version"] == "v1"
    )
    assert set(legacy_v1["evaluation_results"].keys()) == {
        str(legacy_own.id),
        str(legacy_default.id),
        str(legacy_system.id),
    }
    assert _WS_B_SIGNAL not in legacy_resp.content.decode()


@pytest.mark.django_db
def test_direct_serializer_without_workspace_context_still_enforces_template_scope(
    prompt_eval_results_env,
):
    env = prompt_eval_results_env
    v1 = env["prompt_a_v1"]
    own_id = str(env["own_config"].id)
    system_id = str(env["system_config"].id)

    clear_workspace_context()
    serialized = PromptHistoryExecutionSerializer(v1).data
    assert set(serialized["evaluation_results"].keys()) == {own_id, system_id}
    assert _WS_B_SIGNAL not in str(serialized)

    # An org owner request with no workspace header still filters to template workspace.
    owner_no_ws_request = SimpleNamespace(
        user=env["owner"],
        organization=env["org"],
        workspace=None,
        no_workspace_access=False,
    )
    owner_serialized = PromptHistoryExecutionSerializer(
        v1, context={"request": owner_no_ws_request}
    ).data
    assert set(owner_serialized["evaluation_results"].keys()) == {own_id, system_id}

    # A caller marked no_workspace_access receives no user-owned eval results.
    with restored_workspace_context(
        workspace=None,
        organization=env["org"],
        user=env["member_a"],
        no_workspace_access=True,
    ):
        restricted_results = filter_prompt_version_evaluation_results(
            v1, v1.evaluation_results
        )
    assert set(restricted_results.keys()) == {system_id}

    # Empty or null evaluation_results are preserved verbatim.
    assert filter_prompt_version_evaluation_results(v1, {}) == {}
    assert filter_prompt_version_evaluation_results(v1, None) is None
