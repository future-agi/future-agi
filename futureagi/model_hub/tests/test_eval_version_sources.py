"""Catalog/preview actions execute exact external and HTTP stored versions."""

from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4

import pytest

from model_hub.models.evals_metric import EvalTemplateVersion
from model_hub.models.experiments import ExperimentRun
from model_hub.models.native_experiment_runs import NativeRunBinding
from model_hub.services import http_run_recording
from model_hub.services.experiment_run_writes import _digest
from model_hub.services.experiment_submit import state_of
from model_hub.tests import test_external_run_evaluations as external
from model_hub.tests import test_http_stored_evaluations as http
from model_hub.tests.eval_version_rewrite import allow_content_rewrites

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]
stored_run = external.stored_run
dispatched = external.dispatched
synthetic = external.synthetic
tenants = http.tenants


def target_version(old):
    return EvalTemplateVersion.objects.create(
        eval_template=old.eval_template,
        organization=old.organization,
        workspace=old.workspace,
        version_number=old.version_number + 1,
        **{
            field: deepcopy(getattr(old, field))
            for field in (
                "config_snapshot",
                "prompt_messages",
                "model",
                "output_type_normalized",
                "pass_threshold",
                "choice_scores",
            )
        },
        criteria="Selected immutable rubric",
    )


def preview_action(client, dataset, parent, metric, target):
    catalog = client.get(f"/model-hub/datasets/{dataset.id}/runs/")
    assert catalog.status_code == 200, catalog.content
    definition = next(
        d
        for d in catalog.json()["result"]["metric_defs"]
        if str(parent.id) in d["runs"]
        and d["local_metric_ids"][str(parent.id)] == str(metric.id)
    )
    assert definition["latest_version_id"] == str(target.id)
    preview = client.get(
        f"/model-hub/eval-templates/{metric.template_id}/versions/"
        f"{definition['latest_version']}/preview/",
        {"run_id": str(parent.id), "metric_id": str(metric.id)},
    )
    assert preview.status_code == 200, preview.content
    action = preview.json()["result"]["version_action"]
    assert action == definition["version_actions"][str(parent.id)]
    return action


@pytest.fixture
def scored_external(
    auth_client, stored_run, dispatched, synthetic, django_capture_on_commit_callbacks
):
    w = stored_run
    with django_capture_on_commit_callbacks(execute=True):
        response = external._post(auth_client, w)
    assert response.status_code == 200, response.content
    assert external._worker(w.body["run_id"])["status"] == "completed"
    w.parent = ExperimentRun.no_workspace_objects.get(pk=w.body["run_id"])
    synthetic.clear()
    dispatched.reset_mock()
    return w


@pytest.mark.parametrize("pinned", [False, True])
def test_external_preview_confirmation_executes_without_experiment(
    auth_client,
    scored_external,
    dispatched,
    synthetic,
    django_capture_on_commit_callbacks,
    pinned,
):
    w = scored_external
    if pinned:
        w.metric.pinned_version = w.pin
        w.metric.save(update_fields=["pinned_version"])
    before_pin = w.metric.pinned_version_id
    target = target_version(w.pin)
    before = external._evidence(w)
    action = preview_action(auth_client, w.dataset, w.parent, w.metric, target)
    assert action == {
        "kind": "external",
        "metric_id": str(w.metric.id),
        "experiment_id": None,
        "reason": None,
    }
    assert dispatched.call_count == 0
    body = {
        "run_id": str(uuid4()),
        "evaluator_metric_id": action["metric_id"],
        "evaluator_version_id": str(target.id),
    }
    with django_capture_on_commit_callbacks(execute=True):
        response = external._post(auth_client, w, body)
    assert response.status_code == 200, response.content
    assert dispatched.call_count == 1
    child = ExperimentRun.no_workspace_objects.get(pk=body["run_id"])
    assert child.experiment_id is None
    assert child.evaluator_versions[0]["evaluator_version_id"] == str(target.id)
    assert child.evaluator_versions[0]["criteria"] == target.criteria
    comparison = child.evaluator_versions[0]["comparison"]["identity"]
    assert comparison["evaluator_version_id"] == str(target.id)
    assert comparison["version_number"] == target.version_number
    assert external._worker(child.id) == {
        "run_id": str(child.id),
        "status": "completed",
    }
    assert [(v["question"], v["expected"], v["answer"]) for v in synthetic] == [
        (1, 1, 1),
        (1, 1, 2),
    ]
    for item in child.items.all():
        assert item.score_refs == [
            {
                "metric_id": str(w.metric.id),
                "evaluator_version_id": str(target.id),
                "status": "assessed",
                "value": 0.75,
                "explanation": "stored answer checked",
            }
        ]
    w.metric.refresh_from_db()
    assert w.metric.pinned_version_id == before_pin
    assert external._evidence(w) == before
    with django_capture_on_commit_callbacks(execute=True):
        assert external._post(auth_client, w, body).status_code == 200
    assert external._worker(child.id)["status"] == "completed"
    assert dispatched.call_count == 1
    assert len(synthetic) == 2
    changed = {**body, "evaluator_version_id": str(w.pin.id)}
    assert external._post(auth_client, w, changed).status_code == 409


