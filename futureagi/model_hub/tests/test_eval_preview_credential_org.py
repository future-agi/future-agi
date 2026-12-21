"""Real-user HTTP and worker tests for dataset eval preview organization scope.

Verifies that dataset eval previews (single-dataset and comparison endpoints,
plus direct ``process_eval_for_single_row`` worker calls with ``organization=``)
resolve provider credentials, usage accounting, and ground-truth preview lookup
from the active request organization rather than ``user.organization`` or a
missing/mismatched template organization. All data and provider values are
synthetic.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)
from evaluations.engine.instance import create_eval_instance
from model_hub.models.api_key import ApiKey
from model_hub.models.choices import DataTypeChoices, OwnerChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.utils.evals import process_eval_for_single_row
from tfc.constants.api_calls import APICallStatusChoices
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db(transaction=True)

PASSWORD = "testpassword123"
HOME_ORG_KEY = "synthetic-home-org-a-value"
REQUEST_ORG_KEY = "synthetic-request-org-b-value"


def _signed_in_client(user, organization, workspace=None):
    """Sign in via /accounts/token/ with active organization/workspace headers."""
    clear_workspace_context()
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": PASSWORD},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    headers = {
        "HTTP_AUTHORIZATION": f"Bearer {login.data['access']}",
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
    }
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**headers)
    return client


def _create_dataset_with_row(organization, workspace, user, name, cell_value):
    dataset = Dataset.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    col = Column.no_workspace_objects.create(
        name="input",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.no_workspace_objects.create(dataset=dataset, order=0)
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=col,
        value=cell_value,
    )
    return dataset, col, row


def _custom_prompt_config():
    return {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "Pass/Fail",
        "required_keys": ["input"],
        "rule_prompt": "Judge {{input}}",
        "model": "gpt-4o",
    }


@pytest.fixture
def multi_org_preview_env(monkeypatch):
    """Multi-org user whose home org (org_a) differs from request org (org_b)."""
    clear_workspace_context()
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)

    org_a = Organization.objects.create(
        name=f"Preview Home Org {uuid.uuid4().hex[:8]}",
        ws_enabled=True,
    )
    org_b = Organization.objects.create(
        name=f"Preview Active Org {uuid.uuid4().hex[:8]}",
        ws_enabled=True,
    )
    user = User.objects.create_user(
        email=f"preview-multi-org-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name="Synthetic Preview User",
        organization=org_a,
        organization_role=OrganizationRoles.OWNER,
    )
    membership_a, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=org_a,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    membership_b, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=org_b,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    ws_a = Workspace.no_workspace_objects.create(
        name="Home Workspace A",
        organization=org_a,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    ws_b = Workspace.no_workspace_objects.create(
        name="Active Workspace B",
        organization=org_b,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=ws_a,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "organization_membership": membership_a,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=ws_b,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": membership_b,
            "is_active": True,
        },
    )
    key_a = ApiKey.no_workspace_objects.create(
        organization=org_a,
        workspace=ws_a,
        user=user,
        provider="openai",
        key=HOME_ORG_KEY,
    )
    key_b = ApiKey.no_workspace_objects.create(
        organization=org_b,
        workspace=ws_b,
        user=user,
        provider="openai",
        key=REQUEST_ORG_KEY,
    )
    dataset_b, col_b, row_b = _create_dataset_with_row(
        org_b,
        ws_b,
        user,
        f"preview-ds-b-{uuid.uuid4().hex[:8]}",
        "synthetic preview input",
    )
    system_template = EvalTemplate.no_workspace_objects.create(
        name=f"preview-system-{uuid.uuid4().hex[:8]}",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
        eval_type="llm",
        config=_custom_prompt_config(),
        model="gpt-4o",
        visible_ui=True,
    )
    org_b_template = EvalTemplate.no_workspace_objects.create(
        name=f"preview-org-b-{uuid.uuid4().hex[:8]}",
        organization=org_b,
        workspace=ws_b,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=_custom_prompt_config(),
        model="gpt-4o",
        visible_ui=True,
    )

    llm_calls = []

    def fake_call_llm(self, prompt, provider, response_format=None):
        llm_calls.append(
            {
                "api_key": self.api_key,
                "provider": provider,
                "model": self._model,
            }
        )
        return json.dumps({"result": "Pass", "explanation": "ok"})

    usage_calls = []

    def fake_log_and_deduct(
        organization,
        api_call_type,
        config=None,
        source=None,
        source_id=None,
        workspace=None,
    ):
        usage_calls.append({"org": organization, "workspace": workspace})
        return SimpleNamespace(
            config="{}",
            status=APICallStatusChoices.PROCESSING.value,
            save=MagicMock(),
        )

    gt_calls = []

    def fake_resolve_preview_examples(
        *, eval_template, eval_inputs, organization_id=None, workspace_id=None
    ):
        gt_calls.append(
            {
                "organization_id": organization_id,
                "workspace_id": workspace_id,
            }
        )
        return []

    monkeypatch.setattr(CustomPromptEvaluator, "call_llm", fake_call_llm)
    monkeypatch.setattr(
        "model_hub.views.eval_runner.log_and_deduct_cost_for_api_request",
        fake_log_and_deduct,
    )
    monkeypatch.setattr(
        EvaluationRunner,
        "get_few_shot_examples",
        lambda self, *args, **kwargs: [],
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.GroundTruthService.resolve_preview_examples",
        fake_resolve_preview_examples,
    )

    env = SimpleNamespace(
        org_a=org_a,
        org_b=org_b,
        ws_a=ws_a,
        ws_b=ws_b,
        user=user,
        key_a=key_a,
        key_b=key_b,
        dataset_b=dataset_b,
        col_b=col_b,
        row_b=row_b,
        system_template=system_template,
        org_b_template=org_b_template,
        llm_calls=llm_calls,
        usage_calls=usage_calls,
        gt_calls=gt_calls,
    )
    yield env
    clear_workspace_context()


def test_single_dataset_preview_uses_request_org_credentials_for_system_template(
    multi_org_preview_env,
):
    """Real HTTP preview resolves credentials, billing, and ground truth in org_b."""
    env = multi_org_preview_env
    client = _signed_in_client(env.user, env.org_b, env.ws_b)
    try:
        response = client.post(
            f"/model-hub/develops/{env.dataset_b.id}/preview_run_eval/",
            {
                "template_id": str(env.system_template.id),
                "model": "gpt-4o",
                "config": {"mapping": {"input": str(env.col_b.id)}},
            },
            format="json",
        )
    finally:
        clear_workspace_context()

    assert response.status_code == status.HTTP_200_OK, response.content
    responses = response.data["result"]["responses"]
    assert len(responses) == 1
    assert responses[0]["output"] == "Passed"
    assert responses[0]["reason"] == "ok"

    assert len(env.llm_calls) == 1
    assert env.llm_calls[0]["api_key"] == REQUEST_ORG_KEY
    assert env.llm_calls[0]["provider"] == "openai"

    assert len(env.usage_calls) == 1
    assert env.usage_calls[0]["org"].id == env.org_b.id
    assert env.usage_calls[0]["workspace"].id == env.ws_b.id

    assert len(env.gt_calls) == 1
    assert env.gt_calls[0]["organization_id"] == env.org_b.id
    assert env.gt_calls[0]["workspace_id"] == env.ws_b.id


def test_single_dataset_preview_rejects_home_org_key_when_request_org_lacks_key(
    multi_org_preview_env,
):
    """Missing key in request org fails without falling back to user's home org."""
    env = multi_org_preview_env
    ApiKey.no_workspace_objects.filter(pk=env.key_b.pk).delete()
    client = _signed_in_client(env.user, env.org_b, env.ws_b)
    try:
        response = client.post(
            f"/model-hub/develops/{env.dataset_b.id}/preview_run_eval/",
            {
                "template_id": str(env.system_template.id),
                "model": "gpt-4o",
                "config": {"mapping": {"input": str(env.col_b.id)}},
            },
            format="json",
        )
    finally:
        clear_workspace_context()

    assert response.status_code == status.HTTP_200_OK, response.content
    responses = response.data["result"]["responses"]
    assert len(responses) == 1
    assert responses[0]["output_type"] == "reason"
    assert "output" not in responses[0]
    assert env.llm_calls == []
    assert env.usage_calls == []


