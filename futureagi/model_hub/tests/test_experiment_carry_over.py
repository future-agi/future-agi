"""Carrying unchanged rows over from an earlier experiment (real Postgres).

An earlier experiment A ran on the dataset. The dataset then moved: one row
changed, one was added, one was removed. A new experiment B names A as the
source to carry from. Rows that are the same example with the same text, run
with the same prompt settings and the same evaluator versions, keep A's result;
every other row runs.
"""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import uuid
from unittest.mock import patch

import pytest
from django.db import transaction

from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import Cell, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.experiments import (
    ExperimentPromptConfig,
    ExperimentRun,
    ExperimentRunItem,
)
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeRunBinding,
)
from model_hub.services.experiment_submit import STATE_KEY
from model_hub.services.native_run_projection import project_run
from model_hub.services.native_run_recording import (
    finish_native_run,
    mark_native_run,
    record_attempt,
    start_attempt,
)
from model_hub.tests.test_experiment_run_scope import (
    CREATE_URL,
    request_body,
    scope_world,  # noqa: F401
)
from model_hub.tests.test_experiment_version_params import (
    create_run,
    version_world,  # noqa: F401
)

pytestmark = pytest.mark.django_db(transaction=True)

START = "tfc.temporal.experiments.start_experiment_v2_workflow"
PREVIEW_URL = f"{CREATE_URL}carry-over-preview/"


def experiment_of(record):
    return record.experiment_dataset.experiment


def bindings(experiment):
    return list(
        NativeRunBinding.objects.filter(snapshot__experiment=experiment).order_by(
            "variant__created_at"
        )
    )


def example_ids(experiment):
    """Source row order -> stable example id, for the experiment's rows."""
    links = NativeExampleBinding.objects.filter(
        snapshot__experiment=experiment
    ).select_related("version_item", "snapshot_row")
    return {
        link.snapshot_row.order: str(link.version_item.example_id) for link in links
    }


def run_source(experiment, *, fail_orders=(), cost=0.25):
    """Play the worker for every row of every variant, then seal the runs."""
    for binding in bindings(experiment):
        dataset = binding.snapshot.experiment.dataset
        mark_native_run(dataset=dataset, run_id=binding.run_id, status="queued")
        run = ExperimentRun.objects.get(id=binding.run_id)
        links = NativeExampleBinding.objects.filter(
            snapshot=binding.snapshot, version_item__example_id__isnull=False
        ).select_related("snapshot_row", "version_item")
        for link in links:
            key = f"source-{binding.run_id}-{link.snapshot_row_id}"
            start_attempt(
                dataset=dataset,
                run_id=binding.run_id,
                snapshot_row_id=link.snapshot_row_id,
                attempt_key=key,
            )
            if link.snapshot_row.order in fail_orders:
                record_attempt(
                    dataset=dataset,
                    run_id=binding.run_id,
                    snapshot_row_id=link.snapshot_row_id,
                    attempt_key=key,
                    status="failed",
                    error={"kind": "infra", "message": "worker unavailable"},
                )
                continue
            Cell.no_workspace_objects.create(
                dataset=binding.snapshot.snapshot_dataset,
                column=binding.output_column,
                row_id=link.snapshot_row_id,
                value=f"answer-{link.snapshot_row.order}-{link.version_item.example_id}",
            )
            record_attempt(
                dataset=dataset,
                run_id=binding.run_id,
                snapshot_row_id=link.snapshot_row_id,
                attempt_key=key,
                status="completed",
                output=f"answer-{link.snapshot_row.order}",
                latency_ms=12.0,
                token_usage={"total_tokens": 7},
                cost=cost,
                trace_id=f"trace-{link.snapshot_row.order}",
                score_refs=[
                    {
                        "metric_id": str(pin["metric_id"]),
                        "evaluator_version_id": str(pin["evaluator_version_id"]),
                        "status": "assessed",
                        "value": 1,
                    }
                    for pin in run.evaluator_versions
                ],
            )
        finish_native_run(dataset=dataset, run_id=binding.run_id)


