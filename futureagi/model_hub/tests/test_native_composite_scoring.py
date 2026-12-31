"""A native experiment row scores a composite evaluation on its own weights.

New prompt experiments score every row through NativeEvaluationRunner. A
composite template has no evaluator class, so its children are scored and
aggregated there by the composite runner. No database: the reads and the cell
writes around the scoring step are replaced.
"""

import json
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from model_hub.models.choices import CellStatus
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    UserEvalMetric,
)
from model_hub.services.composite_weights import (
    edited_weight_overrides,
    metric_weight_overrides,
    store_weight_overrides,
)
from model_hub.views import eval_runner, experiment_runner

SCORES = {"child-a": 0.2, "child-b": 0.8}
ROW_ID = uuid.uuid4()
EXPERIMENT_ID = uuid.uuid4()
QUESTION = {
    "source_id": str(uuid.uuid4()),
    "snapshot_id": str(uuid.uuid4()),
    "name": "question",
    "data_type": "text",
}


def _score_child(_config, _mapping, template, *_args, **_kwargs):
    return {
        "output": SCORES[template.name],
        "reason": f"{template.name} reason",
        "output_type": "score",
        "log_id": None,
    }


@pytest.fixture
def judge():
    with patch(
        "model_hub.views.utils.evals.run_eval_func", side_effect=_score_child
    ) as run:
        yield run


@pytest.fixture
def links():
    parent = EvalTemplate(
        name="composite",
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        config={},
    )
    return [
        CompositeEvalChild(
            parent=parent,
            child=EvalTemplate(
                name=name,
                config={"output": "score", "eval_type_id": "DeterministicEvaluator"},
                output_type_normalized="percentage",
                pass_threshold=0.5,
            ),
            order=order,
            weight=weight,
        )
        for order, (name, weight) in enumerate(zip(SCORES, (1.0, 3.0), strict=True))
    ]


@pytest.fixture
def boundaries(links):
    """The reads and writes around scoring; the scoring itself is real."""
    children = MagicMock()
    children.filter.return_value.select_related.return_value.order_by.return_value = (
        links
    )
    row = SimpleNamespace(id=ROW_ID, dataset_id=uuid.uuid4())
    rows = MagicMock()
    rows.get.return_value = row
    with (
        patch.object(CompositeEvalChild, "objects", children),
        patch.object(eval_runner.Row, "no_workspace_objects", rows),
        patch(
            "model_hub.services.experiment_utils.is_experiment_cancelled",
            return_value=False,
        ),
        patch(
            "model_hub.services.experiment_utils.is_user_eval_stopped",
            return_value=False,
        ),
        patch("model_hub.utils.composite_execution._log_composite_usage"),
        patch(
            "model_hub.utils.composite_execution.prepare_composite_child",
            side_effect=lambda link, org=None: (link.child, None),
        ),
        patch.dict("sys.modules", {"ee.usage.services.metering": None}),
    ):
        yield


@pytest.fixture
def runner(links, boundaries):
    """A native runner as its constructor leaves it, writing to mocks."""

    def build(*, weights=None, config=None):
        organization = SimpleNamespace(id=uuid.uuid4())
        dataset = SimpleNamespace(
            id=uuid.uuid4(), organization=organization, workspace=None
        )
        metric = UserEvalMetric(
            name="Weighted",
            template=links[0].parent,
            config={
                "mapping": {"input": QUESTION["source_id"], "output": "output"},
                **(config or {}),
            },
            composite_weight_overrides=weights,
        )
        native: Any = eval_runner.NativeEvaluationRunner.__new__(
            eval_runner.NativeEvaluationRunner
        )
        native.user_eval_metric = metric
        native.user_eval_metric_id = metric.id
        native.eval_template = metric.template
        native.dataset = dataset
        native.organization_id = organization.id
        native.column = SimpleNamespace(id=uuid.uuid4(), name="output column")
        native.source_id = str(metric.template_id)
        native.source_configs = {"experiment_id": str(EXPERIMENT_ID)}
        native._resolved_version = SimpleNamespace(id=uuid.uuid4())
        native._native_version_id = str(native._resolved_version.id)
        native._native_workspace = None
        native._native_guard = native._native_outcome = None
        native._native_preview = native._native_graph = False
        native._native_http_eval = False
        native._native_result_column = MagicMock(return_value="result column")
        native._create_reason_column = MagicMock(return_value="reason column")
        native._create_cell = MagicMock()
        native._create_reason_cell = MagicMock()
        native.record_execution_failure = MagicMock(
            return_value={"status": "error", "reason": "evaluator_execution_failed"}
        )
        native._charged_model = MagicMock(return_value="turing_large")
        return native

    # A metric's dataset is the snapshot; the composite reads its tenant there.
    with patch.object(UserEvalMetric, "dataset", None):
        yield build