@pytest.mark.parametrize("invalid", ["missing", "other-template", "workspace"])
def test_external_selected_version_is_scoped_before_child_creation(
    auth_client,
    scored_external,
    dispatched,
    invalid,
):
    w = scored_external
    target = target_version(w.pin)
    if invalid == "missing":
        identifier = uuid4()
    elif invalid == "other-template":
        from model_hub.models.evals_metric import EvalTemplate

        other = EvalTemplate.no_workspace_objects.create(
            name="other",
            owner="user",
            organization=w.template.organization,
            workspace=w.template.workspace,
        )
        with allow_content_rewrites():
            EvalTemplateVersion._base_manager.filter(pk=target.id).update(
                eval_template=other,
            )
        identifier = target.id
    else:
        from accounts.models.workspace import Workspace

        other = Workspace.no_workspace_objects.create(
            name="Other",
            organization=w.template.organization,
            is_active=True,
            created_by=w.metric.user,
        )
        with allow_content_rewrites():
            EvalTemplateVersion._base_manager.filter(pk=target.id).update(
                workspace=other
            )
        identifier = target.id
    child_id = uuid4()
    response = external._post(
        auth_client,
        w,
        {
            "run_id": str(child_id),
            "evaluator_metric_id": str(w.metric.id),
            "evaluator_version_id": str(identifier),
        },
    )
    assert response.status_code == 409, response.content
    assert not ExperimentRun.no_workspace_objects.filter(pk=child_id).exists()
    assert dispatched.call_count == 0