def move_dataset(dataset):
    """Row 2 changes, row 7 is removed, a new row 8 appears, rows 0 and 1 swap."""
    Cell.no_workspace_objects.filter(dataset=dataset, row__order=2).update(
        value="a different question"
    )
    # Rows 0 and 1 swap places: the rows are the same, only their order moved.
    Row.no_workspace_objects.filter(dataset=dataset, order=0).update(order=-1)
    Row.no_workspace_objects.filter(dataset=dataset, order=1).update(order=0)
    Row.no_workspace_objects.filter(dataset=dataset, order=-1).update(order=1)
    Row.no_workspace_objects.filter(dataset=dataset, order=7).update(deleted=True)
    row = Row.no_workspace_objects.create(dataset=dataset, order=8)
    Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column_id=dataset.column_order[0],
        value="a brand new question",
    )


def shrink_dataset(dataset):
    """Only row 7 is removed: every row that remains is unchanged."""
    Row.no_workspace_objects.filter(dataset=dataset, order=7).update(deleted=True)


def carry_world(auth_client, scope_world, mover):
    """A ran on 8 rows; the dataset then moved; B is not created yet."""
    dataset = scope_world[0]
    source_request = request_body(scope_world)
    record = create_run(auth_client, source_request)
    source = experiment_of(record)
    run_source(source)
    source_ids = example_ids(source)
    mover(dataset)

    def create(**overrides):
        body = {
            **source_request,
            "name": f"carry-{uuid.uuid4().hex}",
            "start_from_experiment_id": str(source.id),
            "carry_over_from_experiment_id": str(source.id),
            **overrides,
        }
        for key in [k for k, v in overrides.items() if v is ...]:
            body.pop(key)
        with patch(START, return_value="carry-test") as start:
            response = auth_client.post(CREATE_URL, body, format="json")
        return response, start, body

    return {
        "client": auth_client,
        "world": scope_world,
        "source": source,
        "source_ids": source_ids,
        "source_request": source_request,
        "create": create,
    }


@pytest.fixture
def carry(auth_client, scope_world):
    return carry_world(auth_client, scope_world, move_dataset)


@pytest.fixture
def carry_shrunk(auth_client, scope_world):
    return carry_world(auth_client, scope_world, shrink_dataset)


def created(response):
    assert response.status_code == 200, response.content
    from model_hub.models.experiments import ExperimentsTable

    experiment_id = response.json()["result"].split("experiment_id=")[1].strip()
    return ExperimentsTable.no_workspace_objects.get(id=experiment_id)


def dispatched_rows(experiment):
    """The rows a worker would be sent, per variant, from the admitted plan."""
    experiment.refresh_from_db()
    state = experiment.snapshot_dataset.dataset_config[STATE_KEY]
    return {
        key: set(target["example_ids"])
        for key, target in state["execution_plan"]["targets"].items()
    }


def run_items(experiment):
    return ExperimentRunItem.no_workspace_objects.filter(
        run__experiment=experiment, deleted=False
    )


def carried_items(experiment):
    return [i for i in run_items(experiment) if (i.metadata or {}).get("carried")]


# 1 ------------------------------------------------------------------------


def test_unchanged_row_is_not_dispatched_and_keeps_its_scores(carry):
    response, start, _ = carry["create"]()
    target = created(response)
    ids = example_ids(target)
    source_items = {str(i.example_id): i for i in run_items(carry["source"])}
    sent = next(iter(dispatched_rows(target).values()))
    carried = {str(i.example_id): i for i in carried_items(target)}
    assert ids[0] in carried and ids[0] not in sent
    item = carried[ids[0]]
    origin = source_items[ids[0]]
    assert item.status == "completed"
    assert item.trial_number == origin.trial_number == 1
    assert item.metadata["carried"] is True
    assert item.metadata["carried_from"]["item_id"] == str(origin.id)
    assert item.output == origin.output
    assert item.latency_ms == origin.latency_ms
    assert item.trace_id == origin.trace_id
    assert [r["value"] for r in item.score_refs] == [
        r["value"] for r in origin.score_refs
    ]
    # The new run's own pins name the new run's metrics.
    run = item.run
    assert {r["metric_id"] for r in item.score_refs} == {
        str(p["metric_id"]) for p in run.evaluator_versions
    }


