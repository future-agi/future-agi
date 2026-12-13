"""API and unit tests for inline experiment eval parameter validation."""

from __future__ import annotations

import re
from unittest.mock import patch

import pytest
from django.conf import settings

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import DatasetSourceChoices, DataTypeChoices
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
