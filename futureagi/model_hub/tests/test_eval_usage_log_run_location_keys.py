"""The usage log's top-level ``trace_id`` and ``project_id`` name the trace and
project an eval ran on; readers join a log row to a span by them. They are
written by the server, so the writers that copy a caller's runtime or stored
config into the logged config copy every other key and leave these two out.

Covers the shared helper and the dataset / experiment eval writer
(``EvaluationRunner._handle_api_call``). The playground writer
(``run_eval_func``) is covered in ``test_run_eval_func_config_isolation`` and
the external eval writer in ``tracer/tests/test_external_eval_leak``.
Synthetic data only.
"""

import copy
import json
from types import SimpleNamespace

import pytest

from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    OwnerChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.utils.eval_usage_log_config import (
    RUN_LOCATION_CONFIG_KEYS,
    without_run_location_keys,
)
from model_hub.views import eval_runner as eval_runner_module
from model_hub.views.eval_runner import EvaluationRunner
from tfc.constants.api_calls import APICallStatusChoices

CALLER_TRACE_ID = "11111111-1111-4111-8111-111111111111"
CALLER_PROJECT_ID = "22222222-2222-4222-8222-222222222222"


# --- shared helper -----------------------------------------------------------


def test_run_location_keys_are_trace_and_project():
    assert RUN_LOCATION_CONFIG_KEYS == frozenset({"trace_id", "project_id"})


def test_helper_drops_only_the_run_location_keys_and_leaves_the_input():
    caller = {
        "trace_id": CALLER_TRACE_ID,
        "project_id": CALLER_PROJECT_ID,
        "run_config": {"temperature": 0, "trace_id": "nested-is-kept"},
        "params": {"k": "v"},
    }
    before = copy.deepcopy(caller)

    copied = without_run_location_keys(caller)

    assert copied == {
        "run_config": {"temperature": 0, "trace_id": "nested-is-kept"},
        "params": {"k": "v"},
    }
    assert caller == before
    assert copied is not caller


@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param(None, {}, id="none"),
        pytest.param({}, {}, id="empty"),
        pytest.param(
            [("trace_id", CALLER_TRACE_ID), ("k", "v")], {"k": "v"}, id="pairs"
        ),
    ],
)
def test_helper_reads_values_like_dict_update(value, expected):
    assert without_run_location_keys(value) == expected


# --- dataset / experiment eval writer ---------------------------------------


class StubEvaluator:
    def run(self, **kwargs):
        return SimpleNamespace(
            eval_results=[
                {"data": "Passed", "failure": False, "reason": "Synthetic reason."}
            ]
        )


@pytest.fixture
def dataset_eval(organization, user, workspace, monkeypatch):
    """Runs one dataset eval row with the given stored runtime config and
    returns the config each usage-log write received and the stored row."""
    from ee.usage.models.usage import APICallLog

    logged_configs = []
    logs = []

    def log_api_call(
        organization, api_call_type, *, config, source, source_id, workspace
    ):
        logged_configs.append(copy.deepcopy(config))
        log = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.PROCESSING.value,
            cost=0,
            config=json.dumps(config, default=str),
            source=source,
            source_id=str(source_id),
        )
        logs.append(log)
        return log

    monkeypatch.setattr(
        eval_runner_module, "log_and_deduct_cost_for_api_request", log_api_call
    )
    monkeypatch.setattr(eval_runner_module, "refund_cost_for_api_call", None)
    monkeypatch.setattr(
        EvaluationRunner, "_emit_cell_usage", lambda self, *a, **kw: None
    )
    # close_old_connections would drop the test transaction's connection.
    monkeypatch.setattr(eval_runner_module, "close_old_connections", lambda: None)
    # Few-shot retrieval closes every Django connection; a new eval has none.
    monkeypatch.setattr(
        EvaluationRunner, "get_few_shot_examples", lambda self, *a, **kw: []
    )
    monkeypatch.setattr(
        EvaluationRunner, "_create_eval_instance", lambda self, **kw: StubEvaluator()
    )

    dataset = Dataset.objects.create(
        name="run-location-dataset",
        organization=organization,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        column_order=[],
        column_config={},
        workspace=workspace,
    )
    input_column = Column.objects.create(
        dataset=dataset,
        name="response",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(
        dataset=dataset,
        row=row,
        column=input_column,
        value="Synthetic answer.",
        status=CellStatus.PASS.value,
    )
    template = EvalTemplate.objects.create(
        name="run-location-judge",
        description="Synthetic judge template",
        owner=OwnerChoices.USER.value,
        organization=organization,
        workspace=workspace,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "custom_eval": True,
            "required_keys": ["response"],
            "optional_keys": [],
            "output": "Pass/Fail",
            "rule_prompt": "Is this response polite? {{response}}",
        },
        choices=[],
        model="turing_large",
    )

    def run(stored_runtime_config):
        metric = UserEvalMetric.objects.create(
            name="run-location-eval",
            dataset=dataset,
            template=template,
            user=user,
            workspace=workspace,
            organization=organization,
            model="turing_large",
            config={
                "mapping": {"response": str(input_column.id)},
                "config": stored_runtime_config,
                "reason_column": False,
            },
        )
        Column.objects.create(
            dataset=dataset,
            name=metric.name,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        EvaluationRunner(
            user_eval_metric_id=metric.id,
            is_only_eval=True,
            source="dataset_evaluation",
            source_id=template.id,
            source_configs={"dataset_id": str(dataset.id), "source": "dataset"},
        ).run_evaluation_for_row(row.id)
        return logged_configs, logs

    return run


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_dataset_eval_log_takes_no_run_location_from_the_stored_config(
    dataset_eval,
):
    stored = {
        "trace_id": CALLER_TRACE_ID,
        "project_id": CALLER_PROJECT_ID,
        "custom_setting": "kept",
    }

    logged_configs, logs = dataset_eval(dict(stored))

    [logged] = logged_configs
    assert "trace_id" not in logged
    assert "project_id" not in logged
    assert logged["custom_setting"] == "kept"
    # The server-built source configs are still recorded.
    assert logged["source"] == "dataset"
    assert "dataset_id" in logged

    [log] = logs
    log.refresh_from_db()
    assert log.status == APICallStatusChoices.SUCCESS.value
    saved = json.loads(log.config) if isinstance(log.config, str) else log.config
    assert "trace_id" not in saved
    assert "project_id" not in saved
    assert saved["custom_setting"] == "kept"
