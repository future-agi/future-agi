"""Try a prompt, an agent or an HTTP endpoint on one dataset row.

A quick test is an ordinary one-row native run on its own host experiment. The
host is marked ``run_metadata.kind = "quick_test"``: experiment lists and the
suggested-name counter skip it, while its detail and run reads stay available
so the caller can poll the attempt. The run carries the same marker (see
``bind_native_run``), which keeps it out of the default results catalog and
refuses recording.
"""

from datetime import timedelta
from uuid import uuid4

from django.db.models import Q
from django.utils import timezone

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Row
from model_hub.models.experiments import (
    ExperimentAgentConfig,
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentsTable,
)

QUICK_TEST_KIND = "quick_test"
# A host is only needed while its attempt is polled. Past this age the host is
# soft-deleted; its run and stored results stay readable by run id, because the
# run reads scope through the run's dataset version, never the host.
QUICK_TEST_RETENTION = timedelta(days=7)
RETIRE_BATCH = 200


def without_quick_tests(queryset, prefix=""):
    """Drop quick-test hosts from an experiment list. NULL-safe on the key."""
    path = f"{prefix}run_metadata__kind"
    return queryset.filter(
        Q(**{f"{path}__isnull": True}) | ~Q(**{path: QUICK_TEST_KIND})
    )


def is_quick_test(experiment):
    metadata = experiment.run_metadata
    return isinstance(metadata, dict) and metadata.get("kind") == QUICK_TEST_KIND


def live_row(dataset, row_id):
    return Row.no_workspace_objects.filter(
        pk=row_id, dataset=dataset, deleted=False
    ).first()


def stage_quick_test(dataset, row, target, user, workspace):
    """Create the one-row host experiment and stage its native run.

    ``target`` is ``{"kind": "prompt", "version", "model"}``,
    ``{"kind": "agent", "graph_version"}`` or ``{"kind": "http", "entry"}``,
    already resolved in the caller's scope. Runs inside the caller's
    transaction with the dataset locked. Returns ``(experiment, state,
    run_id)``; the caller admits ``state`` after commit.
    """
    from model_hub.services.dataset_snapshot import create_dataset_snapshot
    from model_hub.services.experiment_run_scope import prepare_run_scope
    from model_hub.services.experiment_submit import stage_submission
    from model_hub.views.experiments import _build_and_save_v2_column_order

    run_scope = prepare_run_scope(
        dataset, {"row_ids": [str(row.pk)]}, dataset.organization, workspace
    )
    experiment = ExperimentsTable.objects.create(
        name=f"Quick test {uuid4().hex[:12]}",
        description="",
        dataset=dataset,
        column=None,
        experiment_type="llm",
        prompt_config=[],
        user=user,
        run_scope=run_scope,
        run_metadata={"kind": QUICK_TEST_KIND},
        run_policy={},
    )
    snapshot_dataset, _, _ = create_dataset_snapshot(
        dataset, experiment, native_identity=True
    )
    kind = target["kind"]
    if kind == "prompt":
        _add_prompt(experiment, snapshot_dataset, target["version"], target["model"])
        intent = {"row_id": str(row.pk), "version": str(target["version"].pk)}
    elif kind == "agent":
        _add_agent(experiment, snapshot_dataset, target["graph_version"])
        intent = {
            "row_id": str(row.pk),
            "agent_version": str(target["graph_version"].pk),
        }
    else:
        _add_http(experiment, target["entry"])
        intent = {"row_id": str(row.pk), "kind": "http"}
    _build_and_save_v2_column_order(experiment, snapshot_dataset)
    state = stage_submission(
        experiment,
        {"quick_test": intent},
        "create",
        max_concurrent_rows=10,
        authorized_workspace=workspace,
    )
    if kind == "http":
        run_ids = _bind_http_run(experiment, state)
    else:
        runs = state["workflow_args"].get("native_runs", {})
        run_ids = [str(run["run_id"]) for run in runs.values()]
    if len(run_ids) != 1:
        raise ValueError("A quick test needs exactly one native run.")
    return experiment, state, run_ids[0]


def _add_prompt(experiment, snapshot_dataset, version, model):
    from model_hub.services.column_service import create_experiment_column

    params = dict(model.get("params") or {})
    edt = ExperimentDatasetTable.objects.create(
        name=model["id"], experiment=experiment, status=StatusType.NOT_STARTED.value
    )
    ExperimentPromptConfig.objects.create(
        experiment_dataset=edt,
        prompt_template=version.original_template,
        prompt_version=version,
        name=model["id"],
        model=model["id"],
        model_display_name=None,
        model_config={},
        model_params=params,
        configuration={},
        output_format="string",
        order=0,
        messages=None,
    )
    column, _ = create_experiment_column(
        dataset=snapshot_dataset,
        source_id=edt.id,
        name=model["id"],
        output_format="string",
        response_format=None,
        status=StatusType.NOT_STARTED.value,
    )
    edt.columns.add(column)


def _add_agent(experiment, snapshot_dataset, graph_version):
    """The full create's agent entry (views/experiments.py, V2 create post):
    one EDT, one ExperimentAgentConfig and the graph's output columns."""
    from model_hub.views.experiment_runner import ExperimentRunner

    name = f"{graph_version.graph.name} v{graph_version.version_number}"
    edt = ExperimentDatasetTable.objects.create(
        name=name, experiment=experiment, status=StatusType.NOT_STARTED.value
    )
    config = ExperimentAgentConfig.objects.create(
        experiment_dataset=edt,
        graph_id=graph_version.graph_id,
        graph_version_id=graph_version.id,
        name=name,
        order=0,
    )
    ExperimentRunner.create_agent_output_columns(config, str(snapshot_dataset.id))


def _add_http(experiment, entry):
    """The full create's HTTP entry: the source row and its output column.

    persist_http_source refuses a mapping column that is not a live column of
    this dataset (ValueError, a 400 that rolls the whole quick test back).
    """
    from model_hub.services.http_experiment_source import (
        create_http_output_column,
        persist_http_source,
    )

    source = persist_http_source(experiment, entry, order=0)
    create_http_output_column(experiment, source)


def _bind_http_run(experiment, state):
    """HTTP runs are bound after staging, as the full create does."""
    from model_hub.models.native_experiment_runs import NativeRunBinding
    from model_hub.services.http_experiment_source import bind_http_submission

    bind_http_submission(experiment, state["admission_id"])
    return [
        str(run_id)
        for run_id in NativeRunBinding.objects.filter(
            variant__experiment=experiment
        ).values_list("run_id", flat=True)
    ]


def retire_old_quick_tests(dataset=None, *, now=None, batch=RETIRE_BATCH):
    """Soft-delete quick-test hosts older than the retention. Returns the count.

    Only hosts marked ``run_metadata.kind == "quick_test"`` are touched, never
    their runs. ``dataset`` limits the sweep to one dataset; at most ``batch``
    hosts go per call, the oldest first, so a backlog clears over later calls.
    """
    now = now or timezone.now()
    hosts = ExperimentsTable.all_objects.filter(
        run_metadata__kind=QUICK_TEST_KIND,
        deleted=False,
        created_at__lt=now - QUICK_TEST_RETENTION,
    )
    if dataset is not None:
        hosts = hosts.filter(dataset=dataset)
    ids = list(hosts.order_by("created_at").values_list("pk", flat=True)[:batch])
    return ExperimentsTable.all_objects.filter(pk__in=ids, deleted=False).update(
        deleted=True, deleted_at=now
    )
