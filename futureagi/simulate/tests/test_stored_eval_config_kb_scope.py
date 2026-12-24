"""Stored evaluation configs and templates accept only scoped knowledge bases.

Every path that stores an evaluation configuration or user evaluation template
checks knowledge base references (``kb_id``, ``knowledge_base_id``,
``knowledge_bases``, and nested ``params`` / ``run_config`` / ``config`` dicts)
against the caller's organization and active workspace before creating or
updating records.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Column, Dataset, KnowledgeBaseFile
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services.knowledge_base_scope import KnowledgeBaseUnavailable
from model_hub.utils.eval_knowledge_base import (
    extract_config_knowledge_base_ids,
    resolve_eval_knowledge_base,
    validate_eval_config_knowledge_bases,
)
from model_hub.views.eval_runner import EvalTemplateCreateView
from simulate.models import AgentDefinition, RunTest, Scenarios, SimulateEvalConfig
from simulate.models.eval_config import resolve_eval_config_kb_id
from simulate.services.eval_config_edit import EvalConfigEditRefused, update_eval_config
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db


def _make_kb(name: str, *, organization, workspace, deleted: bool = False):
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        deleted=deleted,
    )
    KnowledgeBaseFile._base_manager.filter(pk=kb.pk).update(
        organization=organization,
        workspace=workspace,
        deleted=deleted,
    )
    kb.refresh_from_db()
    return kb


@pytest.fixture
def sibling_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="KB Scope Sibling Workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )


@pytest.fixture
def inactive_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="KB Scope Inactive Workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=False,
    )


@pytest.fixture
def other_org_workspace(user):
    other_org = Organization.objects.create(name="KB Scope Other Org")
    return Workspace.no_workspace_objects.create(
        name="KB Scope Other Org Workspace",
        organization=other_org,
        created_by=user,
        is_default=True,
        is_active=True,
    )


@pytest.fixture
def scoped_kbs(
    organization, workspace, sibling_workspace, inactive_workspace, other_org_workspace
):
    other_org = other_org_workspace.organization
    return {
        "own": _make_kb("own", organization=organization, workspace=workspace),
        "org_level": _make_kb("org-level", organization=organization, workspace=None),
        "sibling": _make_kb(
            "sibling", organization=organization, workspace=sibling_workspace
        ),
        "inactive": _make_kb(
            "inactive", organization=organization, workspace=inactive_workspace
        ),
        "deleted": _make_kb(
            "deleted", organization=organization, workspace=workspace, deleted=True
        ),
        "other_org": _make_kb(
            "other-org", organization=other_org, workspace=other_org_workspace
        ),
        "other_org_legacy": _make_kb(
            "other-org-legacy", organization=other_org, workspace=None
        ),
    }


@pytest.fixture
def eval_template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name=f"kb-scope-template-{uuid.uuid4().hex[:8]}",
        description="Template for KB scope tests",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "required_keys": ["response"],
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
        },
        eval_tags=["llm"],
        criteria="Check {{response}}.",
        model="turing_large",
        visible_ui=True,
    )


@pytest.fixture
def agent_and_scenario(organization, workspace):
    suffix = uuid.uuid4().hex[:8]
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name=f"KB Scope Agent {suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.no_workspace_objects.create(
        name=f"KB Scope Scenario {suffix}",
        source="KB scope scenario source",
        organization=organization,
        workspace=workspace,
    )
    return agent, scenario


@pytest.fixture
def run_test(organization, workspace, agent_and_scenario):
    agent, scenario = agent_and_scenario
    rt = RunTest.no_workspace_objects.create(
        name=f"KB Scope Run {uuid.uuid4().hex[:8]}",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    rt.scenarios.add(scenario)
    return rt


@pytest.fixture
def prompt_fixtures(organization, workspace):
    template = PromptTemplate.no_workspace_objects.create(
        name=f"KB Scope Prompt {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
    )
    version = PromptVersion.objects.create(
        original_template=template,
        template_version="v1",
        is_default=True,
        commit_message="Initial version",
    )
    return template, version


def test_helper_extracts_nested_carriers_and_enforces_workspace_scope(
    organization, workspace, sibling_workspace, inactive_workspace, scoped_kbs
):
    own = scoped_kbs["own"]
    legacy = scoped_kbs["org_level"]
    nested = {
        "knowledge_base_id": str(own.id),
        "params": {"run_config": {"knowledge_bases": [{"id": str(legacy.id)}]}},
    }
    assert len(extract_config_knowledge_base_ids(nested)) == 2

    found = validate_eval_config_knowledge_bases(
        nested, organization=organization, workspace=workspace
    )
    assert set(found) == {own.pk, legacy.pk}

    # Non-default workspace sees its own KB, not default-workspace or org-level KBs.
    sibling_kb = scoped_kbs["sibling"]
    assert (
        resolve_eval_knowledge_base(
            sibling_kb.id, organization=organization, workspace=sibling_workspace
        ).pk
        == sibling_kb.pk
    )
    for blocked in (own.id, legacy.id, scoped_kbs["other_org"].id):
        with pytest.raises(KnowledgeBaseUnavailable):
            resolve_eval_knowledge_base(
                blocked, organization=organization, workspace=sibling_workspace
            )

    # Inactive workspace, deleted KB, other org, and malformed strings are rejected.
    with pytest.raises(KnowledgeBaseUnavailable):
        resolve_eval_knowledge_base(
            scoped_kbs["inactive"].id,
            organization=organization,
            workspace=inactive_workspace,
        )
    for bad in (
        scoped_kbs["deleted"].id,
        scoped_kbs["other_org"].id,
        scoped_kbs["other_org_legacy"].id,
        "not-a-uuid",
        True,
    ):
        with pytest.raises(KnowledgeBaseUnavailable):
            validate_eval_config_knowledge_bases(
                {"knowledge_base_id": bad},
                organization=organization,
                workspace=workspace,
            )

    # A dict directly under knowledge_bases checks every truthy key while
    # keeping single id-key items and list items usable.
    assert set(
        validate_eval_config_knowledge_bases(
            {"knowledge_bases": {str(own.id): True}},
            organization=organization,
            workspace=workspace,
        )
    ) == {own.pk}
    assert set(
        validate_eval_config_knowledge_bases(
            {"knowledge_bases": {"id": str(own.id)}},
            organization=organization,
            workspace=workspace,
        )
    ) == {own.pk}
    for bad_dict in (
        {"id": str(own.id), str(scoped_kbs["other_org"].id): True},
        {str(sibling_kb.id): True},
    ):
        with pytest.raises(KnowledgeBaseUnavailable):
            validate_eval_config_knowledge_bases(
                {"knowledge_bases": bad_dict},
                organization=organization,
                workspace=workspace,
            )

    # Without an active default workspace, org-level KBs are not resolvable.
    no_default_org = Organization.objects.create(name="KB Scope No Default Org")
    no_default_kb = _make_kb("orphan", organization=no_default_org, workspace=None)
    with pytest.raises(KnowledgeBaseUnavailable):
        resolve_eval_knowledge_base(
            no_default_kb.id, organization=no_default_org, workspace=None
        )


@pytest.mark.parametrize("case", ("own", "org_level"))
def test_add_eval_config_accepts_scoped_kb_in_config(
    auth_client, run_test, eval_template, scoped_kbs, case
):
    kb = scoped_kbs[case]
    response = auth_client.post(
        f"/simulate/run-tests/{run_test.id}/eval-configs/",
        {
            "evaluations_config": [
                {
                    "template_id": str(eval_template.id),
                    "name": f"Valid KB {case}",
                    "config": {
                        "knowledge_base_id": str(kb.id),
                        "knowledge_bases": [str(kb.id)],
                    },
                }
            ]
        },
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.data
    assert SimulateEvalConfig.objects.filter(
        run_test=run_test, name=f"Valid KB {case}", deleted=False
    ).exists()


@pytest.mark.parametrize(
    ("case", "entry_patch"),
    [
        ("other_org", lambda _own, kb_id: {"config": {"knowledge_base_id": kb_id}}),
        ("sibling", lambda _own, kb_id: {"config": {"knowledge_bases": [kb_id]}}),
        (
            "other_org",
            lambda _own, kb_id: {
                "config": {"run_config": {"knowledge_base_id": kb_id}}
            },
        ),
        (
            "other_org",
            lambda own, kb_id: {
                "config": {"knowledge_bases": {"id": own, kb_id: True}}
            },
        ),
        ("inactive", lambda _own, kb_id: {"config": {"knowledge_base_id": kb_id}}),
        ("deleted", lambda _own, kb_id: {"kb_id": kb_id, "config": {}}),
    ],
)
def test_add_eval_config_rejects_out_of_scope_kb_atomically(
    auth_client, run_test, eval_template, scoped_kbs, case, entry_patch
):
    own_kb = scoped_kbs["own"]
    bad_kb = scoped_kbs[case]
    response = auth_client.post(
        f"/simulate/run-tests/{run_test.id}/eval-configs/",
        {
            "evaluations_config": [
                {
                    "template_id": str(eval_template.id),
                    "name": "First valid entry",
                    "config": {"knowledge_base_id": str(own_kb.id)},
                },
                {
                    "template_id": str(eval_template.id),
                    "name": "Blocked KB entry",
                    **entry_patch(str(own_kb.id), str(bad_kb.id)),
                },
            ]
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert not SimulateEvalConfig.objects.filter(
        run_test=run_test, deleted=False
    ).exists()


def test_create_run_test_accepts_own_kb_and_rejects_out_of_scope_kb(
    auth_client, agent_and_scenario, eval_template, scoped_kbs
):
    agent, scenario = agent_and_scenario
    ok_resp = auth_client.post(
        "/simulate/run-tests/create/",
        {
            "name": f"ok-run-{uuid.uuid4().hex[:8]}",
            "agent_definition_id": str(agent.id),
            "scenario_ids": [str(scenario.id)],
            "evaluations_config": [
                {
                    "template_id": str(eval_template.id),
                    "name": "Own KB eval",
                    "config": {"knowledge_base_id": str(scoped_kbs["own"].id)},
                }
            ],
        },
        format="json",
    )
    assert ok_resp.status_code == status.HTTP_201_CREATED, ok_resp.data

    before_runs = RunTest.no_workspace_objects.count()
    before_configs = SimulateEvalConfig.no_workspace_objects.count()
    for case, config in (
        ("other_org", {"knowledge_base_id": str(scoped_kbs["other_org"].id)}),
        ("sibling", {"knowledge_bases": [str(scoped_kbs["sibling"].id)]}),
        ("deleted", {"params": {"knowledge_base_id": str(scoped_kbs["deleted"].id)}}),
    ):
        resp = auth_client.post(
            "/simulate/run-tests/create/",
            {
                "name": f"blocked-run-{case}-{uuid.uuid4().hex[:8]}",
                "agent_definition_id": str(agent.id),
                "scenario_ids": [str(scenario.id)],
                "evaluations_config": [
                    {
                        "template_id": str(eval_template.id),
                        "name": f"Blocked {case}",
                        "config": config,
                    }
                ],
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
    assert RunTest.no_workspace_objects.count() == before_runs
    assert SimulateEvalConfig.no_workspace_objects.count() == before_configs


def test_update_eval_config_scopes_both_config_and_kb_id(
    auth_client, organization, workspace, run_test, eval_template, scoped_kbs
):
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=eval_template,
        name="Editable eval",
        config={"knowledge_base_id": str(scoped_kbs["own"].id)},
        mapping={"response": "output"},
        run_test=run_test,
    )
    url = f"/simulate/run-tests/{run_test.id}/eval-configs/{eval_config.id}/update/"

    for payload in (
        {"config": {"knowledge_base_id": str(scoped_kbs["other_org"].id)}},
        {"config": {"knowledge_bases": [str(scoped_kbs["sibling"].id)]}},
        {
            "config": {
                "run_config": {"knowledge_bases": [str(scoped_kbs["deleted"].id)]}
            }
        },
        {"kb_id": str(scoped_kbs["sibling"].id)},
        {"kb_id": str(scoped_kbs["deleted"].id)},
        {"kb_id": str(scoped_kbs["other_org"].id)},
    ):
        resp = auth_client.post(url, payload, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        eval_config.refresh_from_db()
        assert eval_config.config == {"knowledge_base_id": str(scoped_kbs["own"].id)}
        assert eval_config.kb_id_id is None

    # Own KB succeeds on both config and kb_id.
    ok_resp = auth_client.post(
        url,
        {
            "kb_id": str(scoped_kbs["own"].id),
            "config": {"knowledge_bases": [str(scoped_kbs["org_level"].id)]},
        },
        format="json",
    )
    assert ok_resp.status_code == status.HTTP_200_OK, ok_resp.data
    eval_config.refresh_from_db()
    assert eval_config.kb_id_id == scoped_kbs["own"].id
    assert eval_config.config["knowledge_bases"] == [str(scoped_kbs["org_level"].id)]

    # Service-level check without ambient workspace context rejects sibling/foreign
    # across both config and kb_id.
    clear_workspace_context()
    kb_missing = "Knowledge base not found"
    for bad in (
        scoped_kbs["sibling"].id,
        scoped_kbs["other_org"].id,
        scoped_kbs["deleted"].id,
    ):
        for bad_update in (
            {"config": {"knowledge_base_id": str(bad)}},
            {"kb_id": str(bad)},
        ):
            with pytest.raises(EvalConfigEditRefused, match=kb_missing):
                update_eval_config(
                    eval_config,
                    bad_update,
                    organization=organization,
                    workspace=None,
                )


def test_prompt_simulation_create_scopes_kb_in_evaluations_config(
    auth_client, agent_and_scenario, eval_template, prompt_fixtures, scoped_kbs
):
    _, scenario = agent_and_scenario
    prompt_template, prompt_version = prompt_fixtures
    url = f"/simulate/prompt-templates/{prompt_template.id}/simulations/"

    before_runs = RunTest.no_workspace_objects.count()
    for case, config in (
        ("other_org", {"knowledge_base_id": str(scoped_kbs["other_org"].id)}),
        ("sibling", {"knowledge_bases": [str(scoped_kbs["sibling"].id)]}),
        ("deleted", {"knowledge_base_id": str(scoped_kbs["deleted"].id)}),
    ):
        resp = auth_client.post(
            url,
            {
                "name": f"prompt-sim-blocked-{case}-{uuid.uuid4().hex[:8]}",
                "prompt_version_id": str(prompt_version.id),
                "scenario_ids": [str(scenario.id)],
                "evaluations_config": [
                    {
                        "template_id": str(eval_template.id),
                        "name": f"Prompt blocked {case}",
                        "config": config,
                    }
                ],
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
    assert RunTest.no_workspace_objects.count() == before_runs

    ok_resp = auth_client.post(
        url,
        {
            "name": f"prompt-sim-ok-{uuid.uuid4().hex[:8]}",
            "prompt_version_id": str(prompt_version.id),
            "scenario_ids": [str(scenario.id)],
            "evaluations_config": [
                {
                    "template_id": str(eval_template.id),
                    "name": "Prompt own KB",
                    "config": {"knowledge_base_id": str(scoped_kbs["own"].id)},
                }
            ],
        },
        format="json",
    )
    assert ok_resp.status_code == status.HTTP_201_CREATED, ok_resp.data


def test_eval_template_v2_create_and_update_reject_out_of_scope_kbs(
    auth_client, eval_template, scoped_kbs
):
    before_count = EvalTemplate.no_workspace_objects.count()
    for case, is_draft in (
        ("other_org", False),
        ("sibling", False),
        ("deleted", False),
        ("other_org", True),
    ):
        resp = auth_client.post(
            "/model-hub/eval-templates/create-v2/",
            {
                "name": f"kb-v2-{case}-{uuid.uuid4().hex[:8]}",
                "eval_type": "agent",
                "model": "turing_large",
                "output_type": "pass_fail",
                "instructions": "Judge {{response}} carefully.",
                "mode": "agent",
                "knowledge_bases": [str(scoped_kbs[case].id)],
                "is_draft": is_draft,
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
    assert EvalTemplate.no_workspace_objects.count() == before_count

    ok_create = auth_client.post(
        "/model-hub/eval-templates/create-v2/",
        {
            "name": f"kb-v2-own-{uuid.uuid4().hex[:8]}",
            "eval_type": "agent",
            "model": "turing_large",
            "output_type": "pass_fail",
            "instructions": "Judge {{response}} carefully.",
            "mode": "agent",
            "knowledge_bases": [str(scoped_kbs["own"].id)],
            "is_draft": False,
        },
        format="json",
    )
    assert ok_create.status_code == status.HTTP_200_OK, ok_create.data

    update_url = f"/model-hub/eval-templates/{eval_template.id}/update/"
    original_config = dict(eval_template.config or {})
    for case in ("other_org", "sibling", "deleted"):
        resp = auth_client.put(
            update_url,
            {"knowledge_bases": [str(scoped_kbs[case].id)]},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        eval_template.refresh_from_db()
        assert eval_template.config == original_config

    ok_update = auth_client.put(
        update_url,
        {"knowledge_bases": [str(scoped_kbs["own"].id)]},
        format="json",
    )
    assert ok_update.status_code == status.HTTP_200_OK, ok_update.data
    eval_template.refresh_from_db()
    assert eval_template.config["knowledge_bases"] == [str(scoped_kbs["own"].id)]


def test_legacy_eval_template_create_and_update_reject_out_of_scope_kbs(
    auth_client, eval_template, scoped_kbs
):
    before_count = EvalTemplate.no_workspace_objects.count()
    for config in (
        {"knowledge_base_id": str(scoped_kbs["other_org"].id)},
        {"knowledge_bases": [str(scoped_kbs["sibling"].id)]},
        {
            "knowledge_bases": {
                "id": str(scoped_kbs["own"].id),
                str(scoped_kbs["other_org"].id): True,
            }
        },
    ):
        resp = auth_client.post(
            "/model-hub/eval-template/create/",
            {
                "name": f"legacy-create-{uuid.uuid4().hex[:8]}",
                "owner": OwnerChoices.USER.value,
                "config": config,
                "eval_tags": ["llm"],
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data

    custom_resp = auth_client.post(
        "/model-hub/create_custom_evals/",
        {
            "name": f"custom-create-{uuid.uuid4().hex[:8]}",
            "required_keys": ["response"],
            "criteria": "Check {{response}}.",
            "config": {
                "config": {"knowledge_base_id": str(scoped_kbs["other_org"].id)}
            },
        },
        format="json",
    )
    assert custom_resp.status_code == status.HTTP_400_BAD_REQUEST, custom_resp.data
    assert "Knowledge base not found in this workspace." in str(custom_resp.data)
    assert EvalTemplate.no_workspace_objects.count() == before_count

    original_config = dict(eval_template.config or {})
    legacy_update = auth_client.post(
        "/model-hub/update-eval-template/",
        {
            "eval_template_id": str(eval_template.id),
            "function_eval": True,
            "config": {
                "config": {"knowledge_base_id": str(scoped_kbs["other_org"].id)}
            },
        },
        format="json",
    )
    assert legacy_update.status_code == status.HTTP_400_BAD_REQUEST, legacy_update.data
    eval_template.refresh_from_db()
    assert eval_template.config == original_config

    ok_legacy_update = auth_client.post(
        "/model-hub/update-eval-template/",
        {
            "eval_template_id": str(eval_template.id),
            "function_eval": True,
            "config": {"config": {"knowledge_base_id": str(scoped_kbs["own"].id)}},
        },
        format="json",
    )
    assert ok_legacy_update.status_code == status.HTTP_200_OK, ok_legacy_update.data
    eval_template.refresh_from_db()
    assert eval_template.config["config"]["knowledge_base_id"] == str(
        scoped_kbs["own"].id
    )

    # A previously deleted stored KB reference must not block unrelated
    # function_eval edits, while newly added out-of-scope KBs are still refused.
    eval_template.config = {
        **(eval_template.config or {}),
        "knowledge_base_id": str(scoped_kbs["deleted"].id),
    }
    eval_template.save(update_fields=["config"])
    unrelated_update = auth_client.post(
        "/model-hub/update-eval-template/",
        {
            "eval_template_id": str(eval_template.id),
            "function_eval": True,
            "config": {"config": {"threshold": 0.7}},
        },
        format="json",
    )
    assert unrelated_update.status_code == status.HTTP_200_OK, unrelated_update.data
    eval_template.refresh_from_db()
    assert eval_template.config["config"] == {"threshold": 0.7}

    config_after_unrelated = dict(eval_template.config or {})
    sibling_kb_id = str(scoped_kbs["sibling"].id)
    bad_update = auth_client.post(
        "/model-hub/update-eval-template/",
        {
            "eval_template_id": str(eval_template.id),
            "function_eval": True,
            "config": {"config": {"knowledge_base_id": sibling_kb_id}},
        },
        format="json",
    )
    assert bad_update.status_code == status.HTTP_400_BAD_REQUEST, bad_update.data
    eval_template.refresh_from_db()
    assert eval_template.config == config_after_unrelated

    ok_legacy = auth_client.post(
        "/model-hub/eval-template/create/",
        {
            "name": f"legacy-create-ok-{uuid.uuid4().hex[:8]}",
            "owner": OwnerChoices.USER.value,
            "config": {"knowledge_base_id": str(scoped_kbs["own"].id)},
            "eval_tags": ["llm"],
        },
        format="json",
    )
    assert ok_legacy.status_code == status.HTTP_200_OK, ok_legacy.data

    ok_custom = auth_client.post(
        "/model-hub/create_custom_evals/",
        {
            "name": f"custom-create-ok-{uuid.uuid4().hex[:8]}",
            "required_keys": ["response"],
            "criteria": "Check {{response}}.",
            "config": {"config": {"knowledge_base_id": str(scoped_kbs["own"].id)}},
        },
        format="json",
    )
    assert ok_custom.status_code == status.HTTP_200_OK, ok_custom.data


def test_dataset_eval_metric_edit_scopes_kb_to_workspace(
    auth_client, user, organization, workspace, eval_template, scoped_kbs
):
    dataset = Dataset.no_workspace_objects.create(
        name=f"KB Scope Dataset {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
    )
    output_column = Column.no_workspace_objects.create(
        name="Output Column",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(output_column.id)]
    dataset.save(update_fields=["column_order"])
    metric = UserEvalMetric.no_workspace_objects.create(
        name="kb-scope-edit-metric",
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        template=eval_template,
        status=StatusType.NOT_STARTED.value,
        config={"mapping": {"response": "Output Column"}},
    )
    url = f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/"
    original_config = dict(metric.config)

    for case in ("sibling", "other_org", "deleted", "inactive"):
        resp = auth_client.post(
            url,
            {
                "config": {"mapping": {"response": "Output Column"}},
                "kb_id": str(scoped_kbs[case].id),
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
        assert "Knowledge base not found in this workspace." in str(resp.data)
        metric.refresh_from_db()
        assert metric.kb_id is None
        assert metric.config == original_config

    with patch("model_hub.views.develop_dataset.run_evaluation_task.apply_async"):
        ok_resp = auth_client.post(
            url,
            {
                "config": {"mapping": {"response": "Output Column"}},
                "kb_id": str(scoped_kbs["own"].id),
            },
            format="json",
        )
    assert ok_resp.status_code == status.HTTP_200_OK, ok_resp.data
    metric.refresh_from_db()
    assert metric.kb_id == scoped_kbs["own"].id

    # Missing request.organization must not fall back to request.user.organization.
    no_org_client = APIClient()
    no_org_client.force_authenticate(user=user)
    no_org_resp = no_org_client.post(
        url,
        {
            "config": {"mapping": {"response": "Output Column"}},
            "kb_id": str(scoped_kbs["org_level"].id),
        },
        format="json",
    )
    assert no_org_resp.status_code == status.HTTP_404_NOT_FOUND, no_org_resp.data
    metric.refresh_from_db()
    assert metric.kb_id == scoped_kbs["own"].id


def test_inactive_workspace_endpoint_rejects_kb(
    user, organization, inactive_workspace, scoped_kbs
):
    before_count = EvalTemplate.no_workspace_objects.count()
    request = APIRequestFactory().post(
        "/model-hub/eval-template/create/",
        {
            "name": f"inactive-ws-{uuid.uuid4().hex[:8]}",
            "owner": OwnerChoices.USER.value,
            "config": {"knowledge_base_id": str(scoped_kbs["inactive"].id)},
            "eval_tags": ["llm"],
        },
        format="json",
    )
    force_authenticate(request, user=user)
    request.organization = organization
    request.workspace = inactive_workspace

    response = EvalTemplateCreateView.as_view()(request)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert "Knowledge base not found in this workspace." in str(response.data)
    assert EvalTemplate.no_workspace_objects.count() == before_count


def test_create_run_test_stores_top_level_kb_id(
    auth_client, agent_and_scenario, eval_template, scoped_kbs
):
    agent, scenario = agent_and_scenario
    own_kb = scoped_kbs["own"]
    run_name = f"kb-store-run-{uuid.uuid4().hex[:8]}"

    resp = auth_client.post(
        "/simulate/run-tests/create/",
        {
            "name": run_name,
            "agent_definition_id": str(agent.id),
            "scenario_ids": [str(scenario.id)],
            "evaluations_config": [
                {
                    "template_id": str(eval_template.id),
                    "name": "kb eval",
                    "kb_id": str(own_kb.id),
                    "config": {},
                },
                {
                    "template_id": str(eval_template.id),
                    "name": "no kb eval",
                    "config": {},
                },
            ],
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_201_CREATED, resp.data

    created_run = RunTest.no_workspace_objects.get(name=run_name)
    kb_cfg = SimulateEvalConfig.objects.get(run_test=created_run, name="kb eval")
    no_kb_cfg = SimulateEvalConfig.objects.get(run_test=created_run, name="no kb eval")
    assert kb_cfg.kb_id_id == own_kb.id
    assert resolve_eval_config_kb_id(kb_cfg) == str(own_kb.id)
    assert no_kb_cfg.kb_id_id is None


def test_add_eval_configs_stores_top_level_kb_id(
    auth_client, run_test, eval_template, scoped_kbs
):
    own_kb = scoped_kbs["own"]
    resp = auth_client.post(
        f"/simulate/run-tests/{run_test.id}/eval-configs/",
        {
            "evaluations_config": [
                {
                    "template_id": str(eval_template.id),
                    "name": "added kb eval",
                    "kb_id": str(own_kb.id),
                    "config": {},
                }
            ]
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_201_CREATED, resp.data

    created = SimulateEvalConfig.objects.get(run_test=run_test, name="added kb eval")
    assert created.kb_id_id == own_kb.id
    assert resolve_eval_config_kb_id(created) == str(own_kb.id)


def test_prompt_simulation_create_stores_top_level_kb_id(
    auth_client, agent_and_scenario, eval_template, prompt_fixtures, scoped_kbs
):
    _, scenario = agent_and_scenario
    prompt_template, prompt_version = prompt_fixtures
    own_kb = scoped_kbs["own"]
    sim_name = f"prompt-kb-store-{uuid.uuid4().hex[:8]}"

    resp = auth_client.post(
        f"/simulate/prompt-templates/{prompt_template.id}/simulations/",
        {
            "name": sim_name,
            "prompt_version_id": str(prompt_version.id),
            "scenario_ids": [str(scenario.id)],
            "evaluations_config": [
                {
                    "template_id": str(eval_template.id),
                    "name": "prompt kb eval",
                    "kb_id": str(own_kb.id),
                    "config": {},
                }
            ],
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_201_CREATED, resp.data

    created_run = RunTest.no_workspace_objects.get(name=sim_name)
    created = SimulateEvalConfig.objects.get(
        run_test=created_run, name="prompt kb eval"
    )
    assert created.kb_id_id == own_kb.id
    assert resolve_eval_config_kb_id(created) == str(own_kb.id)
