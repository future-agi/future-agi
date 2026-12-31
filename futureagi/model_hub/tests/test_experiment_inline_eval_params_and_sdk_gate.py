"""API and unit tests for inline experiment eval parameter validation."""

from __future__ import annotations

import re
from unittest.mock import patch

import pytest
from django.conf import settings

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentsTable
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.utils.function_eval_params import normalize_eval_runtime_config
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)


@pytest.fixture
def exp_org(db):
    return Organization.objects.create(name="Eval Params Org")


@pytest.fixture
def exp_user(db, exp_org):
    return User.objects.create_user(
        email="eval-params-test@example.com",
        password="testpassword123",
        name="Eval Params User",
        organization=exp_org,
    )


@pytest.fixture
def exp_workspace(db, exp_org, exp_user):
    return Workspace.objects.create(
        name="Eval Params Workspace",
        organization=exp_org,
        is_default=True,
        created_by=exp_user,
    )


@pytest.fixture
def exp_client(exp_user, exp_workspace):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=exp_user)
    client.set_workspace(exp_workspace)
    set_workspace_context(workspace=exp_workspace, organization=exp_user.organization)
    settings.CURRENT_WORKSPACE = exp_workspace
    settings.ORGANIZATION = exp_user.organization
    yield client
    client.stop_workspace_injection()
    clear_workspace_context()


@pytest.fixture
def word_count_template(db):
    template, _ = EvalTemplate.no_workspace_objects.update_or_create(
        name="word_count_in_range",
        owner="system",
        organization=None,
        defaults={
            "description": "Checks if word count is in range",
            "eval_id": 151,
            "eval_type": "code",
            "eval_tags": ["Output Validation"],
            "config": {
                "required_keys": ["text"],
                "output": "Pass/Fail",
                "eval_type_id": "CustomCodeEval",
                "config": {},
                "function_params_schema": {
                    "min_words": {"type": "integer", "required": True, "minimum": 0},
                    "max_words": {"type": "integer", "required": True, "minimum": 1},
                },
            },
            "workspace": None,
            "deleted": False,
        },
    )
    return template


