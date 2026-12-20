"""The usage log's top-level ``trace_id`` and ``project_id`` name the trace and
project an eval ran on; readers join a log row to a span by them. They are
written by the server, so the writers that copy a caller's runtime or stored
config into the logged config copy every other key and leave these two out.

The other keys a writer builds itself (``dataset_id``, ``source``,
``reference_id`` and so on) are written over the caller's keys, so a caller key
with the same name does not replace them. A key a writer builds only on some
paths (the dataset / experiment writer's ``dataset_id`` and ``source``) is not
taken from the caller on the other paths either. Any other caller key is kept.

Covers the shared helpers and the dataset / experiment eval writer
(``EvaluationRunner._handle_api_call``). The playground writer
(``run_eval_func``) is covered in ``test_run_eval_func_config_isolation`` and
the external eval writer in the tracer app's external eval tests.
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
    merge_under_server_fields,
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


def test_merge_writes_server_fields_over_caller_keys():
    server = {
        "reference_id": "server-reference",
        "dataset_id": "server-dataset",
        "source": "dataset",
    }
    caller = {
        "reference_id": "caller-reference",
        "dataset_id": "caller-dataset",
        "source": "caller-source",
        "trace_id": CALLER_TRACE_ID,
        "project_id": CALLER_PROJECT_ID,
        "custom_setting": "kept",
        "params": {"dataset_id": "nested-is-kept"},
    }
    server_before = copy.deepcopy(server)
    caller_before = copy.deepcopy(caller)

    merged = merge_under_server_fields(server, caller)

    assert merged == {
        "reference_id": "server-reference",
        "dataset_id": "server-dataset",
        "source": "dataset",
        "custom_setting": "kept",
        "params": {"dataset_id": "nested-is-kept"},
    }
    assert server == server_before
    assert caller == caller_before
    assert merged is not server
    assert merged is not caller


@pytest.mark.parametrize(
    "caller",
    [
        pytest.param(None, id="none"),
        pytest.param({}, id="empty"),
        pytest.param([("source", "caller-source")], id="pairs"),
    ],
)
def test_merge_with_no_extra_caller_keys_gives_the_server_fields(caller):
    assert merge_under_server_fields({"source": "dataset"}, caller) == {
        "source": "dataset"
    }


def test_merge_keeps_caller_keys_the_server_does_not_write():
    merged = merge_under_server_fields(
        {"source": "eval_playground"},
        {"label": "caller-label", "custom_setting": "kept"},
    )

    assert merged == {
        "source": "eval_playground",
        "label": "caller-label",
        "custom_setting": "kept",
    }


def test_merge_leaves_out_server_only_keys_the_server_did_not_write():
    caller = {
        "dataset_id": "caller-dataset",
        "source": "caller-source",
        "input_tokens": 987654,
        "custom_setting": "kept",
    }
    caller_before = copy.deepcopy(caller)

    merged = merge_under_server_fields(
        {"source": "dataset"},
        caller,
        server_only_keys=("dataset_id", "source", "input_tokens"),
    )

    assert merged == {"source": "dataset", "custom_setting": "kept"}
    assert caller == caller_before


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

    metrics = []
    dataset_source_configs = {"dataset_id": str(dataset.id), "source": "dataset"}

    def run(stored_runtime_config, source_configs=None):
        if source_configs is None:
            source_configs = dict(dataset_source_configs)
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
        metrics.append(metric)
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
            source_configs=source_configs,
        ).run_evaluation_for_row(row.id)
        return logged_configs, logs

    # What the runner built the record from, for tests that compare against it.
    run.dataset = dataset
    run.metrics = metrics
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


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_dataset_eval_log_keeps_the_server_fields_over_stored_keys(dataset_eval):
    """A stored runtime key with the same name as a key the runner builds
    (dataset_id, source, reference_id, ...) does not replace the built value;
    a stored key the runner does not build is still recorded."""
    caller_mappings = {"response": "caller-mapping"}
    stored = {
        "dataset_id": "33333333-3333-4333-8333-333333333333",
        "source": "caller-source",
        "reference_id": "caller-reference",
        "is_futureagi_eval": "caller-flag",
        "input_tokens": 987654,
        "mappings": caller_mappings,
        "trace_id": CALLER_TRACE_ID,
        "project_id": CALLER_PROJECT_ID,
        "custom_setting": "kept",
    }

    logged_configs, logs = dataset_eval(dict(stored))

    dataset = dataset_eval.dataset
    [metric] = dataset_eval.metrics
    [logged] = logged_configs
    assert logged["dataset_id"] == str(dataset.id)
    assert logged["source"] == "dataset"
    assert logged["reference_id"] == str(metric.id)
    assert isinstance(logged["is_futureagi_eval"], bool)
    assert logged["input_tokens"] != 987654
    assert logged["mappings"] != caller_mappings
    assert "trace_id" not in logged
    assert "project_id" not in logged
    assert logged["custom_setting"] == "kept"

    [log] = logs
    log.refresh_from_db()
    assert log.status == APICallStatusChoices.SUCCESS.value
    saved = json.loads(log.config) if isinstance(log.config, str) else log.config
    assert saved["dataset_id"] == str(dataset.id)
    assert saved["source"] == "dataset"
    assert saved["reference_id"] == str(metric.id)
    assert "trace_id" not in saved
    assert "project_id" not in saved
    assert saved["custom_setting"] == "kept"


@pytest.mark.django_db
@pytest.mark.requires_ee
@pytest.mark.parametrize(
    "source_configs, expected_extra",
    [
        pytest.param({}, {}, id="no-source-configs"),
        pytest.param(
            {"experiment_id": "44444444-4444-4444-8444-444444444444"},
            {"experiment_id": "44444444-4444-4444-8444-444444444444"},
            id="experiment-id-only",
        ),
    ],
)
def test_dataset_eval_log_takes_no_dataset_or_source_from_the_stored_config(
    dataset_eval, source_configs, expected_extra
):
    """When the runner was built without ``dataset_id`` or ``source`` in its
    source configs, the stored runtime config's own ``dataset_id`` and
    ``source`` are not recorded either; the row keeps the runner's source and
    other stored keys are still recorded."""
    stored = {
        "dataset_id": "33333333-3333-4333-8333-333333333333",
        "source": "caller-source",
        "custom_setting": "kept",
    }

    logged_configs, logs = dataset_eval(dict(stored), source_configs=source_configs)

    [logged] = logged_configs
    assert "dataset_id" not in logged
    assert "source" not in logged
    assert logged["custom_setting"] == "kept"
    for key, value in expected_extra.items():
        assert logged[key] == value

    [log] = logs
    log.refresh_from_db()
    assert log.status == APICallStatusChoices.SUCCESS.value
    assert log.source == "dataset_evaluation"
    saved = json.loads(log.config) if isinstance(log.config, str) else log.config
    assert "dataset_id" not in saved
    assert "source" not in saved
    assert saved["custom_setting"] == "kept"


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_dataset_eval_log_takes_no_text_mark_from_the_stored_config(dataset_eval):
    """The meter reads ``inputs_as_text`` to skip its audio check, and only a
    caller of the ask path sets it. A stored runtime config that carries the
    key does not get it recorded; its other keys still are."""
    stored = {"inputs_as_text": True, "custom_setting": "kept"}

    logged_configs, logs = dataset_eval(dict(stored))

    [logged] = logged_configs
    assert "inputs_as_text" not in logged
    assert logged["custom_setting"] == "kept"

    [log] = logs
    log.refresh_from_db()
    saved = json.loads(log.config) if isinstance(log.config, str) else log.config
    assert "inputs_as_text" not in saved
    assert saved["custom_setting"] == "kept"
