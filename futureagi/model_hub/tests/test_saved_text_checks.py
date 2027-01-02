"""Legacy text bindings validate their settings at execution, not on read."""

import pytest

from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from agentic_eval.core_evals.fi_utils.tests._local_sandbox_harness import (
    patch_local_executor,
)
from model_hub.management.commands.seed_system_evals import seed_evals
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptEvalConfig, PromptVersion
from model_hub.tests.test_eval_partial_inputs import (
    _make_runner,
    dataset_with_two_columns,
)
from model_hub.tests.test_function_params_surfaces import (
    observe_project_for_eval,
    prompt_template,
    simulate_run_test,
)
from model_hub.views.utils.evals import failed_evaluation_reason
from simulate.models.eval_config import SimulateEvalConfig
from tracer.models.custom_eval_config import CustomEvalConfig

__all__ = [
    "dataset_with_two_columns",
    "observe_project_for_eval",
    "prompt_template",
    "simulate_run_test",
]

pytestmark = pytest.mark.django_db


@pytest.fixture
def contains(monkeypatch):
    seed_evals(force=True)
    patch_local_executor(monkeypatch)
    return EvalTemplate.no_workspace_objects.get(owner="system", name="contains")


@pytest.mark.parametrize("shape", ["inner", "mapped", "params", "absent"])
def test_saved_check_survives_upgrade(
    auth_client,
    user,
    workspace,
    organization,
    contains,
    dataset_with_two_columns,
    prompt_template,
    simulate_run_test,
    observe_project_for_eval,
    shape,
):
    ds = dataset_with_two_columns
    dataset = ds["dataset"]
    for field, value in (("cell_a", "hello world"), ("cell_b", "hello")):
        ds[field].value = value
        ds[field].save()
    mapping = {"text": str(ds["col_a"].id)}
    settings = {}
    if shape == "mapped":
        mapping["keyword"] = str(ds["col_b"].id)
    elif shape != "absent":
        settings["config" if shape == "inner" else "params"] = {"keyword": "hello"}
    runner, metric = _make_runner(contains, dataset, user, workspace, organization)
    metric.config = {"mapping": mapping, "reason_column": True, **settings}
    metric.save()
    prompt = prompt_template
    PromptVersion.objects.create(
        original_template=prompt,
        template_version="v1",
        prompt_config_snapshot={},
        variable_names={},
    )
    fields = {"text": "output", **({"keyword": "kw"} if shape == "mapped" else {})}
    PromptEvalConfig.objects.create(
        name="old",
        prompt_template=prompt,
        eval_template=contains,
        mapping=fields,
        config=settings,
        user=user,
    )
    sim = SimulateEvalConfig.objects.create(
        name="old",
        run_test=simulate_run_test,
        eval_template=contains,
        mapping=fields,
        config=settings,
    )
    trace = CustomEvalConfig.objects.create(
        name="old",
        project=observe_project_for_eval,
        eval_template=contains,
        mapping=fields,
        config=settings,
    )
    for url in (
        f"/model-hub/prompt-templates/{prompt.id}/evaluation-configs/",
        f'/model-hub/prompt-templates/{prompt.id}/evaluations/?versions=["v1"]',
        f"/model-hub/develops/{dataset.id}/get_eval_structure/{metric.id}/?eval_type=user",
        f"/simulate/run-tests/{simulate_run_test.id}/eval-configs/{sim.id}/get-structure/",
    ):
        assert auth_client.get(url).status_code == 200, url
    assert (
        auth_client.patch(
            f"/tracer/custom-eval-config/{trace.id}/",
            {"name": "renamed"},
            format="json",
        ).status_code
        == 200
    )
    assert (
        auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "name": "new",
                "template_id": str(contains.id),
                "run": False,
                "config": metric.config,
            },
            format="json",
        ).status_code
        == 200
    )
    if shape == "absent":
        with pytest.raises(EvalConfigError) as exc:
            runner._run_evaluation(ds["row"], mapping, config=metric.config)
        assert failed_evaluation_reason(exc.value) == "keyword is required"
    else:
        result = runner._run_evaluation(ds["row"], mapping, config=metric.config)[0]
        assert result.eval_results[0]["failure"] is False


def test_sdk_and_ci_accept_old_keyword_values(
    api_client, organization, workspace, contains
):
    from accounts.models.user import OrgApiKey
    from sdk.serializers.eval_ci_cd import CICDEvaluationItemSerializer

    key = OrgApiKey.no_workspace_objects.create(
        organization=organization, workspace=workspace, type="system"
    )
    api_client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    for params in (
        {"keyword": 42},
        {"keyword": True},
        {"keyword": "hello", "note": "kept"},
        {"keyword": "HELLO", "case_sensitive": ""},
    ):
        text = "hello 42 True"
        config = {"params": params}
        CICDEvaluationItemSerializer().validate_for_scope(
            {"eval_template": "contains", "inputs": {"text": [text]}, "config": config},
            organization,
            workspace,
        )
        response = api_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "is_async": False,
                "eval_name": "contains",
                "inputs": {"text": text},
                "config": config,
            },
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["result"][0]["evaluations"][0]["output"] == "Passed"