@pytest.mark.parametrize("appended", [False, True])
def test_http_preview_confirmation_pins_selected_run_and_version(tenants, appended):
    w = http._appended_terminal(tenants) if appended else http._terminal(tenants)
    parent = http._run(w)
    from model_hub.services.native_run_binding import run_examples

    w.links = run_examples(parent.native_binding, parent)
    target = http._new_version(w)
    old_pin = w.metric.pinned_version_id
    before = http._evidence(w)
    action = preview_action(w.actor["client"], w.dataset, parent, w.metric, target)
    assert action == {
        "kind": "experiment",
        "metric_id": str(w.metric.id),
        "experiment_id": str(w.experiment.id),
        "reason": None,
    }
    url = f"/model-hub/experiments/v2/{w.experiment.id}/rerun-cells/"
    body = {
        "source_ids": [str(parent.id)],
        "user_eval_metric_ids": [action["metric_id"]],
        "evaluator_version_ids": {action["metric_id"]: str(target.id)},
    }
    with (
        http._scoring_only() as starts,
        patch.object(
            http_run_recording,
            "bind_http_run",
            wraps=http_run_recording.bind_http_run,
        ) as bind,
    ):
        response = w.actor["client"].post(
            url,
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY="version-selection",
        )
        assert response.status_code == 200, response.content
        assert sum(start.call_count for start in starts) == 1
        assert bind.call_count == 1
        assert bind.call_args.kwargs["evaluator_version_ids"] == {
            str(w.metric.id): str(target.id),
        }
        assert bind.call_args.kwargs["generation"].pk == parent.dataset_version_id
        state = state_of(w.experiment)
        assert state["state"] == "accepted"
        contexts = state["workflow_args"]["native_runs"]
        assert list(contexts) == [str(parent.id)]
        context = contexts[str(parent.id)]
        assert context["target_key"] == str(parent.id)
        assert context["config_id"] == str(w.source.pk)
        assert context["selected_stored_outputs"] is True
        assert list(state["execution_plan"]["targets"]) == [str(parent.id)]
        child = NativeRunBinding.objects.get(run_id=context["run_id"]).run
        assert child.dataset_version_id == parent.dataset_version_id
        assert child.metadata["native_dispatch_hash"] == _digest(context)
        assert child.metadata["native_identity"]["selected_parent_run_id"] == str(
            parent.id
        )
        assert child.evaluator_versions[0]["evaluator_version_id"] == str(target.id)
        assert child.evaluator_versions[0]["version_number"] == 2
        assert child.evaluator_versions[0]["explicit_pin"] is True
        assert {
            ref["run_id"]
            for ref in child.metadata["native_identity"]["evaluation_sources"].values()
        } == {str(parent.id)}
        with patch.object(http.activities, "close_old_connections"):
            assert (
                http.activities._mark_experiment_running_sync(
                    str(w.experiment.id),
                    refuse_if_stopped=True,
                )["status"]
                == "READY"
            )
        setup = http.activities._setup_native_prompt(
            str(w.experiment.id),
            str(w.experiment.snapshot_dataset_id),
            str(w.source.pk),
            context,
        )
        assert set(setup["row_ids"]) == {str(link.snapshot_row_id) for link in w.links}
        # The helper checks the runner's pin against this request-local instance.
        # Do not save it: the persisted reusable binding must remain unchanged.
        w.metric.pinned_version = target
        with http._synthetic_score(w, context) as engine:
            for link in w.links:
                assert http._worker(w, context, link)["status"] == "COMPLETED"
            assert engine.call_count == len(w.links)
        child = http._finish_stored(w, context)
        for item in child.items.all():
            assert item.score_refs == [
                {
                    "metric_id": str(w.metric.id),
                    "evaluator_version_id": str(target.id),
                    "status": "assessed",
                    "value": 0.75,
                    "explanation": "stored answer checked",
                }
            ]
        w.metric.refresh_from_db()
        assert w.metric.pinned_version_id == old_pin
        http._assert_parent_unchanged(w, before)
        completed = http._evidence(w)
        with http._synthetic_score(w, context) as replay_engine:
            for link in w.links:
                assert http._worker(w, context, link)["status"] == "COMPLETED"
        replay_engine.assert_not_called()
        response = w.actor["client"].post(
            url,
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY="version-selection",
        )
        assert response.status_code == 200, response.content
        assert sum(start.call_count for start in starts) == 1
        assert bind.call_count == 1
        assert state_of(w.experiment)["workflow_args"]["native_runs"] == contexts
        assert http._evidence(w) == completed


def test_external_confirmation_requires_workspace_write(
    auth_client,
    scored_external,
    monkeypatch,
    dispatched,
):
    w = scored_external
    target = target_version(w.pin)
    count = ExperimentRun.no_workspace_objects.count()
    monkeypatch.setattr(type(w.metric.user), "can_write_to_workspace", lambda *a: False)
    response = external._post(
        auth_client,
        w,
        {
            "run_id": str(uuid4()),
            "evaluator_metric_id": str(w.metric.id),
            "evaluator_version_id": str(target.id),
        },
    )
    assert response.status_code == 403, response.content
    assert ExperimentRun.no_workspace_objects.count() == count
    assert dispatched.call_count == 0


def test_http_confirmation_requires_workspace_write(tenants, monkeypatch):
    w = http._terminal(tenants)
    parent, target = http._run(w), http._new_version(w)
    url = f"/model-hub/experiments/v2/{w.experiment.id}/rerun-cells/"
    body = {
        "source_ids": [str(parent.id)],
        "user_eval_metric_ids": [str(w.metric.id)],
        "evaluator_version_ids": {str(w.metric.id): str(target.id)},
    }
    count = ExperimentRun.no_workspace_objects.count()
    monkeypatch.setattr(
        type(w.actor["user"]),
        "can_write_to_workspace",
        lambda *a: False,
    )
    with http._scoring_only() as starts:
        response = w.actor["client"].post(url, body, format="json")
    assert response.status_code == 403, response.content
    assert ExperimentRun.no_workspace_objects.count() == count
    assert sum(start.call_count for start in starts) == 0