# 2, 3 ---------------------------------------------------------------------


def test_changed_row_runs(carry):
    target = created(carry["create"]()[0])
    ids = example_ids(target)
    assert ids[2] in next(iter(dispatched_rows(target).values()))
    assert ids[2] not in {str(i.example_id) for i in carried_items(target)}


def test_new_row_runs_and_removed_row_is_not_carried(carry):
    target = created(carry["create"]()[0])
    ids = example_ids(target)
    assert 8 in ids and 7 not in ids
    assert ids[8] in next(iter(dispatched_rows(target).values()))
    assert carry["source_ids"][7] not in {str(i.example_id) for i in run_items(target)}


# 4 ------------------------------------------------------------------------


@pytest.mark.parametrize("value", [..., None])
def test_toggle_off_runs_every_row(carry, value):
    from model_hub.serializers.experiments import ExperimentCreateV2Serializer

    assert "carry_over_from_experiment_id" in ExperimentCreateV2Serializer().fields
    response, _, _ = carry["create"](carry_over_from_experiment_id=value)
    target = created(response)
    sent = next(iter(dispatched_rows(target).values()))
    assert sent == set(example_ids(target).values())
    assert carried_items(target) == []


# 5 ------------------------------------------------------------------------


def test_changed_prompt_config_runs_every_row_of_that_variant_and_the_other_carries(
    auth_client, scope_world
):
    dataset = scope_world[0]
    request = request_body(scope_world)
    base = request["prompt_config"][0]
    request["prompt_config"] = [base, {**base, "name": "second", "model": "gpt-4o"}]
    source = experiment_of(create_run_many(auth_client, request))
    run_source(source)
    move_dataset(dataset)
    changed = {
        **request,
        "name": f"carry-{uuid.uuid4().hex}",
        "start_from_experiment_id": str(source.id),
        "carry_over_from_experiment_id": str(source.id),
        "prompt_config": [base, {**base, "name": "second", "model": "gpt-4.1-mini"}],
    }
    with patch(START, return_value="carry-test"):
        response = auth_client.post(CREATE_URL, changed, format="json")
    target = created(response)
    per_variant = {str(b.native_config_id): b for b in bindings(target)}
    carried_by_run = {}
    for item in carried_items(target):
        carried_by_run.setdefault(str(item.run_id), []).append(item)
    first, second = bindings(target)
    assert len(carried_by_run[str(first.run_id)]) == 6
    assert str(second.run_id) not in carried_by_run
    assert len(per_variant) == 2


def create_run_many(auth_client, request):
    with patch(START, return_value="carry-test"):
        response = auth_client.post(CREATE_URL, request, format="json")
    assert response.status_code == 200, response.content
    experiment_id = response.json()["result"].split("experiment_id=")[1].strip()
    return ExperimentPromptConfig.objects.filter(
        experiment_dataset__experiment_id=experiment_id
    ).first()


# 6 ------------------------------------------------------------------------


def second_template(organization, workspace, user, name):
    template = EvalTemplate.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={
            "required_keys": ["output"],
            "output": "Pass/Fail",
            "eval_type_id": "CustomCodeEval",
        },
        criteria="Is {{output}} fine?",
        model="turing_small",
        eval_type="code",
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=template.config,
        criteria=template.criteria,
        model=template.model,
        user=user,
        organization=organization,
        workspace=workspace,
    )
    return template


def test_changed_evaluator_set_runs_every_row_of_the_variant(
    carry, organization, workspace, user
):
    extra = second_template(organization, workspace, user, "extra")
    metrics = carry["source_request"]["user_eval_metrics"]
    response, _, _ = carry["create"](
        user_eval_metrics=[
            *metrics,
            {
                "template_id": str(extra.id),
                "name": "extra judge",
                "config": {
                    "mapping": {"output": metrics[0]["config"]["mapping"]["output"]}
                },
                "model": "turing_small",
            },
        ]
    )
    target = created(response)
    assert carried_items(target) == []
    sent = next(iter(dispatched_rows(target).values()))
    assert sent == set(example_ids(target).values())