def test_single_dataset_preview_uses_request_org_for_org_owned_template(
    multi_org_preview_env,
):
    """Org-owned preview still bills and resolves ground truth in org_b, not org_a."""
    env = multi_org_preview_env
    client = _signed_in_client(env.user, env.org_b, env.ws_b)
    try:
        response = client.post(
            f"/model-hub/develops/{env.dataset_b.id}/preview_run_eval/",
            {
                "template_id": str(env.org_b_template.id),
                "model": "gpt-4o",
                "config": {"mapping": {"input": str(env.col_b.id)}},
            },
            format="json",
        )
    finally:
        clear_workspace_context()

    assert response.status_code == status.HTTP_200_OK, response.content
    responses = response.data["result"]["responses"]
    assert len(responses) == 1
    assert responses[0]["output"] == "Passed"
    assert env.llm_calls[0]["api_key"] == REQUEST_ORG_KEY
    assert env.usage_calls[0]["org"].id == env.org_b.id
    assert env.gt_calls[0]["organization_id"] == env.org_b.id
    assert env.gt_calls[0]["workspace_id"] == env.ws_b.id


def test_compare_preview_uses_request_org_credentials_and_billing(
    multi_org_preview_env,
):
    """Real HTTP compare preview resolves credentials and billing in org_b."""
    env = multi_org_preview_env
    dataset_b2, _col_b2, row_b2 = _create_dataset_with_row(
        env.org_b,
        env.ws_b,
        env.user,
        f"preview-ds-b2-{uuid.uuid4().hex[:8]}",
        "second synthetic preview input",
    )
    client = _signed_in_client(env.user, env.org_b, env.ws_b)
    try:
        response = client.post(
            "/model-hub/datasets/compare/preview-run-eval/",
            {
                "template_id": str(env.system_template.id),
                "model": "gpt-4o",
                "dataset_ids": [str(env.dataset_b.id), str(dataset_b2.id)],
                "dataset_info": {
                    "alpha": {
                        str(env.dataset_b.id): str(env.row_b.id),
                        str(dataset_b2.id): str(row_b2.id),
                    }
                },
                "config": {"mapping": {"input": "input"}, "config": {}},
            },
            format="json",
        )
    finally:
        clear_workspace_context()

    assert response.status_code == status.HTTP_200_OK, response.content
    responses = response.data["result"]["responses"]
    assert len(responses) == 2
    assert all(item["output"] == "Passed" for item in responses)
    assert [call["api_key"] for call in env.llm_calls] == [
        REQUEST_ORG_KEY,
        REQUEST_ORG_KEY,
    ]
    assert [call["org"].id for call in env.usage_calls] == [
        env.org_b.id,
        env.org_b.id,
    ]
    assert [call["workspace"].id for call in env.usage_calls] == [
        env.ws_b.id,
        env.ws_b.id,
    ]
    assert [call["organization_id"] for call in env.gt_calls] == [
        env.org_b.id,
        env.org_b.id,
    ]
    assert [call["workspace_id"] for call in env.gt_calls] == [
        env.ws_b.id,
        env.ws_b.id,
    ]


