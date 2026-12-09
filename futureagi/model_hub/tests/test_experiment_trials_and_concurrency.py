"""Users set trials and concurrency for an experiment run; trials=3 records three attempts per row."""

# ruff: noqa: F811

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.experiments import (
    ExperimentAgentConfig,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.models.native_experiment_runs import NativeRunBinding
from model_hub.services.experiment_carry_over import REASON_TRIALS
from model_hub.services.experiment_run_writes import _RUN_KEY, _planned
from model_hub.services.experiment_submit import state_of
from model_hub.services.native_run_projection import project_run
from model_hub.tests import test_experiment_native_graph as graph_fixture
from model_hub.tests.test_native_prompt_create_bridge import (
    PROVIDER,
    START,
    create,
    create_body,
    finish,
    native_fixture_evaluator,  # noqa: F401
    native_preflight,
    own_key_route,  # noqa: F401
    r8_graph_context,
    row,
    setup,
    tenants,  # noqa: F401
)
from model_hub.views.experiment_runner import _run_native_graph_row
from tfc.temporal.experiments import activities

pytestmark = pytest.mark.django_db(transaction=True)
CREATE_URL = "/model-hub/experiments/v2/"
RERUN_URL = "/model-hub/experiments/v2/re-run/"


def _add_second_source_row(actor):
    source = actor["exp"]["dataset"]
    source_column = Column.no_workspace_objects.get(dataset=source, deleted=False)
    second = Row.no_workspace_objects.create(dataset=source, order=1)
    Cell.no_workspace_objects.create(
        dataset=source, row=second, column=source_column, value="second prompt input"
    )
    return source, second


def _create_graph_experiment(actor, **extra):
    source = actor["exp"]["dataset"]
    source_column = Column.no_workspace_objects.get(dataset=source, deleted=False)
    source_column.name = "query"
    source_column.save(update_fields=["name"])
    Cell.no_workspace_objects.filter(dataset=source, column=source_column).update(
        value="pinned graph input"
    )
    graph, version, node = graph_fixture.make_graph(actor)
    body = {
        **graph_fixture.payload(actor, graph, version),
        "name": "trials-graph-" + uuid.uuid4().hex,
        **extra,
    }
    template = EvalTemplate.no_workspace_objects.get(
        pk=body["user_eval_metrics"][0]["template_id"]
    )
    template.config = {
        "eval_type_id": "NativeFixture",
        "output": "score",
        "required_keys": ["output"],
    }
    template.save(update_fields=["config"])
    pin = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        organization=actor["org"],
        workspace=actor["workspace"],
        config_snapshot=dict(template.config),
        criteria=template.criteria,
        user=actor["user"],
    )
    with patch(START, return_value="graph-trials-workflow") as start:
        response = actor["client"].post(
            graph_fixture.V2,
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY="graph-trials-" + uuid.uuid4().hex,
        )
    assert response.status_code == 200, response.content
    experiment = ExperimentsTable.no_workspace_objects.get(name=body["name"])
    config = ExperimentAgentConfig.no_workspace_objects.get(
        experiment_dataset__experiment=experiment, deleted=False
    )
    return {
        "actor": actor,
        "experiment": experiment,
        "config": config,
        "node": node,
        "version": version,
        "pin": pin,
        "body": body,
        "start": start,
    }


def test_create_persists_trials_and_concurrency_and_dispatches_them(tenants):
    actor = tenants["a"]
    _add_second_source_row(actor)
    body = {**create_body(actor), "trials": 3, "max_concurrency": 4}
    response, experiment, _, start = create(actor, body)

    assert response.status_code == 200, response.content
    experiment.refresh_from_db()
    assert experiment.run_policy == {"trials": 3, "max_concurrency": 4}
    start.assert_called_once()
    assert start.call_args.kwargs["max_concurrent_rows"] == 4

    binding = NativeRunBinding.objects.get(snapshot__experiment=experiment)
    assert binding.effective_settings == {"trials": 3, "concurrency": 4}
    assert binding.requested_settings == {"trials": 3, "concurrency": 4}
    links = list(binding.snapshot.examples.select_related("version_item"))
    assert len(links) == 2
    assert _planned(binding.run) == {
        (str(link.version_item.example_id), trial)
        for link in links
        for trial in (1, 2, 3)
    }

    detail = actor["client"].get(f"{CREATE_URL}{experiment.id}/")
    assert detail.status_code == 200, detail.content
    result = detail.json()["result"]
    assert result["trials"] == 3
    assert result["max_concurrency"] == 4

    projected = project_run(binding.run, dataset=experiment.dataset)
    assert projected["trials"] == 3
    assert projected["concurrency"] == 4
    assert projected["examples_total"] == 2
    assert projected["attempts"] == 6