def test_changed_evaluator_version_runs_the_variant(
    carry, organization, workspace, user
):
    template = EvalTemplate.no_workspace_objects.get(
        id=carry["source_request"]["user_eval_metrics"][0]["template_id"]
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={**template.config, "revised": True},
        criteria="Is {{output}} still correct?",
        model=template.model,
        user=user,
        organization=organization,
        workspace=workspace,
    )
    target = created(carry["create"]()[0])
    assert carried_items(target) == []


# 7 ------------------------------------------------------------------------


def test_failed_source_row_is_rerun(auth_client, scope_world):
    request = request_body(scope_world)
    source = experiment_of(create_run(auth_client, request))
    run_source(source, fail_orders={4})
    move_dataset(scope_world[0])
    body = {
        **request,
        "name": f"carry-{uuid.uuid4().hex}",
        "start_from_experiment_id": str(source.id),
        "carry_over_from_experiment_id": str(source.id),
    }
    with patch(START, return_value="carry-test"):
        response = auth_client.post(CREATE_URL, body, format="json")
    target = created(response)
    ids = example_ids(target)
    assert ids[4] in next(iter(dispatched_rows(target).values()))
    assert ids[4] not in {str(i.example_id) for i in carried_items(target)}
    assert len(carried_items(target)) == 5


# 8 ------------------------------------------------------------------------


def test_carried_run_finalizes_complete_without_dispatching_carried_rows(carry):
    target = created(carry["create"]()[0])
    binding = bindings(target)[0]
    dataset = binding.snapshot.experiment.dataset
    mark_native_run(dataset=dataset, run_id=binding.run_id, status="queued")
    sent = set(next(iter(dispatched_rows(target).values())))
    for link in NativeExampleBinding.objects.filter(snapshot=binding.snapshot):
        if str(link.version_item.example_id) not in sent:
            continue
        key = f"target-{link.snapshot_row_id}"
        start_attempt(
            dataset=dataset,
            run_id=binding.run_id,
            snapshot_row_id=link.snapshot_row_id,
            attempt_key=key,
        )
        run = ExperimentRun.objects.get(id=binding.run_id)
        record_attempt(
            dataset=dataset,
            run_id=binding.run_id,
            snapshot_row_id=link.snapshot_row_id,
            attempt_key=key,
            status="completed",
            output="fresh",
            cost=0.5,
            score_refs=[
                {
                    "metric_id": str(p["metric_id"]),
                    "evaluator_version_id": str(p["evaluator_version_id"]),
                    "status": "assessed",
                    "value": 1,
                }
                for p in run.evaluator_versions
            ],
        )
    finished = finish_native_run(dataset=dataset, run_id=binding.run_id)
    assert finished.status == "completed"
    assert run_items(target).count() == 8
    assert len(sent) == 2


# 9 ------------------------------------------------------------------------


def test_carried_spend_is_not_counted_in_run_totals(carry):
    target = created(carry["create"]()[0])
    binding = bindings(target)[0]
    run = ExperimentRun.objects.get(id=binding.run_id)
    carried = carried_items(target)
    assert carried and all(i.cost == 0.25 for i in carried)
    # Only rows that ran in this run count towards its spend: none have run yet.
    totals = project_run(run, dataset=binding.snapshot.experiment.dataset)
    assert totals["cost_usd"] in (None, 0, 0.0)
    assert totals.get("carried_cost_usd") == pytest.approx(0.25 * len(carried))


# 10 -----------------------------------------------------------------------