def _swapped(links):
    return {str(links[0].child_id): 3.0, str(links[1].child_id): 1.0}


def _evaluate(native):
    return native.evaluate_native_row(
        ROW_ID,
        values={QUESTION["source_id"]: "What is 2 + 2?"},
        columns=[QUESTION],
        output="4",
        messages=[{"role": "user", "content": "What is 2 + 2?"}],
    )


@pytest.mark.parametrize(
    ("stored_in", "score"), [("nowhere", 0.65), ("column", 0.35), ("config", 0.35)]
)
def test_a_composite_scores_on_the_metrics_weights(
    runner, links, judge, stored_in, score
):
    weights = _swapped(links)
    native = runner(
        weights=weights if stored_in == "column" else None,
        config=(
            {"composite_weight_overrides": weights} if stored_in == "config" else None
        ),
    )

    outcome = _evaluate(native)

    # The score keeps the text of the reason cell.
    assert "child-a" in outcome["explanation"]
    assert outcome == {
        "metric_id": str(native.user_eval_metric_id),
        "evaluator_version_id": str(native._resolved_version.id),
        "status": "assessed",
        "value": pytest.approx(score),
        "explanation": native._create_reason_cell.call_args.args[4],
    }
    # The children read this row's immutable input and its own output.
    assert [call.args[1] for call in judge.call_args_list] == [
        {"input": "What is 2 + 2?", "output": "4"}
    ] * 2
    _, column, _, response, value, status = native._create_cell.call_args.args
    assert (column, value, status) == ("result column", score, CellStatus.PASS.value)
    assert [child["score"] for child in response["children"]] == [0.2, 0.8]
    json.dumps(response)
    reason = native._create_reason_cell.call_args.args
    assert reason[1] == "reason column"
    assert reason[4] == response["reason"]
    assert "child-a" in reason[4]


def test_without_an_aggregate_the_cell_holds_the_summary(runner, links, judge):
    links[0].parent.aggregation_enabled = False
    native = runner()

    outcome = _evaluate(native)

    assert outcome["status"] == "not_assessed"
    assert outcome["reason"] == "non_numeric_evaluator_output"
    response, value = native._create_cell.call_args.args[3:5]
    assert value == response["summary"]


def test_a_composite_whose_children_all_fail_is_an_error(runner, judge):
    judge.side_effect = ValueError("provider said no")
    native = runner()

    assert _evaluate(native)["status"] == "error"
    native._create_cell.assert_not_called()
    failure = native.record_execution_failure.call_args.kwargs
    assert failure["value"] == CellStatus.ERROR.value
    assert failure["response"]["reason"]
    assert "provider said no" not in json.dumps(failure["response"])


def test_a_single_evaluator_still_runs_the_engine(runner):
    native = runner()
    native.eval_template = EvalTemplate(name="single", template_type="single")
    with patch.object(
        eval_runner.EvaluationRunner,
        "_process_eval_result",
        return_value=({}, CellStatus.PASS.value, 0.5),
    ) as engine:
        assert _evaluate(native)["value"] == 0.5
    engine.assert_called_once()