def test_external_selected_parent_is_hidden_from_other_workspace(
    auth_client,
    scored_external,
    dispatched,
):
    from accounts.models.workspace import Workspace
    from model_hub.models.develop_dataset import Dataset

    w = scored_external
    target = target_version(w.pin)
    other = Workspace.no_workspace_objects.create(
        organization=w.template.organization,
        name="Other",
        is_active=True,
        created_by=w.metric.user,
    )
    Dataset.no_workspace_objects.filter(pk=w.dataset.id).update(workspace=other)
    response = external._post(
        auth_client,
        w,
        {
            "run_id": str(uuid4()),
            "evaluator_metric_id": str(w.metric.id),
            "evaluator_version_id": str(target.id),
        },
    )
    assert response.status_code == 404
    assert response.json()["message"] == "Experiment run not found"
    assert dispatched.call_count == 0


def test_selected_http_run_does_not_replace_an_active_admission(tenants):
    from model_hub.models.choices import StatusType

    w = http._terminal(tenants)
    parent, target = http._run(w), http._new_version(w)
    w.experiment.status = StatusType.RUNNING.value
    w.experiment.save(update_fields=["status"])
    before = state_of(w.experiment)
    count = NativeRunBinding.objects.count()
    with http._scoring_only() as starts:
        response = w.actor["client"].post(
            f"/model-hub/experiments/v2/{w.experiment.id}/rerun-cells/",
            {
                "source_ids": [str(parent.id)],
                "user_eval_metric_ids": [str(w.metric.id)],
                "evaluator_version_ids": {str(w.metric.id): str(target.id)},
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY="new-selection",
        )
    assert response.status_code == 409, response.content
    assert state_of(w.experiment) == before
    assert NativeRunBinding.objects.count() == count
    assert sum(start.call_count for start in starts) == 0


@pytest.mark.parametrize("appended", [False, True])
def test_ordinary_http_scoring_has_no_selected_version_map(tenants, appended):
    w = http._appended_terminal(tenants) if appended else http._terminal(tenants)
    with (
        http._scoring_only() as starts,
        patch.object(
            http_run_recording,
            "bind_http_run",
            wraps=http_run_recording.bind_http_run,
        ) as bind,
    ):
        context = http._start_stored(w, starts, door="rerun")
        assert bind.call_count == 1
        assert bind.call_args.kwargs["evaluator_version_ids"] is None
        assert bind.call_args.kwargs["parent_sources"] is None
        assert "target_key" not in context
        assert "selected_stored_outputs" not in context
        assert list(state_of(w.experiment)["workflow_args"]["native_runs"]) == [
            str(w.source.pk),
        ]
        with http._synthetic_score(w, context) as engine:
            for link in w.links:
                assert http._worker(w, context, link)["status"] == "COMPLETED"
        assert engine.call_count == len(w.links)
        child = http._finish_stored(w, context)
        assert child.evaluator_versions[0]["evaluator_version_id"] == str(
            w.metric.pinned_version_id
        )


def _unrelated_http_cells(world):
    from model_hub.models.choices import SourceChoices, StatusType
    from model_hub.models.develop_dataset import Cell, Column
    from model_hub.models.experiments import ExperimentDatasetTable

    snapshot = world.experiment.snapshot_dataset
    base = Column.no_workspace_objects.create(
        dataset=snapshot,
        name="Base output",
        data_type="text",
        source=SourceChoices.OTHERS.value,
        status=StatusType.COMPLETED.value,
    )
    base_scores = Column.no_workspace_objects.create(
        dataset=snapshot,
        name=world.metric.name,
        data_type="float",
        source=SourceChoices.EVALUATION.value,
        source_id=str(world.metric.id),
        status=StatusType.COMPLETED.value,
    )
    sibling = ExperimentDatasetTable.no_workspace_objects.create(
        experiment=world.experiment,
        name="Unselected variant",
        legacy_prompt_config={},
        status=StatusType.COMPLETED.value,
    )
    output = Column.no_workspace_objects.create(
        dataset=snapshot,
        name="Unselected output",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
        source_id=str(sibling.id),
        status=StatusType.COMPLETED.value,
    )
    scores = Column.no_workspace_objects.create(
        dataset=snapshot,
        name="Unselected score",
        data_type="float",
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        source_id=f"{sibling.id}-{output.id}-sourceid-{world.metric.id}",
        status=StatusType.COMPLETED.value,
    )
    sibling.columns.add(output, scores)
    for link in world.links:
        for column, value in (
            (base, "base answer"),
            (base_scores, "0.25"),
            (output, "unselected answer"),
            (scores, "0.5"),
        ):
            Cell.no_workspace_objects.create(
                dataset=snapshot,
                row_id=link.snapshot_row_id,
                column=column,
                value=value,
                status="pass",
            )
    world.experiment.column = base
    world.experiment.save(update_fields=["column"])
    return [base, base_scores, output, scores]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("appended", [False, True])
def test_selected_http_parent_dispatch_preserves_unrelated_evaluations(
    tenants,
    appended,
):
    from model_hub.models.develop_dataset import Cell
    from model_hub.tests import test_selected_stored_evaluations as selected
    from model_hub.views.eval_runner import EvaluationRunner

    w = http._appended_terminal(tenants) if appended else http._terminal(tenants)
    parent = http._run(w)
    from model_hub.services.native_run_binding import run_examples

    w.links = run_examples(parent.native_binding, parent)
    columns = _unrelated_http_cells(w)
    untouched = list(
        Cell.no_workspace_objects.filter(column__in=columns).order_by("id").values()
    )
    before = http._evidence(w)
    old_pin = w.metric.pinned_version_id
    target = EvalTemplateVersion.objects.create(
        eval_template=w.metric.template,
        version_number=2,
        organization=w.actor["org"],
        workspace=w.actor["workspace"],
        config_snapshot={"output": "score", "eval_type_id": "NativeFixture"},
        output_type_normalized="percentage",
    )
    body = {
        "source_ids": [str(parent.id)],
        "user_eval_metric_ids": [str(w.metric.id)],
        "evaluator_version_ids": {str(w.metric.id): str(target.id)},
    }
    with (
        http._scoring_only() as starts,
        selected.native.native_eval_transport(score=0.75) as (engine, usage_log),
        patch.object(EvaluationRunner, "_emit_cell_usage", autospec=True) as usage,
        patch.object(http.activities, "close_old_connections"),
    ):
        response = w.actor["client"].post(
            f"/model-hub/experiments/v2/{w.experiment.id}/rerun-cells/",
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY="selected-parent-dispatch",
        )
        assert response.status_code == 200, response.content
        assert sum(start.call_count for start in starts) == 1
        start = next(start for start in starts if start.call_count)
        args = start.call_args.kwargs
        context = args["native_runs"][str(parent.id)]
        result, calls, children = selected._parent_dispatch(
            {"experiment": w.experiment},
            args,
        )
        assert result.total_rows_processed == len(w.links)
        assert result.failed_rows == 0
        assert [name for name, _ in calls] == [
            "setup_experiment_activity",
            "mark_experiment_running_activity",
            "analyze_dependencies_activity",
            "check_experiment_status_activity",
        ]
        assert [child.native_context for child in children] == [context]
        assert [child.experiment_prompt_config_id for child in children] == [
            str(w.source.id),
        ]
        assert engine.run.call_count == len(w.links)
        assert sorted(call.kwargs["output"] for call in engine.run.call_args_list) == (
            sorted(item.output for item in parent.items.all())
        )
        assert usage_log.call_count == len(w.links)
        assert [
            call.kwargs["config"]["reference_id"] for call in usage_log.call_args_list
        ] == [str(w.metric.id) for _ in w.links]
        assert [
            call.kwargs["config"]["version_id"] for call in usage_log.call_args_list
        ] == [str(target.id) for _ in w.links]
        assert usage.call_count == len(w.links)
        assert {
            (call.args[0]._native_pin["metric_id"], str(call.args[3].id))
            for call in usage.call_args_list
        } == {(str(w.metric.id), str(link.snapshot_row_id)) for link in w.links}
        child = NativeRunBinding.objects.get(run_id=context["run_id"]).run
        assert child.status == "completed"
        assert child.items.count() == len(w.links)
        for item in child.items.all():
            assert item.score_refs == [
                {
                    "metric_id": str(w.metric.id),
                    "evaluator_version_id": str(target.id),
                    "status": "assessed",
                    "value": 0.75,
                    "explanation": "actual engine result",
                }
            ]
        completed = http._evidence(w)
        for link in w.links:
            assert http._worker(w, context, link)["status"] == "COMPLETED"
        assert engine.run.call_count == len(w.links)
        assert usage_log.call_count == len(w.links)
        assert usage.call_count == len(w.links)
        assert http._evidence(w) == completed
    assert (
        list(
            Cell.no_workspace_objects.filter(column__in=columns).order_by("id").values()
        )
        == untouched
    )
    w.metric.refresh_from_db()
    assert w.metric.pinned_version_id == old_pin
    http._assert_parent_unchanged(w, before)