@pytest.mark.parametrize("template_owner", ["system", "home_org"])
def test_process_eval_for_single_row_honors_explicit_organization_for_credentials(
    multi_org_preview_env, template_owner
):
    """Explicit organization= resolves credentials and billing in that org."""
    env = multi_org_preview_env
    clear_workspace_context()
    if template_owner == "system":
        template = env.system_template
    else:
        template = EvalTemplate.no_workspace_objects.create(
            name=f"preview-org-a-{uuid.uuid4().hex[:8]}",
            organization=env.org_a,
            workspace=env.ws_a,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config=_custom_prompt_config(),
            model="gpt-4o",
            visible_ui=True,
        )

    runner = EvaluationRunner(
        "CustomPromptEvaluator",
        is_only_eval=True,
        format_output=True,
        futureagi_eval=False,
        source="dataset_evaluation",
        source_id=str(template.id),
    )

    result = process_eval_for_single_row(
        runner,
        env.user,
        env.row_b,
        {"input": str(env.col_b.id)},
        {},
        False,
        CustomPromptEvaluator,
        template,
        False,
        env.dataset_b.source,
        str(env.dataset_b.id),
        model="gpt-4o",
        runtime_config={"config": {}},
        organization=env.org_b,
    )

    assert result["output"] == "Passed"
    assert env.llm_calls[0]["api_key"] == REQUEST_ORG_KEY
    assert env.usage_calls[0]["org"].id == env.org_b.id
    assert env.gt_calls[0]["organization_id"] == env.org_b.id
    assert env.gt_calls[0]["workspace_id"] == env.ws_b.id
    if template_owner == "system":
        # Shared runner stays unmutated across per-row worker threads.
        assert runner.organization_id is None


def test_create_eval_instance_prefers_explicit_org_for_agent_evaluator(
    multi_org_preview_env,
):
    """AgentEvaluator receives explicit organization/workspace over template scope."""
    env = multi_org_preview_env

    class _CapturingEvaluator:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    system_agent_template = EvalTemplate.no_workspace_objects.create(
        name=f"agent-system-{uuid.uuid4().hex[:8]}",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
        eval_type="llm",
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "Pass/Fail",
            "rule_prompt": "Judge {{input}}",
            "model": "gpt-4o",
        },
        model="gpt-4o",
    )
    org_a_agent_template = EvalTemplate.no_workspace_objects.create(
        name=f"agent-org-a-{uuid.uuid4().hex[:8]}",
        organization=env.org_a,
        workspace=env.ws_a,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "Pass/Fail",
            "rule_prompt": "Judge {{input}}",
            "model": "gpt-4o",
        },
        model="gpt-4o",
    )

    sys_instance, _ = create_eval_instance(
        _CapturingEvaluator,
        system_agent_template,
        organization_id=str(env.org_b.id),
        workspace_id=str(env.ws_b.id),
    )
    assert sys_instance.kwargs["organization_id"] == str(env.org_b.id)
    assert sys_instance.kwargs["workspace_id"] == str(env.ws_b.id)

    cross_org_instance, _ = create_eval_instance(
        _CapturingEvaluator,
        org_a_agent_template,
        organization_id=str(env.org_b.id),
        workspace_id=None,
    )
    assert cross_org_instance.kwargs["organization_id"] == str(env.org_b.id)
    assert cross_org_instance.kwargs["workspace_id"] == str(env.ws_b.id)
    assert cross_org_instance.kwargs["workspace_id"] != str(env.ws_a.id)