def test_cells_of_carried_rows_match_source_cells_by_example_not_order(carry):
    target = created(carry["create"]()[0])
    ids = example_ids(target)
    source = carry["source"]
    binding = bindings(target)[0]
    source_binding = bindings(source)[0]

    def output_cells(experiment, bound):
        snapshot = bound.snapshot
        by_row = {
            link.snapshot_row_id: str(link.version_item.example_id)
            for link in NativeExampleBinding.objects.filter(
                snapshot=snapshot
            ).select_related("version_item")
        }
        return {
            by_row[cell.row_id]: cell.value
            for cell in Cell.no_workspace_objects.filter(
                dataset_id=snapshot.snapshot_dataset_id,
                column_id=bound.output_column_id,
                deleted=False,
            )
            if cell.row_id in by_row
        }

    mine, theirs = output_cells(target, binding), output_cells(source, source_binding)
    carried = {str(i.example_id) for i in carried_items(target)}
    assert len(carried) == 6
    for example in carried:
        assert mine[example] == theirs[example]
        assert example in mine and example in theirs
    assert ids[2] not in mine or mine[ids[2]] != theirs[ids[2]]


# 11 -----------------------------------------------------------------------


def test_source_in_another_workspace_or_dataset_is_refused(
    carry, organization, workspace, user
):
    other = Dataset.no_workspace_objects.create(
        name=f"other-{uuid.uuid4().hex}", organization=organization, workspace=workspace
    )
    from model_hub.models.choices import DataTypeChoices, SourceChoices
    from model_hub.models.develop_dataset import Column

    column = Column.no_workspace_objects.create(
        name="q",
        dataset=other,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.no_workspace_objects.create(dataset=other, order=0)
    Cell.no_workspace_objects.create(dataset=other, column=column, row=row, value="x")
    other.column_order = [str(column.id)]
    other.save(update_fields=["column_order"])
    body = {
        **carry["source_request"],
        "name": f"carry-{uuid.uuid4().hex}",
        "dataset_id": str(other.id),
        "carry_over_from_experiment_id": str(carry["source"].id),
    }
    with patch(START, return_value="carry-test"):
        response = carry["client"].post(CREATE_URL, body, format="json")
    assert response.status_code in (400, 404)
    assert "Unknown field" not in response.content.decode()
    assert not ExperimentRunItem.no_workspace_objects.filter(
        metadata__carried=True
    ).exists()


def test_source_without_row_receipts_is_refused(auth_client, scope_world):
    request = request_body(scope_world)
    source = experiment_of(create_run(auth_client, request))
    # A never ran, so it has no per-row results to carry.
    move_dataset(scope_world[0])
    body = {
        **request,
        "name": f"carry-{uuid.uuid4().hex}",
        "carry_over_from_experiment_id": str(source.id),
    }
    with patch(START, return_value="carry-test"):
        response = auth_client.post(CREATE_URL, body, format="json")
    assert response.status_code == 400, response.content
    assert "Unknown field" not in response.content.decode()
    assert "carry" in response.content.decode().lower() or "run every row" in (
        response.content.decode()
    )


# 12 -----------------------------------------------------------------------


def test_carry_write_is_atomic_with_the_run(carry):
    from model_hub.models.experiments import ExperimentsTable

    before = ExperimentRunItem.no_workspace_objects.count()
    experiments = ExperimentsTable.no_workspace_objects.count()
    with patch(
        "model_hub.services.experiment_carry_over._copy_cells",
        side_effect=RuntimeError("copy failed mid-way"),
    ):
        response, _, _ = carry["create"]()
    assert response.status_code >= 400
    assert ExperimentRunItem.no_workspace_objects.count() == before
    assert ExperimentsTable.no_workspace_objects.count() == experiments
    assert not ExperimentRunItem.no_workspace_objects.filter(
        metadata__carried=True
    ).exists()


def test_replay_with_the_same_key_creates_no_second_carry(carry):
    key = {"HTTP_IDEMPOTENCY_KEY": f"carry-{uuid.uuid4().hex}"}
    body = {
        **carry["source_request"],
        "name": f"carry-{uuid.uuid4().hex}",
        "start_from_experiment_id": str(carry["source"].id),
        "carry_over_from_experiment_id": str(carry["source"].id),
    }
    with patch(START, return_value="carry-test"):
        first = carry["client"].post(CREATE_URL, body, format="json", **key)
        second = carry["client"].post(CREATE_URL, body, format="json", **key)
    target = created(first)
    assert second.status_code == 200, second.content
    assert len(carried_items(target)) == 6
    assert run_items(target).count() == 6


# 13 -----------------------------------------------------------------------


def preview(carry, **overrides):
    body = {
        "dataset_id": str(carry["world"][0].id),
        "carry_over_from_experiment_id": str(carry["source"].id),
        "prompt_config": carry["source_request"]["prompt_config"],
        "user_eval_metrics": carry["source_request"]["user_eval_metrics"],
        **overrides,
    }
    return carry["client"].post(PREVIEW_URL, body, format="json")


def test_preview_matches_create(carry):
    response = preview(carry)
    assert response.status_code == 200, response.content
    summary = response.json()["result"]["carry_over"]
    created_response, _, _ = carry["create"]()
    target = created(created_response)
    assert summary["carried"] == len(carried_items(target)) == 6
    assert summary["to_run"] == 2
    assert created_response.json()["carry_over"]["carried"] == summary["carried"]
    assert created_response.json()["carry_over"]["to_run"] == summary["to_run"]


def test_preview_writes_nothing(carry):
    from model_hub.models.experiments import ExperimentsTable

    before = (
        ExperimentsTable.no_workspace_objects.count(),
        ExperimentRunItem.no_workspace_objects.count(),
        Dataset.no_workspace_objects.count(),
        Cell.no_workspace_objects.count(),
    )
    assert preview(carry).status_code == 200
    assert before == (
        ExperimentsTable.no_workspace_objects.count(),
        ExperimentRunItem.no_workspace_objects.count(),
        Dataset.no_workspace_objects.count(),
        Cell.no_workspace_objects.count(),
    )


# 13b ----------------------------------------------------------------------


def _carried_count(target):
    return len(carried_items(target))


@pytest.mark.parametrize(
    "setting",
    [{"error_policy": "zero"}, {"limits": {"tokens": 50}}],
    ids=["error_policy", "limits"],
)
def test_changed_run_policy_runs_every_row(carry, setting):
    response, _, _ = carry["create"](**setting)
    target = created(response)
    assert _carried_count(target) == 0
    assert len(next(iter(dispatched_rows(target).values()))) == 8


def test_preview_names_the_policy_as_the_reason(carry):
    from model_hub.services.experiment_carry_over import REASON_POLICY

    response = preview(carry, error_policy="zero")
    assert response.status_code == 200, response.content
    summary = response.json()["result"]["carry_over"]
    assert summary["carried"] == 0
    assert [v["reason"] for v in summary["variants"]] == [REASON_POLICY]


def test_unchanged_run_policy_still_carries(auth_client, scope_world):
    dataset = scope_world[0]
    policy = {"error_policy": "zero", "limits": {"tokens": 500}}
    request = {**request_body(scope_world), **policy}
    source = experiment_of(create_run(auth_client, request))
    run_source(source)
    move_dataset(dataset)
    body = {
        **request,
        "name": f"carry-{uuid.uuid4().hex}",
        "start_from_experiment_id": str(source.id),
        "carry_over_from_experiment_id": str(source.id),
    }
    with patch(START, return_value="carry-test"):
        response = auth_client.post(CREATE_URL, body, format="json")
    assert _carried_count(created(response)) == 6


# 14 -----------------------------------------------------------------------


def test_graph_variant_carries_only_with_equal_graph_version():
    from model_hub.services import experiment_carry_over

    same = {"graph_id": "g", "graph_version_id": "v1"}
    assert experiment_carry_over.variant_key(same) == experiment_carry_over.variant_key(
        dict(same)
    )
    assert experiment_carry_over.variant_key(same) != experiment_carry_over.variant_key(
        {**same, "graph_version_id": "v2"}
    )
    assert experiment_carry_over.variant_key(same) != experiment_carry_over.variant_key(
        {**same, "graph_id": "other"}
    )


# 15 -----------------------------------------------------------------------


def test_create_contract_declares_the_field_and_rejects_a_misspelling(carry):
    from model_hub.serializers.experiments import ExperimentCreateV2Serializer

    assert "carry_over_from_experiment_id" in ExperimentCreateV2Serializer().fields
    response, _, _ = carry["create"](
        carry_over_from_experiments_id=str(carry["source"].id)
    )
    assert response.status_code == 400


# 16 -----------------------------------------------------------------------


def test_variant_with_every_row_unchanged_carries_all_rows_and_completes(
    carry_shrunk,
):
    response, start, _ = carry_shrunk["create"]()
    target = created(response)
    summary = response.json()["carry_over"]
    assert summary["carried"] == 7 and summary["to_run"] == 0
    assert summary["variants"][0]["reason"] is None
    assert len(carried_items(target)) == len(run_items(target)) == 7
    binding = bindings(target)[0]
    run = ExperimentRun.objects.get(id=binding.run_id)
    assert run.status == "completed" and run.completed_at is not None
    totals = project_run(run, dataset=binding.snapshot.experiment.dataset)
    assert totals["cost_usd"] in (None, 0, 0.0)
    assert totals.get("carried_cost_usd") == pytest.approx(0.25 * 7)
    # Nothing is dispatched: the admitted plan sends no row to any worker.
    assert list(dispatched_rows(target).values()) == [set()]
    context = start.call_args.kwargs["native_runs"][str(binding.native_config_id)]
    assert context["row_count"] == 0


# 17 -----------------------------------------------------------------------


def test_classic_variant_is_refused_with_its_exact_reason(carry):
    from model_hub.services import experiment_carry_over

    target = created(carry["create"]()[0])
    config = ExperimentPromptConfig.objects.get(experiment_dataset__experiment=target)
    ExperimentPromptConfig.no_workspace_objects.filter(id=config.id).update(
        prompt_version=None
    )
    config.refresh_from_db()
    plan = experiment_carry_over.plan(carry["source"], target)
    variant = plan.for_config(config.id)
    assert variant.carry == [] and len(variant.run) == 8
    assert variant.reason == (
        "this variant uses an unversioned prompt, which records no per-row "
        "results, so every row runs"
    )


# 18 -----------------------------------------------------------------------


def test_reason_column_made_for_a_carried_variant_is_in_column_order_next_to_its_score(
    carry,
):
    from model_hub.models.choices import SourceChoices
    from model_hub.models.develop_dataset import Column
    from model_hub.services import experiment_carry_over

    target = created(carry["create"]()[0])
    dataset = target.snapshot_dataset
    binding = bindings(target)[0]
    reasons = Column.no_workspace_objects.filter(
        dataset=dataset,
        source=SourceChoices.EVALUATION_REASON.value,
        deleted=False,
    )
    assert reasons.exists()
    # The target had no reason column yet: carrying has to create it.
    gone = {str(c) for c in reasons.values_list("id", flat=True)}
    reasons.update(deleted=True)
    dataset.refresh_from_db()
    dataset.column_order = [c for c in dataset.column_order if c not in gone]
    dataset.save(update_fields=["column_order"])
    source_binding = bindings(carry["source"])[0]
    pairs = experiment_carry_over._pin_pairs(
        ExperimentRun.objects.get(id=source_binding.run_id).evaluator_versions,
        ExperimentRun.objects.get(id=binding.run_id).evaluator_versions,
    )
    with transaction.atomic():
        experiment_carry_over._mirror_columns(source_binding, binding, pairs)
    dataset.refresh_from_db()
    order = list(dataset.column_order)
    made = list(
        Column.no_workspace_objects.filter(
            dataset=dataset,
            source=SourceChoices.EVALUATION_REASON.value,
            deleted=False,
        )
    )
    assert made
    for reason in made:
        score_id = reason.source_id.split("-sourceid-")[0]
        assert order.count(str(reason.id)) == 1
        assert order.index(str(reason.id)) == order.index(score_id) + 1


# 12 -----------------------------------------------------------------------


def seed_source_scores(source):
    """What the worker leaves in A: a passed score and a reason per row."""
    from model_hub.models.choices import CellStatus, SourceChoices
    from model_hub.models.develop_dataset import Column

    for binding in bindings(source):
        run = ExperimentRun.objects.get(id=binding.run_id)
        dataset = binding.snapshot.snapshot_dataset
        row_ids = [
            link.snapshot_row_id
            for link in NativeExampleBinding.objects.filter(snapshot=binding.snapshot)
        ]
        for pin in run.evaluator_versions:
            score, _ = Column.no_workspace_objects.get_or_create(
                dataset=dataset,
                source=SourceChoices.EXPERIMENT_EVALUATION.value,
                source_id=f"{binding.variant_id}-{binding.output_column_id}"
                f"-sourceid-{pin['metric_id']}",
                deleted=False,
                defaults={"name": "score", "data_type": "float"},
            )
            reason, _ = Column.no_workspace_objects.get_or_create(
                dataset=dataset,
                source=SourceChoices.EVALUATION_REASON.value,
                source_id=f"{score.id}-sourceid-{pin['metric_id']}",
                deleted=False,
                defaults={"name": "score-reason", "data_type": "text"},
            )
            binding.variant.columns.add(score, reason)
            for column, value in ((score, "Passed"), (reason, "Looks right")):
                for row_id in row_ids:
                    Cell.no_workspace_objects.update_or_create(
                        dataset=dataset,
                        column=column,
                        row_id=row_id,
                        defaults={
                            "value": value,
                            "status": CellStatus.PASS.value,
                            "deleted": False,
                        },
                    )


def score_cells(experiment):
    """{example id: {column source: (status, value)}} of the target's score cells."""
    from model_hub.models.choices import SourceChoices
    from model_hub.models.develop_dataset import Column

    out = {}
    for binding in bindings(experiment):
        by_row = {
            link.snapshot_row_id: str(link.version_item.example_id)
            for link in NativeExampleBinding.objects.filter(
                snapshot=binding.snapshot
            ).select_related("version_item")
        }
        columns = Column.no_workspace_objects.filter(
            dataset_id=binding.snapshot.snapshot_dataset_id,
            source__in=[
                SourceChoices.EXPERIMENT_EVALUATION.value,
                SourceChoices.EVALUATION_REASON.value,
            ],
            deleted=False,
        )
        for cell in Cell.no_workspace_objects.filter(
            column__in=columns, deleted=False
        ).select_related("column"):
            if cell.row_id in by_row:
                out.setdefault(by_row[cell.row_id], {})[
                    (cell.column.source, cell.column.name)
                ] = (cell.status, cell.value)
    return out


def start_worker(experiment):
    """The setup step every experiment run begins with (resets eval cells)."""
    from model_hub.views.experiment_runner import ExperimentRunner

    runner = ExperimentRunner(experiment.id)
    runner.load_experiment()
    runner.empty_or_create_evals_column()


def test_carried_rows_keep_the_source_scores_after_worker_setup(carry):
    seed_source_scores(carry["source"])
    target = created(carry["create"]()[0])
    carried = {str(i.example_id) for i in carried_items(target)}
    assert len(carried) == 6
    start_worker(target)
    cells = score_cells(target)
    for example in carried:
        assert cells[example], example
        assert set(cells[example].values()) == {
            ("pass", "Passed"),
            ("pass", "Looks right"),
        }, (example, cells[example])


def test_experiment_completes_once_the_uncarried_rows_finish(carry):
    from model_hub.models.choices import CellStatus, StatusType
    from model_hub.views.experiment_runner import check_and_update_experiment_status

    seed_source_scores(carry["source"])
    target = created(carry["create"]()[0])
    start_worker(target)
    sent = set(next(iter(dispatched_rows(target).values())))
    for binding in bindings(target):
        by_row = {
            link.snapshot_row_id: str(link.version_item.example_id)
            for link in NativeExampleBinding.objects.filter(
                snapshot=binding.snapshot
            ).select_related("version_item")
        }
        running = Cell.no_workspace_objects.filter(
            dataset_id=binding.snapshot.snapshot_dataset_id,
            status=CellStatus.RUNNING.value,
            deleted=False,
        )
        # Only rows the worker was sent may still be running.
        assert {by_row[c.row_id] for c in running} <= sent
        running.update(value="fresh", status=CellStatus.PASS.value)
        binding.variant.columns.update(status=StatusType.COMPLETED.value)
    assert check_and_update_experiment_status(target.id) is True
    target.refresh_from_db()
    assert target.status == StatusType.COMPLETED.value