@pytest.fixture
def exp_dataset_and_prompt(db, exp_org, exp_workspace, exp_user):
    ds = Dataset.objects.create(
        name="Word Count Dataset",
        organization=exp_org,
        workspace=exp_workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    text_col = Column.objects.create(
        name="output",
        dataset=ds,
        data_type=DataTypeChoices.TEXT.value,
        source="OTHERS",
    )
    ds.column_order = [str(text_col.id)]
    ds.save(update_fields=["column_order"])

    pt = PromptTemplate.objects.create(
        name="Word Count Prompt",
        organization=exp_org,
        workspace=exp_workspace,
        created_by=exp_user,
    )
    pv = PromptVersion.objects.create(
        original_template=pt,
        template_version="v0.0.1",
        prompt_config_snapshot=[
            {
                "messages": [{"role": "user", "content": "Say hello"}],
                "configuration": {"model": "gpt-4o-mini"},
            }
        ],
    )
    return ds, text_col, pt, pv


def test_normalize_eval_runtime_config_requires_word_count_params_and_accepts_valid_values():
    template_config = {
        "function_params_schema": {
            "min_words": {"type": "integer", "required": True},
            "max_words": {"type": "integer", "required": True},
        }
    }

    with pytest.raises(ValueError, match="min_words is required"):
        normalize_eval_runtime_config(template_config, {"mapping": {"text": "col-1"}})

    normalized = normalize_eval_runtime_config(
        template_config,
        {"mapping": {"text": "col-1"}, "params": {"min_words": "1", "max_words": "30"}},
    )
    assert normalized["params"] == {"min_words": 1, "max_words": 30}
    assert normalized["mapping"] == {"text": "col-1"}


@pytest.mark.django_db
def test_v2_experiment_create_and_update_validate_and_coerce_word_count_params(
    exp_client, exp_dataset_and_prompt, word_count_template
):
    ds, text_col, pt, pv = exp_dataset_and_prompt

    def _payload(name: str, eval_config: dict):
        return {
            "name": name,
            "dataset_id": str(ds.id),
            "experiment_type": "llm",
            "prompt_config": [
                {
                    "name": "Prompt 1",
                    "prompt_id": str(pt.id),
                    "prompt_version": str(pv.id),
                    "model": "gpt-4o-mini",
                }
            ],
            "user_eval_metrics": [
                {
                    "template_id": str(word_count_template.id),
                    "name": "Word Count",
                    "config": eval_config,
                }
            ],
        }

    with patch(
        "tfc.temporal.experiments.start_experiment_v2_workflow",
        return_value="wf-test-1",
    ) as mock_wf:
        # 1a. Create without params -> 400 rejecting missing required param
        bad_resp = exp_client.post(
            "/model-hub/experiments/v2/",
            _payload(
                "Word Count Missing Params", {"mapping": {"text": str(text_col.id)}}
            ),
            format="json",
        )
        assert bad_resp.status_code == 400, bad_resp.data
        assert "min_words is required" in str(
            bad_resp.data
        ) or "max_words is required" in str(bad_resp.data)

        # 1b. Create missing min_words specifically -> 400 with "min_words is required"
        bad_min_resp = exp_client.post(
            "/model-hub/experiments/v2/",
            _payload(
                "Word Count Missing Min",
                {"mapping": {"text": str(text_col.id)}, "params": {"max_words": "30"}},
            ),
            format="json",
        )
        assert bad_min_resp.status_code == 400, bad_min_resp.data
        assert "min_words is required" in str(bad_min_resp.data)

        # 2. Create with string params -> succeeds and persists coerced ints {1, 30}
        good_resp = exp_client.post(
            "/model-hub/experiments/v2/",
            _payload(
                "Word Count Valid Params",
                {
                    "mapping": {"text": str(text_col.id)},
                    "params": {"min_words": "1", "max_words": "30"},
                },
            ),
            format="json",
        )
        assert good_resp.status_code in (200, 201), good_resp.data
        match = re.search(r"experiment_id=([0-9a-f-]+)", str(good_resp.data))
        assert match is not None, good_resp.data
        exp_id = match.group(1)

        experiment = ExperimentsTable.objects.get(id=exp_id)
        metric = experiment.user_eval_template_ids.get()
        assert metric.config["params"] == {"min_words": 1, "max_words": 30}

        # 3. Update missing min_words -> 400 with "min_words is required"
        snap_col = Column.objects.filter(
            dataset=experiment.snapshot_dataset, name="output"
        ).first()
        snap_col_id = str(snap_col.id) if snap_col else str(text_col.id)
        bad_put = exp_client.put(
            f"/model-hub/experiments/v2/{exp_id}/",
            {
                "user_eval_metrics": [
                    {
                        "template_id": str(word_count_template.id),
                        "name": "Word Count Updated Bad",
                        "config": {
                            "mapping": {"text": snap_col_id},
                            "params": {"max_words": "30"},
                        },
                    }
                ]
            },
            format="json",
        )
        assert bad_put.status_code == 400, bad_put.data
        assert "min_words is required" in str(bad_put.data)

        # 4. Update with valid string params -> succeeds and persists coerced ints {2, 40}
        good_put = exp_client.put(
            f"/model-hub/experiments/v2/{exp_id}/",
            {
                "user_eval_metrics": [
                    {
                        "template_id": str(word_count_template.id),
                        "name": "Word Count Updated Good",
                        "config": {
                            "mapping": {"text": snap_col_id},
                            "params": {"min_words": "2", "max_words": "40"},
                        },
                    }
                ]
            },
            format="json",
        )
        assert good_put.status_code == 200, good_put.data
        updated_metric = UserEvalMetric.objects.get(
            id__in=experiment.user_eval_template_ids.values_list("id", flat=True),
            name="Word Count Updated Good",
        )
        assert updated_metric.config["params"] == {"min_words": 2, "max_words": 40}

        # 5. In-place params-only PUT on existing metric ID -> coerces ints & triggers re-run
        mock_wf.reset_mock()
        inplace_put = exp_client.put(
            f"/model-hub/experiments/v2/{exp_id}/",
            {
                "user_eval_metrics": [
                    {
                        "id": str(updated_metric.id),
                        "template_id": str(word_count_template.id),
                        "name": updated_metric.name,
                        "config": {
                            "mapping": {"text": snap_col_id},
                            "params": {"min_words": "5", "max_words": "50"},
                        },
                    }
                ]
            },
            format="json",
        )
        assert inplace_put.status_code == 200, inplace_put.data
        updated_metric.refresh_from_db()
        assert updated_metric.config["params"] == {"min_words": 5, "max_words": 50}
        assert mock_wf.called


@pytest.fixture
def optional_param_code_template(db):
    template, _ = EvalTemplate.no_workspace_objects.update_or_create(
        name="qa_optional_param_code_eval",
        owner="system",
        organization=None,
        defaults={
            "description": "Code eval whose only param is optional",
            "eval_id": 9151,
            "eval_type": "code",
            "eval_tags": ["Output Validation"],
            "config": {
                "required_keys": ["text"],
                "output": "Pass/Fail",
                "eval_type_id": "CustomCodeEval",
                "config": {},
                "function_params_schema": {
                    "min_length": {"type": "integer", "required": False},
                },
            },
            "workspace": None,
            "deleted": False,
        },
    )
    return template


def _create_experiment_with_eval(
    client, ds, pt, pv, text_col, template, params, **config
) -> ExperimentsTable:
    eval_config = {"mapping": {"text": str(text_col.id)}, **config}
    if params is not None:
        eval_config["params"] = params
    resp = client.post(
        "/model-hub/experiments/v2/",
        {
            "name": f"Old Row {template.name}",
            "dataset_id": str(ds.id),
            "experiment_type": "llm",
            "prompt_config": [
                {
                    "name": "Prompt 1",
                    "prompt_id": str(pt.id),
                    "prompt_version": str(pv.id),
                    "model": "gpt-4o-mini",
                }
            ],
            "user_eval_metrics": [
                {
                    "template_id": str(template.id),
                    "name": "Old Row Eval",
                    "config": eval_config,
                }
            ],
        },
        format="json",
    )
    assert resp.status_code in (200, 201), resp.data
    match = re.search(r"experiment_id=([0-9a-f-]+)", str(resp.data))
    assert match is not None, resp.data
    return ExperimentsTable.objects.get(id=match.group(1))


def _strip_stored_params(metric: UserEvalMetric) -> dict:
    """Make the metric look like a row saved before params were checked."""
    config = dict(metric.config or {})
    config.pop("params", None)
    UserEvalMetric.objects.filter(id=metric.id).update(config=config)
    metric.refresh_from_db()
    assert "params" not in metric.config
    return config


def _unchanged_entry(metric: UserEvalMetric) -> dict:
    stored = metric.config or {}
    return {
        "id": str(metric.id),
        "template_id": str(metric.template_id),
        "name": metric.name,
        "model": metric.model,
        "error_localizer": metric.error_localizer,
        "kb_id": str(metric.kb_id) if metric.kb_id else None,
        "config": {
            "mapping": stored.get("mapping", {}),
            "config": stored.get("config", {}),
        },
    }


@pytest.mark.django_db
@pytest.mark.parametrize("old_template", ["word_count", "optional_param"])
def test_v2_update_keeps_unchanged_pre_fix_row_without_params(
    old_template,
    exp_client,
    exp_dataset_and_prompt,
    word_count_template,
    optional_param_code_template,
):
    """A row stored without params, sent back unchanged next to another
    change, is neither refused nor rewritten nor re-run."""
    ds, text_col, pt, pv = exp_dataset_and_prompt
    if old_template == "word_count":
        template, create_params = (
            word_count_template,
            {
                "min_words": "1",
                "max_words": "30",
            },
        )
    else:
        template, create_params = optional_param_code_template, {}

    with patch(
        "tfc.temporal.experiments.start_experiment_v2_workflow",
        return_value="wf-test-old-row",
    ) as mock_wf:
        experiment = _create_experiment_with_eval(
            exp_client, ds, pt, pv, text_col, template, create_params
        )
        old_metric = experiment.user_eval_template_ids.get()
        stored_config = _strip_stored_params(old_metric)
        snap_col_id = old_metric.config["mapping"]["text"]

        mock_wf.reset_mock()
        resp = exp_client.put(
            f"/model-hub/experiments/v2/{experiment.id}/",
            {
                "user_eval_metrics": [
                    _unchanged_entry(old_metric),
                    {
                        "template_id": str(word_count_template.id),
                        "name": "Second Eval",
                        "config": {
                            "mapping": {"text": snap_col_id},
                            "params": {"min_words": "2", "max_words": "40"},
                        },
                    },
                ]
            },
            format="json",
        )

    assert resp.status_code == 200, resp.data
    old_metric.refresh_from_db()
    assert old_metric.config == stored_config
    assert experiment.user_eval_template_ids.count() == 2

    new_metric = experiment.user_eval_template_ids.exclude(id=old_metric.id).get()
    assert new_metric.config["params"] == {"min_words": 2, "max_words": 40}

    assert mock_wf.call_count == 1
    rerun_ids = mock_wf.call_args.kwargs["rerun_eval_template_ids"]
    assert str(old_metric.id) not in rerun_ids
    assert str(new_metric.id) in rerun_ids


@pytest.mark.django_db
def test_v2_update_still_checks_params_when_pre_fix_row_changes_them(
    exp_client, exp_dataset_and_prompt, word_count_template
):
    """Changing params on a pre-fix row still goes through the params check."""
    ds, text_col, pt, pv = exp_dataset_and_prompt
    with patch(
        "tfc.temporal.experiments.start_experiment_v2_workflow",
        return_value="wf-test-old-row-change",
    ):
        experiment = _create_experiment_with_eval(
            exp_client,
            ds,
            pt,
            pv,
            text_col,
            word_count_template,
            {"min_words": "1", "max_words": "30"},
        )
        old_metric = experiment.user_eval_template_ids.get()
        _strip_stored_params(old_metric)

        entry = _unchanged_entry(old_metric)
        entry["config"]["params"] = {"max_words": "30"}
        resp = exp_client.put(
            f"/model-hub/experiments/v2/{experiment.id}/",
            {"user_eval_metrics": [entry]},
            format="json",
        )

    assert resp.status_code == 400, resp.data
    assert "min_words is required" in str(resp.data)


@pytest.mark.django_db
def test_v2_accepts_a_score_map_older_than_the_evaluators_choices(
    exp_client, exp_dataset_and_prompt, optional_param_code_template
):
    """The web app saves the evaluator's whole score map with it and sends it
    back on every save, so it can name choices the evaluator no longer has."""
    ds, text_col, pt, pv = exp_dataset_and_prompt
    template = optional_param_code_template
    old_scores = {"Good": 1, "Bad": 0}
    EvalTemplate.no_workspace_objects.filter(id=template.id).update(
        choices=["Good", "Fair", "Poor"],
        choice_scores={"Good": 1, "Fair": 0.5, "Poor": 0},
    )

    with patch(
        "tfc.temporal.experiments.start_experiment_v2_workflow",
        return_value="wf-test-old-scores",
    ):
        experiment = _create_experiment_with_eval(
            exp_client,
            ds,
            pt,
            pv,
            text_col,
            template,
            {},
            choice_scores=old_scores,
        )
        metric = experiment.user_eval_template_ids.get()
        assert metric.config["choice_scores"] == old_scores

        def put(choice_scores):
            entry = _unchanged_entry(metric)
            entry["config"]["choice_scores"] = choice_scores
            return exp_client.put(
                f"/model-hub/experiments/v2/{experiment.id}/",
                {"user_eval_metrics": [entry]},
                format="json",
            )

        unchanged = put(old_scores)
        out_of_range = put({"Good": 5, "Bad": 0})

    assert unchanged.status_code == 200, unchanged.data
    assert out_of_range.status_code == 400, out_of_range.data
    assert "'Good' must be between 0 and 1" in str(out_of_range.data)


@pytest.mark.django_db
@pytest.mark.parametrize("state", [StatusType.RUNNING.value, StatusType.QUEUED.value])
def test_v2_eval_only_update_is_scored_after_the_run_that_is_going(
    state, exp_client, exp_dataset_and_prompt, word_count_template
):
    """An evaluation-only edit restarts the experiment's workflow, which
    would stop the run that is going: it is saved, and scored when that run
    has ended. One that cannot be queued is rolled back."""
    ds, text_col, pt, pv = exp_dataset_and_prompt
    with patch(
        "tfc.temporal.experiments.start_experiment_v2_workflow",
        return_value="wf-test-eval-only-running",
    ) as mock_wf:
        experiment = _create_experiment_with_eval(
            exp_client,
            ds,
            pt,
            pv,
            text_col,
            word_count_template,
            {"min_words": "1", "max_words": "30"},
        )
        old_metric = experiment.user_eval_template_ids.get()
        snap_col_id = old_metric.config["mapping"]["text"]
        ExperimentsTable.objects.filter(id=experiment.id).update(status=state)
        payload = {
            "user_eval_metrics": [
                {
                    "id": str(old_metric.id),
                    "template_id": str(word_count_template.id),
                    "name": old_metric.name,
                    "config": {
                        "mapping": {"text": snap_col_id},
                        "params": {"min_words": "1", "max_words": "30"},
                    },
                },
                {
                    "template_id": str(word_count_template.id),
                    "name": "Added While Running",
                    "config": {
                        "mapping": {"text": snap_col_id},
                        "params": {"min_words": "2", "max_words": "40"},
                    },
                },
            ]
        }

        mock_wf.reset_mock()
        queue = "tfc.temporal.experiments.start_wait_then_rerun_workflow"
        with patch(queue, side_effect=RuntimeError("no service")):
            failed = exp_client.put(
                f"/model-hub/experiments/v2/{experiment.id}/", payload, format="json"
            )

        assert failed.status_code == 500, failed.data
        assert list(experiment.user_eval_template_ids.values_list("id", flat=True)) == [
            old_metric.id
        ]
        assert not UserEvalMetric.objects.filter(name="Added While Running").exists()

        with patch(queue, return_value="wf-waiting") as wait:
            accepted = exp_client.put(
                f"/model-hub/experiments/v2/{experiment.id}/", payload, format="json"
            )

    assert accepted.status_code == 200, accepted.data
    added = experiment.user_eval_template_ids.get(name="Added While Running")
    assert wait.call_args.kwargs["request"] == {"user_eval_metric_ids": [str(added.id)]}
    mock_wf.assert_not_called()
    experiment.refresh_from_db()
    assert experiment.status == state