def test_a_prompt_row_records_its_composite_score(runner, links, judge):
    """_process_native_prompt_row seals the composite's score with the trial."""
    native = runner(weights=_swapped(links))
    pin = {
        "metric_id": str(native.user_eval_metric_id),
        "evaluator_version_id": str(native._resolved_version.id),
    }
    run = SimpleNamespace(
        id=uuid.uuid4(),
        status="running",
        task_kind="prompt",
        evaluator_versions=[pin],
        experiment=SimpleNamespace(run_policy={}),
        metadata={"native_identity": {"execution_mode": "eval_only"}},
    )
    binding = SimpleNamespace(
        execution_id=uuid.uuid4(),
        effective_settings={},
        native_config_id=uuid.uuid4(),
        variant_id=uuid.uuid4(),
        output_column_id=uuid.uuid4(),
    )
    run.metadata["native_identity"]["policy_hash"] = "policy"
    item = SimpleNamespace(
        status="running", input={"values": {QUESTION["source_id"]: "What is 2 + 2?"}}
    )
    source = {"status": "completed", "output": "4", "error": None}
    recording = "model_hub.services.native_run_recording."
    with (
        patch.object(
            experiment_runner, "_native_dispatch", return_value=("ds", run, binding)
        ),
        patch.object(experiment_runner, "is_experiment_cancelled", return_value=False),
        patch.object(
            experiment_runner,
            "_get_native_evaluation_runner",
            return_value=lambda **_: native,
        ),
        patch(recording + "evaluation_output", return_value=source),
        patch(recording + "start_attempt", return_value=item),
        patch(recording + "prompt_execution_config", return_value=None),
        patch(recording + "stored_evaluation_write", return_value=nullcontext()),
        patch(recording + "record_attempt", return_value=None) as record,
        patch(
            "model_hub.services.experiment_run_writes._digest", return_value="policy"
        ),
        patch("tfc.routers.force_primary", nullcontext),
        patch("django.db.transaction.atomic", nullcontext),
    ):
        result = experiment_runner._process_native_prompt_row(
            ROW_ID, uuid.uuid4(), uuid.uuid4(), EXPERIMENT_ID, {"columns": [QUESTION]}
        )

    assert result == {"status": "COMPLETED"}
    assert record.call_args.kwargs["score_refs"] == [
        {
            **pin,
            "status": "assessed",
            "value": pytest.approx(0.35),
            "explanation": native._create_reason_cell.call_args.args[4],
        }
    ]


NEW, OLD = {"child": 0.8}, {"child": 0.1}


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        # The new weights win over the old ones the form sends back in config.
        ({"composite_weight_overrides": NEW, "config": {"run_config": {}}}, NEW),
        ({"config": {"composite_weight_overrides": NEW}}, NEW),
        # An edit of something else keeps them; {} clears them.
        ({"composite_weight_overrides": None, "config": {}}, OLD),
        ({"composite_weight_overrides": {}, "config": {}}, None),
    ],
)
def test_an_edit_stores_the_same_weights_on_the_metric_and_in_its_config(sent, stored):
    template = EvalTemplate(name="composite", template_type="composite")
    metric = UserEvalMetric(
        template=template,
        config={"composite_weight_overrides": OLD},
        composite_weight_overrides=OLD,
    )
    config = {"mapping": {"output": "output"}, **sent["config"]}
    if "run_config" in config:
        config["run_config"] = {"composite_weight_overrides": OLD}

    weights = edited_weight_overrides(
        {**sent, "config": config, "template_id": template.id}, template, metric
    )
    metric.config = config
    store_weight_overrides(metric, weights)

    assert metric.composite_weight_overrides == stored
    assert metric.config.get("composite_weight_overrides") == stored
    assert "composite_weight_overrides" not in metric.config.get("run_config", {})
    assert metric_weight_overrides(metric) == stored
    assert metric.config["mapping"] == {"output": "output"}
