"""A dataset cell is billed the way every eval path bills: a Jev run through
_emit_jev_usage (the flat per-run fee, attempt-stable ids), anything else as a
priced event. Billing never fails the cell, and a lost charge is logged."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

pytest.importorskip("ee.usage.services.emitter")

from model_hub.views.eval_runner import EvaluationRunner  # noqa: E402

pytestmark = pytest.mark.requires_ee


@pytest.fixture(autouse=True)
def billing_config():
    config = Mock()
    config.get_eval_per_run_fee.return_value = 0.0005
    config.calculate_ai_credits.side_effect = lambda usd: usd * 100
    with patch("ee.usage.services.config.BillingConfig.get", return_value=config):
        yield config


def runner():
    run = EvaluationRunner.__new__(EvaluationRunner)
    run.user_eval_metric = SimpleNamespace(
        id="metric-1",
        model="turing_large",
        config=None,
        template=SimpleNamespace(id="template-1"),
        organization=SimpleNamespace(id="org-1"),
    )
    run.organization_id = "org-1"
    run.eval_template = SimpleNamespace(eval_type="llm")
    run.source = "dataset"
    run.source_id = "dataset-1"
    run.replace_column_id = "column-1"
    return run


def cell():
    instance = SimpleNamespace(cost={"total_cost": 0.0}, token_usage={})
    log = SimpleNamespace(log_id="log-1")
    return instance, log, SimpleNamespace(id="row-1")


def test_a_jev_cell_is_billed_by_the_jev_events_only():
    instance, log, row = cell()
    with (
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=True) as jev,
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        runner()._emit_cell_usage(instance, log, row)
    jev.assert_called_once_with(
        instance, org_id="org-1", run_id="log-1", workspace_id=None
    )
    emit.assert_not_called()


def test_a_cell_without_a_log_row_bills_jev_under_its_cell_id():
    instance, _, row = cell()
    with (
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=True) as jev,
        patch("ee.usage.services.emitter.emit"),
    ):
        runner()._emit_cell_usage(instance, None, row)
    assert jev.call_args.kwargs["run_id"] == "column-1:row-1"


def test_any_other_evaluator_is_billed_as_one_run():
    """v1.68.0's event: old plans pay one credit a run, whatever the model cost."""
    instance, log, row = cell()
    instance.cost = {"total_cost": 0.05}
    with (
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        runner()._emit_cell_usage(instance, log, row)
    emit.assert_called_once()
    event = emit.call_args.args[0]
    assert event.org_id == "org-1"
    assert event.event_type != "jev_evaluator"
    assert event.amount == 1
    assert event.properties["unit"] == "run"
    assert event.properties["count_is_runs"] is True
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(0.0505)
    assert event.properties["source_id"] == "dataset-1"


def test_a_code_evaluator_cell_is_one_check_whatever_it_costs(billing_config):
    billing_config.calculate_ai_credits.side_effect = lambda _usd: 50.0
    instance, log, row = cell()
    run = _configured("jev-latest", ORDINARY, eval_type="code")
    with (
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        run._emit_cell_usage(instance, log, row)
    emit.assert_called_once()
    event = emit.call_args.args[0]
    assert event.event_type == "code_evaluator"
    assert event.amount == 1
    assert event.properties["unit"] == "check"
    assert event.properties["count_is_runs"] is True


def test_a_failed_emit_is_logged_and_never_fails_the_cell():
    instance, log, row = cell()
    logger = Mock()
    with (
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=False),
        patch("ee.usage.services.emitter.emit", side_effect=RuntimeError("redis")),
        patch("model_hub.views.eval_runner.logger", logger),
    ):
        runner()._emit_cell_usage(instance, log, row)
    logger.warning.assert_called_once()
    assert logger.warning.call_args.args[0] == "eval_usage_emit_failed"
    assert logger.warning.call_args.kwargs["exc_info"] is True


@pytest.mark.parametrize(
    ("runner_ws", "dataset_ws", "expected"),
    [("ws-runner", "ws-dataset", "ws-runner"), (None, "ws-dataset", "ws-dataset")],
)
def test_cell_usage_names_runners_workspace_or_datasets(
    runner_ws, dataset_ws, expected
):
    instance, log, row = cell()
    run = runner()
    run.workspace_id = runner_ws
    run.dataset = SimpleNamespace(workspace_id=dataset_ws)

    with (
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=True) as jev,
        patch("ee.usage.services.emitter.emit"),
    ):
        run._emit_cell_usage(instance, log, row)
    assert jev.call_args.kwargs["workspace_id"] == expected

    with (
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        run._emit_cell_usage(instance, log, row)
    assert emit.call_args.args[0].properties["workspace_id"] == expected


def _configured(model, settings, eval_type="llm"):
    """A runner whose binding names `model` in its column and `settings` as
    its stored run settings, on a template that names no model of its own."""
    run = runner()
    run.user_eval_metric.model = model
    run.user_eval_metric.config = settings
    run.eval_template = SimpleNamespace(eval_type=eval_type, config={}, model=None)
    return run


def _event_type(run):
    instance, log, row = cell()
    with (
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        run._emit_cell_usage(instance, log, row)
    return emit.call_args.args[0].event_type


ORDINARY = {"run_config": {"model": "gpt-4o"}}


def test_a_cell_is_billed_by_the_model_it_is_configured_with():
    assert _event_type(_configured("jev-latest", ORDINARY)) == "turing_large_evaluator"


@pytest.mark.parametrize(
    "model,settings,eval_type,expected",
    [
        # A code evaluator keeps the code type.
        ("jev-latest", ORDINARY, "code", "code_evaluator"),
        # The reverse shape keeps today's label.
        (
            "turing_large",
            {"run_config": {"model": "jev-latest"}},
            "llm",
            "turing_large_evaluator",
        ),
        # A Jev binding keeps the Jev label.
        ("jev-latest", {}, "llm", "jev_evaluator"),
        ("jev-latest", {"run_config": {"model": "jev-1.13.0"}}, "llm", "jev_evaluator"),
    ],
)
def test_a_cell_keeps_its_label_when_its_settings_agree(
    model, settings, eval_type, expected
):
    assert _event_type(_configured(model, settings, eval_type)) == expected


def _logged_type(run, **kwargs):
    """The label the row-writing call logs the cell under."""
    run.user_eval_metric_id = "metric-1"
    run.futureagi_eval = False
    run.source_configs = None
    run._resolved_version = None
    run.source_id = "dataset-1"
    with (
        patch(
            "model_hub.views.eval_runner.read_evaluation_workspace", return_value=None
        ),
        patch.object(EvaluationRunner, "_get_input_token_count", return_value=1),
        patch.object(EvaluationRunner, "_prepare_mapping_data", return_value=([], {})),
        patch.object(EvaluationRunner, "map_fields", return_value={}),
        patch(
            "model_hub.views.eval_runner.log_and_deduct_cost_for_api_request",
            return_value=SimpleNamespace(status="processing"),
        ) as logged,
    ):
        run._handle_api_call(SimpleNamespace(id="row-1"), {}, {}, **kwargs)
    return logged.call_args.args[1]


def test_a_dataset_row_is_logged_by_the_model_it_is_configured_with():
    assert _logged_type(_configured("jev-latest", ORDINARY)) == "turing_large_evaluator"


@pytest.mark.parametrize(
    "model,settings,expected",
    [
        (
            "turing_large",
            {"run_config": {"model": "jev-latest"}},
            "turing_large_evaluator",
        ),
        ("jev-latest", {}, "jev_evaluator"),
        ("jev-latest", {"run_config": {"model": "jev-1.13.0"}}, "jev_evaluator"),
    ],
)
def test_a_dataset_row_keeps_its_label_when_its_settings_agree(
    model, settings, expected
):
    assert _logged_type(_configured(model, settings)) == expected


def test_a_preview_row_handed_a_jev_template_is_labelled_jev():
    run = _configured("", {})
    template = SimpleNamespace(
        id="template-1", config={"model": "jev-latest"}, model=None
    )
    assert _logged_type(run, eval_template=template) == "jev_evaluator"


def test_unknown_model_none_cost_still_emits_cell_usage_event(billing_config):
    billing_config.get_eval_per_run_fee.return_value = 0.0005
    billing_config.calculate_ai_credits.side_effect = lambda usd: float(usd) * 100
    instance, log, row = cell()
    instance.cost = {"total_cost": None, "pricing_source": "unknown"}
    with (
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        runner()._emit_cell_usage(instance, log, row)
    emit.assert_called_once()
    event = emit.call_args.args[0]
    assert event.amount == 1
    assert event.properties["count_is_runs"] is True
    assert event.properties.get("pricing_source") == "unknown"
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(0.0005)


@pytest.mark.parametrize("cost", [None, {}])
def test_an_evaluator_that_reports_no_cost_is_not_an_unknown_price(cost):
    """v1.68.0 charged this run one credit; only a flagged run is free."""
    instance, log, row = cell()
    instance.cost = cost
    run = runner()
    run.user_eval_metric.model = "my-byok-model"
    with (
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        run._emit_cell_usage(instance, log, row)
    emit.assert_called_once()
    event = emit.call_args.args[0]
    assert event.amount == 1
    assert event.properties["count_is_runs"] is True
    assert "pricing_source" not in event.properties