def test_prompt_run_with_three_trials_records_three_attempts_per_row(tenants):
    actor = tenants["a"]
    _add_second_source_row(actor)
    body = {**create_body(actor), "trials": 3, "max_concurrency": 2}
    response, experiment, _, start = create(actor, body)
    assert response.status_code == 200, response.content
    assert start.call_args.kwargs["max_concurrent_rows"] == 2

    binding = NativeRunBinding.objects.get(snapshot__experiment=experiment)
    context, prepared = setup(experiment)
    assert len(prepared["row_ids"]) == 2

    outputs = [f"attempt-{n}" for n in range(1, 7)]
    with patch(
        PROVIDER,
        autospec=True,
        side_effect=[(text, {}) for text in outputs],
    ) as provider:
        for row_id in prepared["row_ids"]:
            result = row(experiment, context, prepared, row_id)
            assert result["status"] == "COMPLETED"
        assert provider.call_count == 6

    finish(context, prepared)
    binding.run.refresh_from_db()
    assert binding.run.status == "completed"
    assert binding.run.completed_at is not None

    items = list(
        ExperimentRunItem.no_workspace_objects.filter(
            run=binding.run, deleted=False
        ).order_by("example_id", "trial_number")
    )
    assert len(items) == 6
    by_example = {}
    for item in items:
        by_example.setdefault(str(item.example_id), []).append(item)
    assert len(by_example) == 2
    for example_items in by_example.values():
        assert [item.trial_number for item in example_items] == [1, 2, 3]
        assert all(item.status == "completed" for item in example_items)
        assert len({item.output for item in example_items}) == 3
        receipts = [
            item.metadata[_RUN_KEY]["result_receipt"]["receipt_key"]
            for item in example_items
        ]
        assert len(set(receipts)) == 3
        assert [receipt.rsplit(":", 1)[-1] for receipt in receipts] == ["1", "2", "3"]

    projected = project_run(binding.run, dataset=experiment.dataset)
    assert projected["trials"] == 3
    assert projected["concurrency"] == 2
    assert projected["examples_total"] == 2
    assert projected["attempts"] == 6
    assert projected["counts"]["completed"] == 6

    # Replaying a completed row and finish must not invoke the provider again.
    with patch(PROVIDER, autospec=True) as replay_provider:
        for row_id in prepared["row_ids"]:
            assert row(experiment, context, prepared, row_id)["status"] == "COMPLETED"
        finish(context, prepared)
        replay_provider.assert_not_called()
    assert binding.run.items.filter(deleted=False).count() == 6


def test_prompt_run_with_three_trials_recovers_remaining_attempts_on_retry(tenants):
    actor = tenants["a"]
    body = {**create_body(actor), "trials": 3, "max_concurrency": 3}
    response, experiment, _, _ = create(actor, body)
    assert response.status_code == 200, response.content

    binding = NativeRunBinding.objects.get(snapshot__experiment=experiment)
    context, prepared = setup(experiment)
    row_id = prepared["row_ids"][0]

    calls = 0

    def fail_on_second_record(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("transient persistence interruption")
        return real_record(*args, **kwargs)

    from model_hub.services import native_run_recording

    real_record = native_run_recording.record_attempt
    with (
        patch(
            PROVIDER,
            autospec=True,
            side_effect=[("try-1", {}), ("try-2-lost", {})],
        ) as first_provider,
        patch(
            "model_hub.services.native_run_recording.record_attempt",
            side_effect=fail_on_second_record,
        ),
    ):
        with pytest.raises(RuntimeError, match="transient persistence interruption"):
            row(experiment, context, prepared, row_id)
        assert first_provider.call_count == 2

    # Trial 1 is already terminal; retry must skip trial 1 and finish trials 2 and 3.
    assert (
        binding.run.items.filter(status="completed", trial_number=1).count() == 1
    )
    with patch(
        PROVIDER,
        autospec=True,
        side_effect=[("try-2-recovered", {}), ("try-3", {})],
    ) as retry_provider:
        assert row(experiment, context, prepared, row_id)["status"] == "COMPLETED"
        assert retry_provider.call_count == 2

    finish(context, prepared)
    binding.run.refresh_from_db()
    assert binding.run.status == "completed"
    items = list(binding.run.items.order_by("trial_number"))
    assert [item.trial_number for item in items] == [1, 2, 3]
    assert [item.output for item in items] == [
        "try-1",
        "try-2-recovered",
        "try-3",
    ]


def test_prompt_run_with_three_trials_records_mixed_attempt_outcomes(tenants):
    actor = tenants["a"]
    body = {**create_body(actor), "trials": 3}
    response, experiment, _, _ = create(actor, body)
    assert response.status_code == 200, response.content

    binding = NativeRunBinding.objects.get(snapshot__experiment=experiment)
    context, prepared = setup(experiment)
    row_id = prepared["row_ids"][0]

    with patch(
        PROVIDER,
        autospec=True,
        side_effect=[("first-ok", {}), ValueError("second-failed"), ("third-ok", {})],
    ) as provider:
        result = row(experiment, context, prepared, row_id)
        assert provider.call_count == 3
    assert result["status"] == "FAILED"

    finish(context, prepared)
    binding.run.refresh_from_db()
    assert binding.run.status == "partial"
    items = list(binding.run.items.order_by("trial_number"))
    assert [(item.trial_number, item.status) for item in items] == [
        (1, "completed"),
        (2, "failed"),
        (3, "completed"),
    ]
    assert items[1].error["type"] == "ValueError"
    projected = project_run(binding.run, dataset=experiment.dataset)
    assert projected["counts"]["completed"] == 2
    assert projected["counts"]["failed"] == 1


def test_graph_run_with_three_trials_records_three_attempts_per_row(tenants):
    actor = tenants["a"]
    _add_second_source_row(actor)
    world = _create_graph_experiment(actor, trials=3, max_concurrency=2)
    assert world["start"].call_args.kwargs["max_concurrent_rows"] == 2

    context, binding, target = r8_graph_context(world)
    assert binding.effective_settings == {"trials": 3, "concurrency": 2}
    assert len(target["snapshot_row_ids"]) == 2
    assert len(_planned(binding.run)) == 6

    experiment = world["experiment"]
    prepared_setup = activities._setup_agent_sync(
        str(experiment.id),
        str(experiment.snapshot_dataset_id),
        str(world["config"].id),
        native_context=context,
    )
    assert len(prepared_setup["row_ids"]) == 2

    preflight = MagicMock(return_value=SimpleNamespace(allowed=True))
    with native_preflight(preflight):
        for row_id in prepared_setup["row_ids"]:
            prepared_row = activities._prepare_agent_row_sync(
                row_id,
                str(experiment.snapshot_dataset_id),
                str(experiment.id),
                str(world["version"].id),
                str(world["config"].id),
                native_context=context,
            )
            assert prepared_row["status"] == "READY"
            outcome = _run_native_graph_row(
                str(experiment.id),
                str(experiment.snapshot_dataset_id),
                row_id,
                context,
                graph_execution_id=prepared_row["graph_execution_id"],
                graph_version_id=str(world["version"].id),
                input_payload=prepared_row["input_payload"],
            )
            assert outcome["status"] == "SUCCESS"

    activities._check_experiment_dataset_status_sync(
        prepared_setup["experiment_dataset_id"],
        native_context=context,
    )
    binding.run.refresh_from_db()
    assert binding.run.status == "completed"
    items = list(
        ExperimentRunItem.no_workspace_objects.filter(
            run=binding.run, deleted=False
        ).order_by("example_id", "trial_number")
    )
    assert len(items) == 6
    by_example = {}
    for item in items:
        by_example.setdefault(str(item.example_id), []).append(item)
    assert len(by_example) == 2
    for example_items in by_example.values():
        assert [item.trial_number for item in example_items] == [1, 2, 3]
        assert all(item.status == "completed" for item in example_items)
        exec_ids = {
            item.metadata["native_graph"]["graph_execution_id"]
            for item in example_items
        }
        assert len(exec_ids) == 3

    # Replay after completion reports TERMINAL without adding attempts.
    replay = activities._prepare_agent_row_sync(
        prepared_setup["row_ids"][0],
        str(experiment.snapshot_dataset_id),
        str(experiment.id),
        str(world["version"].id),
        str(world["config"].id),
        native_context=context,
    )
    assert replay["status"] == "TERMINAL"
    assert binding.run.items.filter(deleted=False).count() == 6


@pytest.mark.parametrize(
    "invalid_settings",
    [
        {"trials": 0},
        {"trials": 11},
        {"max_concurrency": 0},
        {"max_concurrency": 51},
    ],
    ids=["zero-trials", "too-many-trials", "zero-concurrency", "too-much-concurrency"],
)
def test_invalid_trials_and_concurrency_are_refused_before_writes(
    tenants, invalid_settings
):
    actor = tenants["a"]
    before = (
        ExperimentsTable.no_workspace_objects.count(),
        Dataset.no_workspace_objects.count(),
    )
    body = {**create_body(actor), **invalid_settings}
    with patch(START) as start:
        response = actor["client"].post(CREATE_URL, body, format="json")
    assert response.status_code == 400, response.content
    start.assert_not_called()
    assert (
        ExperimentsTable.no_workspace_objects.count(),
        Dataset.no_workspace_objects.count(),
    ) == before


def test_http_source_refuses_multiple_trials_before_writes(tenants):
    actor = tenants["a"]
    before = (
        ExperimentsTable.no_workspace_objects.count(),
        Dataset.no_workspace_objects.count(),
    )
    body = create_body(actor)
    body["prompt_config"] = [
        {
            "target_type": "http",
            "name": "Endpoint",
            "http": {"url": "https://endpoint.example/answer", "method": "POST"},
            "variable_mapping": {},
        }
    ]
    body["trials"] = 3
    with patch(START) as start:
        response = actor["client"].post(CREATE_URL, body, format="json")
    assert response.status_code == 400, response.content
    assert "trials" in response.json()["details"]
    start.assert_not_called()
    assert (
        ExperimentsTable.no_workspace_objects.count(),
        Dataset.no_workspace_objects.count(),
    ) == before


def test_carry_over_skips_variants_when_target_uses_multiple_trials(tenants):
    actor = tenants["a"]
    first_body = create_body(actor)
    response, source_experiment, _, _ = create(actor, first_body)
    assert response.status_code == 200, response.content
    context, prepared = setup(source_experiment)
    with patch(PROVIDER, autospec=True, return_value=("source-answer", {})):
        for row_id in prepared["row_ids"]:
            row(source_experiment, context, prepared, row_id)
    finish(context, prepared)
    # Add a new row so the dataset version changes and carry-over evaluates the
    # unchanged first row rather than refusing an identical dataset version.
    _add_second_source_row(actor)

    next_body = {
        **first_body,
        "name": "carry-target-" + uuid.uuid4().hex,
        "trials": 3,
        "carry_over_from_experiment_id": str(source_experiment.id),
    }
    response, target_experiment, _, _ = create(actor, next_body)
    assert response.status_code == 200, response.content
    carry = response.json()["carry_over"]
    assert carry["carried"] == 0
    assert carry["variants"][0]["reason"] == REASON_TRIALS
    binding = NativeRunBinding.objects.get(snapshot__experiment=target_experiment)
    assert binding.effective_settings["trials"] == 3
    assert len(_planned(binding.run)) == 6


def test_rerun_preserves_stored_trials_and_concurrency(tenants):
    actor = tenants["a"]
    body = {**create_body(actor), "trials": 3, "max_concurrency": 4}
    response, experiment, _, _ = create(actor, body)
    assert response.status_code == 200, response.content
    context, prepared = setup(experiment)
    with patch(PROVIDER, autospec=True, return_value=("initial", {})):
        for row_id in prepared["row_ids"]:
            row(experiment, context, prepared, row_id)
    finish(context, prepared)
    ExperimentsTable.no_workspace_objects.filter(pk=experiment.pk).update(
        status=StatusType.COMPLETED.value
    )

    with patch(START, return_value="rerun-workflow") as rerun_start:
        rerun = actor["client"].post(
            RERUN_URL, {"experiment_ids": [str(experiment.id)]}, format="json"
        )
    assert rerun.status_code == 200, rerun.content
    rerun_start.assert_called_once()
    assert rerun_start.call_args.kwargs["max_concurrent_rows"] == 4

    latest_state = state_of(experiment)
    latest_context = next(iter(latest_state["workflow_args"]["native_runs"].values()))
    latest_binding = NativeRunBinding.objects.get(run_id=latest_context["run_id"])
    assert latest_binding.effective_settings == {"trials": 3, "concurrency": 4}
    assert len(_planned(latest_binding.run)) == 3
