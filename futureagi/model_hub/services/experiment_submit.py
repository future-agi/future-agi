"""Commit experiment submission intent before admitting retryable execution."""

import hashlib
import json
import uuid
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from functools import wraps

import structlog
from django.db import transaction
from rest_framework.response import Response

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentsTable
from model_hub.services import experiment_target_admission as target_admission
from model_hub.services.experiment_spend_cap import (
    RUN_WRITE_METADATA_KEY as _SPEND_CAP_RUN_KEY,
)
from model_hub.services.experiment_spend_cap import (
    SPEND_CAP_LIMIT_KEY,
    SPEND_CAP_STOP_REASON_CODE,
    SpendCapReached,
    check_or_stop_run_spend_cap,
    experiment_spend_cap_usd,
    pinned_run_spend_cap_usd,
    run_stop_reason,
)
from model_hub.services.experiment_spend_cap import (
    assert_run_within_spend_cap as _assert_spend_cap_pure,
)

STATE_KEY = "_experiment_v2_submission"
ADMISSIONS_KEY = "_experiment_v2_admissions"
logger = structlog.get_logger(__name__)


@dataclass
class Submission:
    experiment_id: str
    response: Response
    admission_id: str | None = None
    #: Starts a run that has no staged admission, given ``response``. It is called
    #: once the mutation is saved: a worker reads only what is committed.
    start: Callable[[Response], None] | None = None


def request_hash(data, operation):
    canonical = json.dumps(
        [operation, data], sort_keys=True, default=str, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def state_of(experiment):
    if not experiment.snapshot_dataset_id:
        return {}
    config = (
        Dataset.no_workspace_objects.filter(id=experiment.snapshot_dataset_id)
        .values_list("dataset_config", flat=True)
        .first()
    )
    return (config or {}).get(STATE_KEY, {})


def _admission_records(config):
    """Durable history is independent of the mutable latest-command cache."""
    records = deepcopy((config or {}).get(ADMISSIONS_KEY, {}))
    latest = (config or {}).get(STATE_KEY, {})
    if latest.get("admission_id"):
        records.setdefault(latest["admission_id"], deepcopy(latest))
    return records


def _remember_submission(config, state):
    """Insert immutable intent once; only its acknowledgement can advance.

    A latest-cache invalidation deliberately removes request_hash. It must not
    erase the original intent when a later PUT/append archives that cache.
    """
    if state.get("admission_id"):
        records = _admission_records(config)
        stored = records.setdefault(state["admission_id"], deepcopy(state))
        if stored.get("state") == "pending" and state.get("state") == "accepted":
            stored.update(state="accepted", workflow_id=state["workflow_id"])
        if stored.get("state") == "pending" and state.get("state") == "cancelled":
            stored.update(
                state="cancelled",
                cancelled_pending=True,
                cancellation_reason="stopped_before_acknowledgement",
            )
        config[ADMISSIONS_KEY] = records


def _peek_record(config, admission_id):
    """The journal entry, else the latest cache when it is that admission. No copy."""
    config = config or {}
    record = (config.get(ADMISSIONS_KEY) or {}).get(str(admission_id))
    if record is None:
        latest = config.get(STATE_KEY) or {}
        record = latest if latest.get("admission_id") == str(admission_id) else {}
    return record


def _submission_record(config, admission_id=None):
    if admission_id is None:
        return deepcopy((config or {}).get(STATE_KEY, {}))
    return deepcopy(_peek_record(config, admission_id))


def matching_submission(experiment, data, operation):
    """Recognize retries and refuse edits over unresolved or running work."""
    state = state_of(experiment)
    if state.get("request_hash") == request_hash(data, operation):
        return True
    if state.get("state") == "pending":
        raise ValueError(
            "An earlier submission is unconfirmed. Retry that submission before editing."
        )
    if experiment.status in (StatusType.QUEUED.value, StatusType.RUNNING.value):
        raise ValueError(
            "Wait for the current execution to finish before changing its configuration."
        )
    return False


#: Why a native subset is not staged while the experiment's own run is going.
BOUND_EXECUTION_REFUSAL = (
    "Wait for or cancel the bound execution before changing its configuration."
)
ACTIVE_SUBSET_REFUSAL = "Retry the active execution before starting another subset."


class ActiveBatchRefusal(ValueError):
    """A full rerun is not staged while work of one of its experiments goes on."""


def only_a_rerun_is_going(experiment):
    """Whether the newest admitted work is a rerun of columns, cells or
    evaluations. One is staged only when the experiment's own run has ended."""
    state = state_of(experiment)
    return (
        state.get("state") == "accepted"
        and (state.get("execution_plan") or {}).get("operation") == "subset"
    )


def ensure_native_idle(experiment):
    """Never mutate shared configs/cells underneath an admitted immutable run."""
    from model_hub.models.native_experiment_runs import NativeRunBinding

    if (
        NativeRunBinding.objects.filter(
            snapshot__experiment=experiment,
            run__deleted=False,
            run__completed_at__isnull=True,
        )
        # Terminal status also fences writes, including imported runs whose
        # completion timestamp was not populated. Never rewrite their evidence.
        .exclude(run__status__in=("completed", "failed", "cancelled"))
        .exclude(
            run__task_kind="external",
            run__metadata__native_identity__execution_mode="http",
        )
        .exists()
    ):
        raise ValueError(BOUND_EXECUTION_REFUSAL)


def run_is_going(experiment):
    """Whether a run of this experiment is going: it is Queued or Running, an
    admission of it is pending, or one of its native runs is unfinished."""
    if experiment.status in (StatusType.QUEUED.value, StatusType.RUNNING.value):
        return True
    if state_of(experiment).get("state") == "pending":
        return True
    try:
        ensure_native_idle(experiment)
    except ValueError:
        return True
    return False


def configuration_membership(experiment):
    """Non-dispatch edits are removals or clearing the base target, not execution."""
    from model_hub.models.experiments import (
        ExperimentAgentConfig,
        ExperimentPromptConfig,
    )

    configs = [
        tuple(
            cls.no_workspace_objects.filter(
                experiment_dataset__experiment=experiment,
                experiment_dataset__deleted=False,
                deleted=False,
            )
            .order_by("id")
            .values_list("id", flat=True)
        )
        for cls in (ExperimentPromptConfig, ExperimentAgentConfig)
    ]
    return (
        experiment.column_id,
        *configs,
        tuple(
            experiment.user_eval_template_ids.through.objects.filter(
                experimentstable_id=experiment.pk,
            )
            .order_by("userevalmetric_id")
            .values_list("userevalmetric_id", flat=True)
        ),
    )


def invalidate_accepted_replay(experiment):
    """A successful non-dispatch edit invalidates replay, never pending recovery."""
    snapshot = Dataset.no_workspace_objects.select_for_update().get(
        pk=experiment.snapshot_dataset_id
    )
    config = dict(snapshot.dataset_config or {})
    state = dict(config.get(STATE_KEY, {}))
    if state.get("state") == "pending":
        raise ValueError(
            "Retry the unconfirmed submission before editing its configuration."
        )
    if "request_hash" in state:
        _remember_submission(config, state)
        state.pop("request_hash")
        config[STATE_KEY] = state
        snapshot.dataset_config = config
        snapshot.save(update_fields=["dataset_config"])


def stage_rerun_batch(experiments, data, workspace, execution_key=None, actor=None):
    """Resolve a cohort from durable admissions, never members' latest slots.

    The caller locks and authorizes the complete requested set. A completed
    member can be edited or run again without replacing this cohort's receipt.
    Return exact admission IDs so admission cannot accidentally dispatch a
    sibling's newer PUT/append intent after the transaction commits.
    ``actor`` is the person who asked for the runs (see stage_submission).
    """
    execution_key = validate_execution_key(execution_key)
    digest = request_hash(data, "rerun")
    members = sorted(str(experiment.id) for experiment in experiments)
    histories, states, recoverable = {}, {}, set()
    for experiment in experiments:
        config = (
            Dataset.no_workspace_objects.select_for_update()
            .get(
                pk=experiment.snapshot_dataset_id,
            )
            .dataset_config
            or {}
        )
        history = _admission_records(config)
        latest = config.get(STATE_KEY, {})
        histories[str(experiment.id)], states[str(experiment.id)] = history, latest
        for record in history.values():
            active = latest.get("admission_id") == record.get(
                "admission_id"
            ) and experiment.status in (
                StatusType.QUEUED.value,
                StatusType.RUNNING.value,
            )
            if (
                record.get("request_hash") == digest
                and record.get("batch_id")
                and (record.get("state") == "pending" or active)
            ):
                recoverable.add(record["batch_id"])
    if execution_key is not None:
        # An explicit key names a durable cohort even after terminal completion.
        # Only the complete set authorized/locked by the caller is searched;
        # journal member IDs never grant authorization to another experiment.
        keyed = {
            member: [
                record
                for record in histories[member].values()
                if record.get("execution_key") == execution_key
            ]
            for member in members
        }
        if any(keyed.values()):
            if any(len(records) != 1 for records in keyed.values()):
                raise ExecutionKeyConflict(
                    "Idempotency-Key already names a different execution cohort."
                )
            records = [keyed[member][0] for member in members]
            batches = {record.get("batch_id") for record in records}
            if (
                len(batches) != 1
                or None in batches
                or any(
                    record.get("request_hash") != digest
                    or record.get("batch_members") != members
                    or record.get("state") not in {"pending", "accepted", "cancelled"}
                    for record in records
                )
            ):
                raise ExecutionKeyConflict(
                    "Idempotency-Key already names a different execution request."
                )
            return {member: keyed[member][0]["admission_id"] for member in members}
        # A new explicit key is not aliased to an older same-body request.
        # Existing pending/running checks still prevent overlapping work.
        recoverable.clear()
    if recoverable:
        if len(recoverable) != 1:
            raise ValueError("The requested batch has ambiguous admission history.")
        batch_id = recoverable.pop()
        admissions = {}
        for member in members:
            records = [
                record
                for record in histories[member].values()
                if record.get("batch_id") == batch_id
                and record.get("request_hash") == digest
                and record.get("state") in {"pending", "accepted", "cancelled"}
                and record.get("batch_members", members) == members
            ]
            if len(records) != 1:
                raise ValueError(
                    "Retry the original active batch before starting another execution."
                )
            admissions[member] = records[0]["admission_id"]
        return admissions
    if any(
        states[str(experiment.id)].get("state") == "pending"
        or experiment.status
        in (
            StatusType.QUEUED.value,
            StatusType.RUNNING.value,
        )
        for experiment in experiments
    ):
        raise ActiveBatchRefusal(
            "Retry the original active batch before starting another execution."
        )
    batch_id = str(uuid.uuid4())
    admissions = {}
    for experiment in experiments:
        stage_submission(
            experiment,
            data,
            "rerun",
            authorized_workspace=workspace,
            batch_id=batch_id,
            batch_members=members,
            execution_key=execution_key,
            actor=actor,
            max_concurrent_rows=(
                data["max_concurrent_rows"]
                if data.get("max_concurrent_rows") is not None
                else (experiment.run_policy or {}).get("max_concurrency", 10)
            ),
        )
        admissions[str(experiment.id)] = state_of(experiment)["admission_id"]
    return admissions


def native_graph_plan(native, snapshot, *, workspace=None):
    """Pin the authorized graph closure and every node/output relationship.

    Topology serialization omits node definitions. Hash config, prompt and port
    schemas as well; private values never enter public run metadata. Runtime
    integration must validate this pin before each effect, not just allocation.
    """
    from django.core.exceptions import ValidationError
    from django.db.models import Q

    from agent_playground.models import GraphVersion, Node
    from agent_playground.models.prompt_template_node import PromptTemplateNode
    from agent_playground.services.engine import GraphAnalyzer
    from model_hub.models.choices import SourceChoices
    from model_hub.services.experiment_run_creation import _task_snapshot
    from model_hub.services.experiment_run_writes import RunWriteError, _digest
    from model_hub.services.native_run_binding import native_workspace

    dataset = snapshot.experiment.dataset
    scope = native_workspace(dataset, getattr(workspace, "pk", None))
    definitions, topologies, visiting = {}, {}, set()

    def fields(instance):
        return {
            field.attname: field.value_from_object(instance)
            for field in instance._meta.concrete_fields
            if field.name not in {"created_at", "updated_at", "position"}
        }

    def visit(version_id):
        key = str(version_id)
        if key in visiting:
            raise RunWriteError("native graph definition contains a recursive subgraph")
        if key in definitions:
            return
        if len(definitions) + len(visiting) >= 100:
            raise RunWriteError("native graph definition closure exceeds its bound")
        visiting.add(key)
        version = GraphVersion.no_workspace_objects.select_related("graph").get(
            pk=version_id, deleted=False
        )
        _task_snapshot(
            task_kind="graph",
            prompt_version=None,
            agent_version=version,
            organization_id=dataset.organization_id,
            workspace_id=scope.pk if scope else None,
            default_workspace=bool(scope and scope.is_default),
        )
        topology = GraphAnalyzer.analyze(version.id)
        if not topology.nodes or len(topology.nodes) > 1000:
            raise RunWriteError("native graph requires 1 to 1000 nodes per version")
        nodes = sorted(topology.nodes.values(), key=lambda node: str(node.id))
        prompts = list(
            PromptTemplateNode.no_workspace_objects.select_related("prompt_version")
            .filter(node_id__in=[node.id for node in nodes], deleted=False)
            .order_by("id")
        )
        for link in prompts:
            if link.prompt_version.deleted:
                raise RunWriteError(
                    "This agent has a step whose prompt was deleted. Save a new "
                    "version of the agent, which gives the step a prompt of its "
                    "own, and use that version."
                )
            if link.prompt_template_id != link.prompt_version.original_template_id:
                raise RunWriteError("native graph prompt definition is unavailable")
            _task_snapshot(
                task_kind="prompt",
                prompt_version=link.prompt_version,
                agent_version=None,
                organization_id=dataset.organization_id,
                workspace_id=scope.pk if scope else None,
                default_workspace=bool(scope and scope.is_default),
            )
        definition = {
            "version_id": key,
            "nodes": [fields(node) for node in nodes],
            "ports": [
                fields(port)
                for port in sorted(
                    topology.ports.values(), key=lambda port: str(port.id)
                )
            ],
            "edges": [
                fields(edge)
                for edge in sorted(topology.edges, key=lambda edge: str(edge.id))
            ],
            "templates": [
                fields(node.node_template) for node in nodes if node.node_template_id
            ],
            "prompts": [
                {"binding": fields(link), "version": fields(link.prompt_version)}
                for link in prompts
            ],
        }
        for node in nodes:
            if node.ref_graph_version_id:
                visit(node.ref_graph_version_id)
        definitions[key] = _digest(
            json.loads(json.dumps(definition, sort_keys=True, default=str))
        )
        topologies[key] = topology
        visiting.remove(key)

    visit(native.graph_version_id)
    topology = topologies[str(native.graph_version_id)]
    legacy_emitting = {
        str(node.id)
        for node in topology.nodes.values()
        if node.ref_graph_version_id
        or (
            node.node_template is not None
            and node.node_template.name in {"llm_prompt", "deterministic_text"}
        )
    }
    emitting = legacy_emitting or {
        str(node.id)
        for node in topology.nodes.values()
        if node.node_template is not None
        and node.node_template.name in {"http_request", "code_execution"}
    }
    columns = list(
        native.experiment_dataset.columns.filter(
            dataset_id=snapshot.snapshot_dataset_id,
            source=SourceChoices.EXPERIMENT.value,
            deleted=False,
        )
    )
    # Classic version updates retain prior output columns and their EDT links.
    # Exclude only proven older-version nodes in this tenant; unknown/foreign
    # identities still reach the strict checks below, as do current non-emitters.
    column_nodes = [str((column.metadata or {}).get("node_id")) for column in columns]
    node_scope = Q(graph_version__graph__workspace_id=scope.pk if scope else None)
    if scope and scope.is_default:
        node_scope |= Q(graph_version__graph__workspace__isnull=True)
    try:
        node_versions = {
            str(pk): str(version)
            for pk, version in Node.no_workspace_objects.filter(
                node_scope,
                pk__in=column_nodes,
                graph_version__graph__organization_id=dataset.organization_id,
            ).values_list("pk", "graph_version_id")
        }
    except (ValueError, TypeError, ValidationError) as error:
        raise RunWriteError(
            "native graph output columns have invalid node identities"
        ) from error
    columns = [
        column
        for column, node_id in zip(columns, column_nodes, strict=True)
        if node_versions.get(node_id, str(native.graph_version_id))
        == str(native.graph_version_id)
    ]
    mapping = {}
    for column in columns:
        node_id = str((column.metadata or {}).get("node_id"))
        if node_id not in emitting or node_id in mapping:
            raise RunWriteError(
                "native graph output columns do not have unique node identities"
            )
        mapping[node_id] = str(column.id)
    if not emitting or set(mapping) != emitting:
        raise RunWriteError("native graph output membership is incomplete")
    # Last emitting nodes on EVERY branch, never an arbitrary last column.
    adjacency = {
        str(key): {str(value) for value in values}
        for key, values in topology.adjacency.items()
    }
    terminals = []
    for node_id in sorted(emitting):
        pending, seen = list(adjacency.get(node_id, ())), set()
        while pending:
            child = pending.pop()
            if child not in seen:
                seen.add(child)
                pending.extend(adjacency.get(child, ()))
        if not (seen & emitting):
            terminals.append(mapping[node_id])
    if not terminals:
        raise RunWriteError("native graph has no terminal output columns")
    return {
        "graph_version_id": str(native.graph_version_id),
        "definition_hashes": dict(sorted(definitions.items())),
        "node_ids": sorted(str(value) for value in topology.nodes),
        "node_column_mapping": dict(sorted(mapping.items())),
        "output_columns": [
            {
                "id": str(column.id),
                "node_id": str(column.metadata["node_id"]),
                "name": column.name,
                "data_type": column.data_type,
            }
            for column in sorted(columns, key=lambda value: str(value.id))
        ],
        "terminal_column_ids": sorted(terminals),
    }


#: Why more than one trial is refused on the classic path.
ONE_TRIAL_REFUSAL = (
    "Trials must be 1 for this experiment: it has more than 10,000 rows, or an "
    "evaluation that is composite or gives labels without scores (such as Tone)."
)

#: Why such an evaluation can't score the stored answers of an HTTP endpoint.
HTTP_SCORED_WHEN_SENT = (
    "This experiment calls an HTTP endpoint. An evaluation that is composite or "
    "gives labels without scores (such as Tone) scores a row there only when it is "
    "sent. Create a new experiment with this evaluation."
)


def evaluators_without_version(experiment):
    """Ids of the live evaluators with no version a recorded run can score.

    Any evaluator that gives scores can be recorded, a built-in one by the
    definition it runs with. The results of the others are kept in the result
    cells only (recorded_evaluators.keeps_results_in_cells): an experiment that
    uses one runs on the classic path, its reruns as its first run.
    """
    from model_hub.models.evals_metric import UserEvalMetric
    from model_hub.services.recorded_evaluators import keeps_results_in_cells

    metric_ids = experiment.user_eval_template_ids.through.objects.filter(
        experimentstable_id=experiment.pk, userevalmetric__deleted=False
    ).values_list("userevalmetric_id", flat=True)
    return {
        str(metric.pk)
        for metric in UserEvalMetric.no_workspace_objects.filter(
            pk__in=list(metric_ids)
        ).select_related("template", "pinned_version")
        if keeps_results_in_cells(metric)
    }


#: Set in the snapshot's dataset_config while the result cells hold outputs or
#: scores that no recorded run has. The original results view reads the cells, so
#: it is then the one that shows everything: with_full_results
#: (serializers/experiments.py) reads this key for every screen. True, or the id of
#: the admission whose recorded runs replace them all when they have ended.
CELLS_NEWER_KEY = "_experiment_v2_cells_newer"


def records_runs(experiment):
    """Whether the experiment's snapshot was captured for recorded runs."""
    from model_hub.models.native_experiment_runs import NativeExperimentSnapshot

    return NativeExperimentSnapshot.objects.filter(experiment=experiment).exists()


def recorded_run_scores(experiment_id, metric_id):
    """Whether an unfinished recorded run holds this evaluator: it scores it."""
    from model_hub.models.native_experiment_runs import NativeRunBinding

    try:
        uuid.UUID(str(experiment_id))
    except ValueError:
        return False  # An evaluation's source may name no experiment.
    return (
        NativeRunBinding.objects.filter(
            snapshot__experiment_id=experiment_id,
            run__deleted=False,
            run__completed_at__isnull=True,
            run__evaluator_versions__contains=[{"metric_id": str(metric_id)}],
        )
        .exclude(run__status__in=("completed", "failed", "cancelled"))
        .exists()
    )


def mark_results_in_cells(experiment_id):
    """Call before starting work that writes the result cells and no recorded run.

    An experiment without a recorded snapshot has no runs to fall behind.
    """
    try:
        uuid.UUID(str(experiment_id))
    except ValueError:
        return  # An evaluation's source may name no experiment.
    with transaction.atomic():
        snapshot = _locked_recorded_snapshot(experiment_id)
        config = dict(snapshot.dataset_config or {}) if snapshot is not None else {}
        if snapshot is None or config.get(CELLS_NEWER_KEY) is True:
            return
        config[CELLS_NEWER_KEY] = True
        snapshot.dataset_config = config
        snapshot.save(update_fields=["dataset_config"])


def _locked_recorded_snapshot(experiment_id):
    """The locked snapshot of an experiment that records its runs, or None."""
    datasets = (
        ExperimentsTable.no_workspace_objects.filter(
            pk=experiment_id, native_snapshot_binding__isnull=False
        )
        .values_list("dataset_id", "snapshot_dataset_id")
        .first()
    )
    if datasets is None:
        return None
    # Source dataset before snapshot, as every admission locks them: the same
    # JSON holds the admission journal.
    Dataset.no_workspace_objects.select_for_update().get(pk=datasets[0])
    return Dataset.no_workspace_objects.select_for_update().get(pk=datasets[1])


def whole_run_ended(experiment_id):
    """Show the recorded runs again once a whole run has replaced every result.

    Called when the experiment's workflow ends. A run that was stopped, or never
    ended, replaced only a part: the cells then keep the newest results.
    """
    from model_hub.models.native_experiment_runs import NativeRunBinding

    if not ExperimentsTable.no_workspace_objects.filter(
        pk=experiment_id, snapshot_dataset__dataset_config__has_key=CELLS_NEWER_KEY
    ).exists():
        return
    with transaction.atomic():
        snapshot = _locked_recorded_snapshot(experiment_id)
        config = dict(snapshot.dataset_config or {}) if snapshot is not None else {}
        admission_id = config.get(CELLS_NEWER_KEY)
        if not isinstance(admission_id, str):
            return
        runs = list(
            NativeRunBinding.objects.filter(
                snapshot__experiment_id=experiment_id,
                execution_id=admission_id,
                run__deleted=False,
            ).values_list("run__status", "run__completed_at", "run__task_kind")
        )
        # An ended run has these when every planned row has ended. An HTTP run also
        # fails when an answer could not be recorded: only the cells have it then.
        if not runs or not all(
            completed_at is not None
            and (
                status in ("completed", "partial")
                or (status == "failed" and task_kind != "external")
            )
            for status, completed_at, task_kind in runs
        ):
            return
        del config[CELLS_NEWER_KEY]
        snapshot.dataset_config = config
        snapshot.save(update_fields=["dataset_config"])


def ensure_one_trial(experiment):
    """The classic path runs each row once: refuse more, never drop them."""
    if (experiment.run_policy or {}).get("trials", 1) > 1:
        raise ValueError(ONE_TRIAL_REFUSAL)


def _native_run_settings(experiment, workflow_args, *, eval_only=False):
    """Resolve requested and effective trials/concurrency/spend cap for native run binding."""
    policy = experiment.run_policy or {}
    concurrency = workflow_args.get("max_concurrent_rows", 10)
    spend_cap = experiment_spend_cap_usd(experiment)
    spend_cap_entry = (
        {SPEND_CAP_LIMIT_KEY: float(spend_cap)} if spend_cap is not None else {}
    )
    if eval_only:
        return None, {"trials": 1, "concurrency": concurrency, **spend_cap_entry}
    trials = policy.get("trials", 1)
    requested = {}
    if "trials" in policy:
        requested["trials"] = trials
    if "max_concurrency" in policy:
        requested["concurrency"] = concurrency
    # The run keeps how its trials are read: a later edit never changes it.
    reducer = {k: policy[k] for k in ("trial_reducer",) if k in policy}
    return ({**requested, **reducer} or None), {
        "trials": trials,
        "concurrency": concurrency,
        **reducer,
        **spend_cap_entry,
    }


def stage_native_graph_runs(
    experiment,
    execution_id,
    workflow_args,
    workspace,
    *,
    config_ids=None,
    subset_rows=None,
    carry_plan=None,
    carry_source=None,
    actor=None,
):
    """Bind authorized graph rows to the installed canonical execution recorder."""
    from model_hub.models.develop_dataset import Column
    from model_hub.models.experiments import ExperimentAgentConfig
    from model_hub.models.native_experiment_runs import (
        NativeExperimentSnapshot,
        NativeRunBinding,
    )
    from model_hub.services.experiment_run_writes import RunWriteError
    from model_hub.services.native_run_binding import bind_native_run, validate_snapshot

    snapshot = NativeExperimentSnapshot.objects.select_related(
        "dataset_version", "snapshot_dataset", "experiment__dataset"
    ).get(experiment=experiment)
    validate_snapshot(snapshot, experiment.dataset, experiment)
    agents = list(
        ExperimentAgentConfig.no_workspace_objects.select_related(
            "experiment_dataset", "graph_version"
        ).filter(
            experiment_dataset__experiment=experiment,
            experiment_dataset__deleted=False,
            deleted=False,
        )
    )
    if config_ids is not None:
        chosen = {str(value) for value in config_ids}
        agents = [agent for agent in agents if str(agent.id) in chosen]
        if not chosen or {str(agent.id) for agent in agents} != chosen:
            raise RunWriteError(
                "native graph selectors do not match live graph variants"
            )
    copied = {
        str(column.id): column
        for column in Column.no_workspace_objects.filter(
            dataset_id=snapshot.snapshot_dataset_id,
            id__in=snapshot.column_map.values(),
            deleted=False,
        )
    }
    if set(copied) != set(snapshot.column_map.values()):
        raise RunWriteError("native graph input columns are unavailable")
    columns = [
        {
            "source_id": old,
            "snapshot_id": new,
            "name": copied[new].name,
            "data_type": copied[new].data_type,
        }
        for old, new in sorted(snapshot.column_map.items())
    ]
    if len({column["name"] for column in columns}) != len(columns):
        raise RunWriteError("native graph input column names are ambiguous")
    contexts = {}
    for agent in agents:
        target_admission.ensure_agent_worker_admitted(
            experiment_id=str(experiment.id),
            dataset_id=str(snapshot.snapshot_dataset_id),
            experiment_agent_config_id=str(agent.id),
            graph_version_id=str(agent.graph_version_id),
            row_ids=(subset_rows or {}).get(str(agent.id)),
        )
        graph_plan = native_graph_plan(agent, snapshot, workspace=workspace)
        # The required singular FK is only an identity anchor. Actual graph
        # output and evaluator receipts must retain ALL terminal outputs.
        output = Column.no_workspace_objects.get(
            pk=graph_plan["terminal_column_ids"][0],
            dataset_id=snapshot.snapshot_dataset_id,
            deleted=False,
        )
        carried = carry_plan.for_config(agent.id) if carry_plan is not None else None
        carried = carried if carried is not None and carried.carry else None
        requested_settings, effective_settings = _native_run_settings(
            experiment, workflow_args
        )
        run = bind_native_run(
            dataset=experiment.dataset,
            experiment=experiment,
            variant=agent.experiment_dataset,
            execution_id=execution_id,
            output_column=output,
            created_by=actor or experiment.user,
            authorized_workspace=workspace,
            graph_plan=graph_plan,
            requested_settings=requested_settings,
            effective_settings=effective_settings,
            **(
                {"snapshot_row_ids": subset_rows[str(agent.id)]}
                if subset_rows is not None
                else {}
            ),
            **(
                {
                    "carried_snapshot_row_ids": [
                        entry.snapshot_row_id for entry in carried.carry
                    ]
                }
                if carried is not None
                else {}
            ),
        )
        if carried is not None:
            from model_hub.services import experiment_carry_over

            experiment_carry_over.write(
                run,
                NativeRunBinding.objects.select_related(
                    "snapshot__experiment__dataset", "variant"
                ).get(run=run),
                carried,
                source=carry_source,
            )
        contexts[str(agent.id)] = {
            "run_id": str(run.id),
            "execution_id": str(execution_id),
            "config_id": str(agent.id),
            "columns": columns,
            "execution_mode": "graph",
            "output_column_id": str(output.id),
        }
    return contexts


def _stage_native_prompt_runs(
    experiment,
    execution_id,
    workflow_args,
    workspace,
    *,
    config_ids=None,
    subset_rows=None,
    eval_only=False,
    evaluator_metric_ids=None,
    evaluator_rows=None,
    evaluation_sources=None,
    evaluator_version_ids=None,
    carry_plan=None,
    carry_source=None,
    actor=None,
):
    """Bind versioned prompt and evaluator-only work before any provider runs.

    All other cases keep their existing executor and are explicitly recorded as
    pending bridge slices. No historical run or read request is backfilled.
    """
    from model_hub.models.choices import SourceChoices
    from model_hub.models.develop_dataset import Column
    from model_hub.models.experiments import (
        ExperimentAgentConfig,
        ExperimentPromptConfig,
    )
    from model_hub.models.native_experiment_runs import (
        NativeExperimentSnapshot,
        NativeRunBinding,
    )
    from model_hub.services.experiment_run_writes import RunWriteError
    from model_hub.services.native_run_binding import (
        bind_native_run,
        rows_with_stored_output,
    )

    pending = []
    prompts = list(
        ExperimentPromptConfig.no_workspace_objects.select_related(
            "experiment_dataset",
        ).filter(
            experiment_dataset__experiment=experiment,
            experiment_dataset__deleted=False,
            deleted=False,
        )
    )
    # Selected graph receipts share the evaluator-only worker, never graph dispatch.
    agents = []
    if eval_only and evaluation_sources is not None:
        agents = list(
            ExperimentAgentConfig.no_workspace_objects.filter(
                id__in=evaluation_sources,
                experiment_dataset__experiment=experiment,
                experiment_dataset__deleted=False,
                deleted=False,
            )
        )
        prompts.extend(agents)
    if config_ids is not None:
        selected = {str(value) for value in config_ids}
        prompts = [prompt for prompt in prompts if str(prompt.id) in selected]
        if not selected or {str(prompt.id) for prompt in prompts} != selected:
            raise RunWriteError(
                "native append selectors do not match live prompt variants"
            )
    versioned = [p for p in prompts if p in agents or p.prompt_version_id]
    if len(versioned) != len(prompts):
        pending.append("unversioned prompt modes have no canonical execution binding")
    if not versioned:
        return {}, pending
    snapshot = NativeExperimentSnapshot.objects.filter(experiment=experiment).first()
    if snapshot is None:
        if config_ids is not None:
            return {}, [
                "historical append has no immutable snapshot identity; classic execution only"
            ]
        return {}, [
            "historical execution has no immutable snapshot identity; classic execution only"
        ]
    copied = {
        str(c.id): c
        for c in Column.no_workspace_objects.filter(
            dataset_id=snapshot.snapshot_dataset_id,
            id__in=snapshot.column_map.values(),
            deleted=False,
        )
    }
    if set(copied) != set(snapshot.column_map.values()):
        raise RunWriteError("native rendering columns are unavailable")
    # Names/types are part of provider input interpretation, not live Cell reads.
    # Persist their exact admission-time representation beside the run identity.
    columns = [
        {
            "source_id": old,
            "snapshot_id": new,
            "name": copied[new].name,
            "data_type": copied[new].data_type,
        }
        for old, new in sorted(snapshot.column_map.items())
    ]
    if evaluation_sources is not None and (
        not eval_only
        or set(evaluation_sources) != {str(prompt.id) for prompt in versioned}
        or any(not sources for sources in evaluation_sources.values())
    ):
        raise RunWriteError("selected evaluation targets do not match prompt variants")
    result = {}
    for prompt in versioned:
        if (
            eval_only
            and not NativeRunBinding.objects.filter(
                variant=prompt.experiment_dataset,
                run__deleted=False,
                run__completed_at__isnull=False,
                run__items__status__in=["completed", "failed", "skipped"],
            ).exists()
        ):
            pending.append(
                "historical eval-only output has no canonical receipt; classic execution only"
            )
            continue
        outputs = list(
            prompt.experiment_dataset.columns.filter(
                dataset_id=experiment.snapshot_dataset_id,
                deleted=False,
                source=SourceChoices.EXPERIMENT.value,
            )
        )
        if prompt in agents:
            anchors = set(
                NativeRunBinding.objects.filter(
                    run_id__in=evaluation_sources[str(prompt.id)],
                    variant=prompt.experiment_dataset,
                ).values_list("output_column_id", flat=True)
            )
            outputs = [output for output in outputs if output.pk in anchors]
        if len(outputs) != 1:
            raise RunWriteError("native scoring requires exactly one receipt anchor")
        # One selected parent is one scoring target, even on overlapping rows.
        selections = (evaluation_sources or {}).get(str(prompt.id)) or {None: None}
        for parent_id, sources in sorted(selections.items()):
            rows = (
                sorted(sources)
                if sources is not None
                else (subset_rows[str(prompt.id)] if subset_rows is not None else None)
            )
            if eval_only and sources is None:
                # A stopped run, or a fix tried on some rows, left the others
                # without an output: there is nothing of them to score.
                stored = rows_with_stored_output(
                    snapshot, prompt.experiment_dataset, outputs[0]
                )
                if rows is not None:
                    rows = [row for row in rows if row in stored]
                elif len(stored) != snapshot.examples.count():
                    rows = sorted(stored)
                if rows == [] and subset_rows is not None:
                    raise RunWriteError(
                        "None of the selected rows has an output to score. "
                        "Run them first."
                    )
                if rows == []:
                    pending.append("no stored output to score; classic execution only")
                    continue
            per_row = (evaluator_rows or {}).get(str(prompt.id))
            carried = (
                carry_plan.for_config(prompt.id) if carry_plan is not None else None
            )
            carried = carried if carried is not None and carried.carry else None
            requested_settings, effective_settings = _native_run_settings(
                experiment, workflow_args, eval_only=eval_only
            )
            run = bind_native_run(
                dataset=experiment.dataset,
                experiment=experiment,
                variant=prompt.experiment_dataset,
                execution_id=execution_id,
                output_column=outputs[0],
                created_by=actor or experiment.user,
                authorized_workspace=workspace,
                requested_settings=requested_settings,
                effective_settings=effective_settings,
                snapshot_row_ids=rows,
                eval_only=eval_only,
                evaluator_metric_ids=evaluator_metric_ids,
                evaluator_rows={row: per_row[row] for row in rows}
                if per_row is not None
                else None,
                parent_sources=sources,
                evaluator_version_ids=evaluator_version_ids,
                **(
                    {
                        "carried_snapshot_row_ids": [
                            entry.snapshot_row_id for entry in carried.carry
                        ]
                    }
                    if carried is not None
                    else {}
                ),
            )
            if carried is not None:
                from model_hub.services import experiment_carry_over

                experiment_carry_over.write(
                    run,
                    NativeRunBinding.objects.select_related(
                        "snapshot__experiment__dataset", "variant"
                    ).get(run=run),
                    carried,
                    source=carry_source,
                )
            context = {
                "run_id": str(run.id),
                "execution_id": run.metadata["native_identity"]["execution_id"],
                "config_id": str(prompt.id),
                "columns": columns,
                "execution_mode": "eval_only" if eval_only else "prompt",
                **({"task_kind": "graph"} if prompt in agents else {}),
                "output_column_id": str(outputs[0].id),
                **({"target_key": parent_id} if parent_id is not None else {}),
            }
            if evaluation_sources is not None:
                # Sealed dispatch marker; keep legacy base/bulk behavior.
                context["selected_stored_outputs"] = True
            result[parent_id or str(prompt.id)] = context
    return result, pending


@transaction.atomic
def _stage_http_evaluation_runs(
    experiment,
    execution_id,
    workspace,
    metric_ids,
    *,
    parent=None,
    parent_links=None,
    evaluator_version_ids=None,
    actor=None,
):
    """Bind stored HTTP outputs without preparing or resetting HTTP execution.

    ``parent``: the binding of one selected run; ``parent_links`` are the rows
    of it to score.
    """
    from model_hub.models.choices import SourceChoices
    from model_hub.models.develop_dataset import Column
    from model_hub.models.experiments import ExperimentDatasetTable
    from model_hub.models.native_experiment_runs import NativeExperimentSnapshot
    from model_hub.services.experiment_run_writes import RunWriteError
    from model_hub.services.http_experiment_source import _http_rows
    from model_hub.services.http_run_recording import bind_http_run
    from model_hub.services.native_run_binding import native_output_sources

    sources = list(
        ExperimentDatasetTable.no_workspace_objects.filter(
            experiment=experiment,
            deleted=False,
            legacy_prompt_config__target_type="http",
        )
    )
    if not sources:
        return {}
    snapshot = NativeExperimentSnapshot.objects.filter(experiment=experiment).first()
    if snapshot is None:
        raise RunWriteError("Stored HTTP evaluation requires a canonical snapshot")
    if parent is not None:
        sources = [source for source in sources if source.pk == parent.variant_id]
        links = parent_links
    else:
        links = _http_rows(snapshot)
    captured_version_ids = {
        getattr(link.version_item, "dataset_version_id", None) for link in links
    }
    if len(captured_version_ids) != 1 or None in captured_version_ids:
        raise RunWriteError("Stored HTTP evaluation requires canonical captured rows")
    generation = links[0].version_item.dataset_version
    copied = {
        str(column.pk): column
        for column in Column.no_workspace_objects.filter(
            dataset_id=snapshot.snapshot_dataset_id,
            pk__in=snapshot.column_map.values(),
            deleted=False,
        )
    }
    if set(copied) != set(snapshot.column_map.values()):
        raise RunWriteError("Stored evaluation input columns are unavailable")
    columns = [
        {
            "source_id": old,
            "snapshot_id": new,
            "name": copied[new].name,
            "data_type": copied[new].data_type,
        }
        for old, new in sorted(snapshot.column_map.items())
    ]
    contexts = {}
    for source in sources:
        outputs = list(
            source.columns.filter(
                dataset_id=snapshot.snapshot_dataset_id,
                deleted=False,
                source=SourceChoices.EXPERIMENT.value,
            )
        )
        if len(outputs) != 1:
            raise RunWriteError("Stored HTTP evaluation requires one output column")
        run = bind_http_run(
            experiment,
            source,
            snapshot,
            outputs[0],
            execution_id,
            {
                "http_authorization_workspace_id": str(workspace.pk)
                if workspace
                else None
            },
            evaluator_metric_ids=metric_ids,
            generation=generation,
            parent_sources=(
                native_output_sources(
                    snapshot,
                    source,
                    outputs[0],
                    links,
                    parent_runs={
                        str(link.snapshot_row_id): str(parent.run_id) for link in links
                    },
                )
                if parent is not None
                else None
            ),
            evaluator_version_ids=evaluator_version_ids,
            actor=actor,
        )
        target_key = str(parent.run_id) if parent is not None else str(source.pk)
        contexts[target_key] = {
            "run_id": str(run.pk),
            "execution_id": execution_id,
            "config_id": str(source.pk),
            "columns": columns,
            "execution_mode": "eval_only",
            "output_column_id": str(outputs[0].pk),
            "task_kind": "external",
            **(
                {"target_key": target_key, "selected_stored_outputs": True}
                if parent is not None
                else {}
            ),
        }
    return contexts


def stage_submission(
    experiment,
    data,
    operation,
    *,
    authorized_workspace=None,
    batch_id=None,
    batch_members=None,
    execution_key=None,
    subset_rows=None,
    native_eval_only=False,
    evaluator_metric_ids=None,
    evaluator_rows=None,
    evaluation_sources=None,
    http_plan=None,
    http_evaluation_parents=None,
    carry_plan=None,
    carry_source=None,
    actor=None,
    cells_only=False,
    **workflow_args,
):
    """Persist intent in the mutation transaction with the experiment locked.

    Prompt and agent runs are created by ``actor``, the person who asked for
    them and whose write access is checked. Without one (a new experiment, a
    schedule) that is the experiment's creator. ``cells_only`` says that the
    workflow also scores a variant that this admission does not record.
    """
    execution_key = validate_execution_key(execution_key)
    if execution_key is not None:
        previous = keyed_submission(experiment, data, operation, execution_key)
        if previous is not None:
            return previous
    ensure_native_idle(experiment)
    if operation in {"create", "append_variant", "update", "rerun", "subset"}:
        # Every voice row places a real call: refuse up front, naming the
        # shortfall, rather than fail rows partway.
        from model_hub.services.voice_experiment_source import (
            ensure_call_allowance,
            planned_call_count,
        )

        ensure_call_allowance(
            experiment, rows=planned_call_count(experiment, http_plan)
        )
    snapshot = Dataset.no_workspace_objects.select_for_update().get(
        id=experiment.snapshot_dataset_id
    )
    config = dict(snapshot.dataset_config or {})
    _remember_submission(config, config.get(STATE_KEY, {}))
    admission_id = str(uuid.uuid4())
    native_runs, native_pending = ({}, [])
    from model_hub.models.experiments import (
        ExperimentAgentConfig,
        ExperimentPromptConfig,
    )
    from model_hub.models.native_experiment_runs import NativeExperimentSnapshot

    prompt_ids = {
        str(value)
        for value in ExperimentPromptConfig.no_workspace_objects.filter(
            experiment_dataset__experiment=experiment,
            experiment_dataset__deleted=False,
            deleted=False,
        ).values_list("id", flat=True)
    }
    agent_ids = {
        str(value)
        for value in ExperimentAgentConfig.no_workspace_objects.filter(
            experiment_dataset__experiment=experiment,
            experiment_dataset__deleted=False,
            deleted=False,
        ).values_list("id", flat=True)
    }
    if subset_rows is not None:
        if set(subset_rows) - prompt_ids - agent_ids:
            raise ValueError("Native subset contains an unavailable configuration")
        selected_prompts, selected_agents = (
            sorted(set(subset_rows) & prompt_ids),
            sorted(set(subset_rows) & agent_ids),
        )
    elif operation in {"append_variant", "update"}:
        selected_prompts = workflow_args.get("rerun_prompt_config_ids", [])
        selected_agents = workflow_args.get("rerun_agent_config_ids", [])
    else:
        selected_prompts, selected_agents = None, None
    # A recorded run cannot hold every evaluator, and a part of the experiment is
    # not recorded beside newer results that only the cells hold: the same
    # admission then runs on the classic path. A whole run replaces them all.
    whole_run = operation in {"create", "rerun"}
    classic = (
        (whole_run or operation in {"append_variant", "update"})
        and not native_eval_only
        and (
            bool(evaluators_without_version(experiment))
            or (not whole_run and CELLS_NEWER_KEY in config)
        )
    )
    if classic:
        ensure_one_trial(experiment)
        if operation == "update" and run_is_going(experiment):
            # A classic run has no native binding for ensure_native_idle to see.
            raise ValueError(
                "This experiment is still running. Stop it, or wait for it to "
                "finish, then save again."
            )
        native_pending.append(
            "the experiment has results that only the cells hold; "
            "classic execution only"
        )
    elif operation in {"create", "append_variant", "update", "rerun", "subset"}:
        scoring_configs = (
            sorted(subset_rows)
            if native_eval_only and evaluation_sources is not None
            else selected_prompts
        )
        if scoring_configs != [] and not http_evaluation_parents:
            native_runs, native_pending = _stage_native_prompt_runs(
                experiment,
                admission_id,
                workflow_args,
                authorized_workspace,
                config_ids=scoring_configs,
                subset_rows=subset_rows,
                eval_only=native_eval_only,
                evaluator_metric_ids=evaluator_metric_ids,
                evaluator_rows=evaluator_rows,
                evaluation_sources=evaluation_sources,
                evaluator_version_ids=data.get("evaluator_version_ids"),
                carry_plan=carry_plan if operation == "create" else None,
                carry_source=carry_source,
                actor=actor,
            )
        if agent_ids and selected_agents != [] and not native_eval_only:
            if NativeExperimentSnapshot.objects.filter(experiment=experiment).exists():
                native_runs.update(
                    stage_native_graph_runs(
                        experiment,
                        admission_id,
                        workflow_args,
                        authorized_workspace,
                        config_ids=selected_agents,
                        subset_rows=subset_rows,
                        carry_plan=carry_plan if operation == "create" else None,
                        carry_source=carry_source,
                        actor=actor,
                    )
                )
            else:
                native_pending.append(
                    "historical graph has no immutable snapshot; classic graph execution retained"
                )
        if operation == "create" and any(
            "no immutable snapshot" in reason for reason in native_pending
        ):
            raise ValueError("Native identity was not recorded at snapshot creation")
        if native_runs:
            workflow_args = {**workflow_args, "native_runs": native_runs}
    if operation == "update" and not classic:
        eval_ids = workflow_args.get("rerun_eval_template_ids")
        if eval_ids:
            # Changed evaluators also run against unchanged native prompt outputs.
            # They get a fresh identity, but never schedule prompt generation.
            from model_hub.models.experiments import ExperimentPromptConfig

            remaining = [
                str(value)
                for value in ExperimentPromptConfig.no_workspace_objects.filter(
                    experiment_dataset__experiment=experiment,
                    experiment_dataset__deleted=False,
                    deleted=False,
                    prompt_version__isnull=False,
                ).values_list("id", flat=True)
                if str(value) not in native_runs
            ]
            if remaining:
                evaluations, pending = _stage_native_prompt_runs(
                    experiment,
                    admission_id,
                    workflow_args,
                    authorized_workspace,
                    config_ids=remaining,
                    eval_only=True,
                    evaluator_metric_ids=eval_ids,
                    actor=actor,
                )
                native_runs.update(evaluations)
                native_pending.extend(pending)
        if native_runs:
            workflow_args = {**workflow_args, "native_runs": native_runs}
    if native_eval_only and subset_rows is None:
        if (
            operation != "subset"
            or not workflow_args.get("eval_only")
            or http_plan is not None
            or workflow_args.get("prompt_config_ids")
            or workflow_args.get("agent_config_ids")
            or not evaluator_metric_ids
            or set(evaluator_metric_ids)
            != set(workflow_args.get("eval_template_ids", []))
        ):
            raise ValueError("Stored evaluation requires an evaluation-only dispatch")
        for parent, parent_links in http_evaluation_parents or [(None, None)]:
            native_runs.update(
                _stage_http_evaluation_runs(
                    experiment,
                    admission_id,
                    authorized_workspace,
                    evaluator_metric_ids,
                    parent=parent,
                    parent_links=parent_links,
                    evaluator_version_ids=data.get("evaluator_version_ids"),
                    actor=actor,
                )
            )
        workflow_args = {**workflow_args, "native_runs": native_runs}
    # Which prompts and agents this admission runs or scores, and which of them
    # it records: the rest write their results to the cells only.
    changed_evaluators = workflow_args.get("rerun_eval_template_ids")
    if whole_run or changed_evaluators:
        targets = prompt_ids | agent_ids
    else:
        targets = {*(selected_prompts or ()), *(selected_agents or ())}
    unrecorded = targets - {run["config_id"] for run in native_runs.values()}
    if changed_evaluators:
        # An edit scores stored HTTP answers in their cells; HTTP runs themselves
        # are bound after this admission (bind_http_submission).
        from model_hub.services.http_experiment_source import http_source_ids

        unrecorded |= set(http_source_ids(experiment))
    if classic or unrecorded or cells_only:
        if records_runs(experiment):
            config[CELLS_NEWER_KEY] = True
    elif whole_run and CELLS_NEWER_KEY in config:
        # Its runs hold all of the newest results only once they have all ended:
        # stopped or failed on the way, the cells still do.
        config[CELLS_NEWER_KEY] = admission_id
    plan = _execution_plan(
        experiment,
        admission_id,
        operation,
        execution_key,
        native_runs,
        authorized_workspace,
    )
    config[STATE_KEY] = {
        "admission_id": admission_id,
        **({"execution_key": execution_key} if execution_key is not None else {}),
        **plan,
        "request_hash": request_hash(data, operation),
        **({"batch_id": batch_id, "batch_members": batch_members} if batch_id else {}),
        "state": "pending",
        "workflow_args": workflow_args,
        **({"http_plan": deepcopy(http_plan)} if http_plan is not None else {}),
        "http_authorization_workspace_id": (
            str(authorized_workspace.pk) if authorized_workspace else None
        ),
        **({"native_bridge_pending": native_pending} if native_pending else {}),
    }
    _remember_submission(config, config[STATE_KEY])
    snapshot.dataset_config = config
    snapshot.save(update_fields=["dataset_config"])
    experiment.status = StatusType.QUEUED.value
    experiment.save(update_fields=["status"])
    return deepcopy(config[STATE_KEY])


class ExecutionKeyConflict(ValueError):
    """A caller key already names a different immutable execution request."""


class SubmissionCancelled(ExecutionKeyConflict):
    """Terminal stopped intent: never redispatch it or report ambiguous admission."""


def _locked_native_admission(experiment_id, contexts=None):
    """Caller holds atomic(): source -> experiment -> snapshot -> canonical runs.

    Contexts select one historical admission, never the latest run by guesswork.
    The request-side Stop may omit contexts to select its locked latest intent.
    """
    from model_hub.services.experiment_run_writes import RunWriteError

    candidate = ExperimentsTable.no_workspace_objects.get(
        id=experiment_id, deleted=False
    )
    Dataset.no_workspace_objects.select_for_update().get(
        id=candidate.dataset_id, deleted=False
    )
    experiment = ExperimentsTable.no_workspace_objects.select_for_update().get(
        id=experiment_id, dataset_id=candidate.dataset_id, deleted=False
    )
    if not experiment.snapshot_dataset_id:
        if contexts is not None:
            raise RunWriteError("native cancellation snapshot is unavailable")
        return experiment, None, {}
    snapshot = Dataset.no_workspace_objects.select_for_update().get(
        id=experiment.snapshot_dataset_id, deleted=False
    )
    admission_id = None
    if contexts is not None:
        ids = {
            context.get("plan_id") or context.get("execution_id")
            for context in contexts.values()
        }
        if not contexts or len(ids) != 1 or None in ids:
            raise RunWriteError("native cancellation requires one complete admission")
        admission_id = ids.pop()
    state = _submission_record(snapshot.dataset_config, admission_id)
    expected = state.get("workflow_args", {}).get("native_runs", {})
    if contexts is not None and (not expected or contexts != expected):
        raise RunWriteError(
            "native cancellation does not match the committed admission"
        )
    return experiment, snapshot, state


def _cancel_pending_locked(experiment, snapshot, state):
    """Revoke a never-acknowledged plan before releasing its reservation.

    The parent cannot dispatch before accepted commits under these same locks.
    A durable cancelled tombstone therefore fences even an unknown/lost start;
    no Temporal availability or eventually consistent visibility query is needed.
    """
    from model_hub.services.experiment_run_writes import RunWriteError
    from model_hub.services.native_run_recording import mark_native_run
    from model_hub.views.experiment_runner import _native_dispatch

    config = dict(snapshot.dataset_config or {})
    if config.get(STATE_KEY, {}).get("admission_id") != state.get("admission_id"):
        raise RunWriteError("cannot release a newer native admission")
    if state.get("state") != "pending":
        return None
    contexts = state.get("workflow_args", {}).get("native_runs", {})
    from model_hub.services.http_experiment_source import (
        cancel_pending_http_cells,
        http_source_ids,
    )

    http_ids = http_source_ids(experiment)
    if not contexts and not http_ids:
        return None  # Classic-only pending admissions retain their existing path.
    checked = [
        _native_dispatch(str(experiment.id), ctx, full_plan=True)
        for ctx in contexts.values()
    ]
    if any(
        run.status not in {"draft", "cancelled"}
        or run.items.exclude(metadata__carried=True).exists()
        for _, run, _ in checked
    ):
        raise RunWriteError("pending admission already has execution evidence")
    for dataset, run, _ in checked:
        if run.status == "draft":
            mark_native_run(dataset=dataset, run_id=run.id, status="cancelled")
    state.update(
        state="cancelled",
        cancelled_pending=True,
        cancellation_reason="stopped_before_acknowledgement",
    )
    _remember_submission(config, state)
    config[STATE_KEY] = deepcopy(state)
    snapshot.dataset_config = config
    snapshot.save(update_fields=["dataset_config"])
    experiment.status = StatusType.CANCELLED.value
    experiment.save(update_fields=["status"])
    if http_ids:
        cancel_pending_http_cells(experiment, state["admission_id"])
    return state


def cancel_pending_submission(experiment_id):
    """After request authorization, terminally Stop a pending native/HTTP admission.

    Waiting parents consume the tombstone and exit without cleanup. Preserve
    terminal receipts; settle claims left by older pending-enabled HTTP workers.
    """
    from tfc.routers import force_primary

    with force_primary(), transaction.atomic():
        experiment, snapshot, state = _locked_native_admission(experiment_id)
        if snapshot is None:
            return None
        if state.get("state") == "cancelled" and state.get("cancelled_pending"):
            return state
        return _cancel_pending_locked(experiment, snapshot, state)


def validate_execution_key(value):
    if value is not None and (
        not isinstance(value, str)
        or not 1 <= len(value) <= 128
        or any(ord(char) < 33 or ord(char) > 126 for char in value)
    ):
        raise ValueError(
            "Idempotency-Key must contain 1 to 128 visible ASCII characters."
        )
    return value


def keyed_submission(experiment, data, operation, execution_key):
    """Resolve an exact journal receipt after caller authorization/source lock.

    A historical accepted create must not redispatch the latest edit/subset.
    Omitted keys retain their original request matching behavior.
    """
    execution_key = validate_execution_key(execution_key)
    if execution_key is None:
        return None
    config = (
        Dataset.no_workspace_objects.select_for_update()
        .get(pk=experiment.snapshot_dataset_id, deleted=False)
        .dataset_config
        or {}
    )
    matches = [
        record
        for record in _admission_records(config).values()
        if record.get("execution_key") == execution_key
    ]
    if not matches:
        return None
    if (
        len(matches) != 1
        or matches[0].get("request_hash") != request_hash(data, operation)
        or matches[0].get("state") not in {"pending", "accepted", "cancelled"}
    ):
        raise ExecutionKeyConflict(
            "Idempotency-Key already names a different execution request."
        )
    if matches[0]["state"] == "cancelled":
        raise SubmissionCancelled(
            "Execution was stopped. Use a new Idempotency-Key for new work."
        )
    return matches[0]


def _target_for_binding(binding, run):
    """Exact selected cells are output_column_id x snapshot_row_ids.

    Row IDs and example IDs are index-aligned and sorted by snapshot row ID.
    They come from the canonical pinned run plan, never from live Cell state.
    """
    from model_hub.services.experiment_run_writes import RunWriteError, _planned
    from model_hub.services.native_run_binding import (
        carried_snapshot_row_ids,
        run_examples,
    )

    planned = _planned(run)
    trials = (binding.effective_settings or {}).get("trials", 1)
    links = sorted(
        (
            link
            for link in run_examples(binding, run)
            if (str(link.version_item.example_id), 1) in planned
        ),
        key=lambda link: str(link.snapshot_row_id),
    )
    expected_plan = {
        (str(link.version_item.example_id), trial)
        for link in links
        for trial in range(1, trials + 1)
    }
    if planned != expected_plan:
        raise RunWriteError("native plan does not match its snapshot examples")
    # Carried rows keep their place in the plan but are never dispatched.
    carried = carried_snapshot_row_ids(run)
    if carried - {str(link.snapshot_row_id) for link in links}:
        raise RunWriteError("native carried rows do not match the plan")
    links = [link for link in links if str(link.snapshot_row_id) not in carried]
    return {
        "config_id": str(binding.native_config_id),
        "variant_id": str(binding.variant_id),
        "output_column_id": str(binding.output_column_id),
        "run_id": str(run.id),
        "dataset_version_id": str(run.dataset_version_id),
        "task_kind": run.task_kind,
        "evaluator_versions": deepcopy(run.evaluator_versions),
        **(
            {"graph_plan": deepcopy(run.metadata["native_identity"]["graph_plan"])}
            if "graph_plan" in run.metadata.get("native_identity", {})
            else {}
        ),
        "execution_mode": run.metadata.get("native_identity", {}).get(
            "execution_mode", "prompt"
        ),
        "evaluation_sources": deepcopy(
            run.metadata.get("native_identity", {}).get("evaluation_sources", {})
        ),
        "evaluator_rows": deepcopy(
            run.metadata.get("native_identity", {}).get("evaluator_rows", {})
        ),
        "snapshot_row_ids": [str(link.snapshot_row_id) for link in links],
        "example_ids": [str(link.version_item.example_id) for link in links],
    }


def _binding_admission_id(binding, run):
    """Selected children keep distinct executions under one sealed admission."""
    from model_hub.services.experiment_run_writes import RunWriteError

    identity = (run.metadata or {}).get("native_identity", {})
    admission_id = identity.get("admission_id")
    if admission_id is None:
        return str(binding.execution_id)
    parent = identity.get("selected_parent_run_id")
    if (
        identity.get("execution_mode") != "eval_only"
        or not parent
        or {ref["run_id"] for ref in identity.get("evaluation_sources", {}).values()}
        != {parent}
        or binding.execution_id
        != uuid.uuid5(uuid.UUID(admission_id), f"native-evaluation:{parent}")
    ):
        raise RunWriteError("selected execution is outside its sealed admission")
    return admission_id


def _execution_plan(
    experiment, admission_id, operation, execution_key, contexts, workspace
):
    """One immutable plan format for whole and subset native dispatch.

    The plan (with every selected row) is persisted once in the admission
    journal. Dispatch contexts, which Temporal copies into every activity, carry
    only its identity (plan_id, plan_hash, row_count); workers re-read the
    persisted plan and validate it against the pinned run at entry.
    """
    from django.db.models import Q

    from model_hub.models.native_experiment_runs import NativeRunBinding
    from model_hub.services.experiment_run_writes import RunWriteError, _digest

    if not contexts:
        return {}
    by_run = {
        str(binding.run_id): binding
        for binding in NativeRunBinding.objects.select_related(
            "run", "snapshot"
        ).filter(
            Q(execution_id=admission_id)
            | Q(run__metadata__native_identity__admission_id=admission_id),
            snapshot__experiment=experiment,
        )
    }
    if len(by_run) != len(contexts) or set(by_run) != {
        context.get("run_id") for context in contexts.values()
    }:
        raise ValueError("Execution binding membership does not match admission.")
    bindings = {}
    for key, context in contexts.items():
        binding = by_run[context["run_id"]]
        if (
            _binding_admission_id(binding, binding.run) != admission_id
            or str(binding.native_config_id) != context.get("config_id")
            or str(binding.execution_id) != context.get("execution_id")
            or key != context.get("target_key", context.get("config_id"))
            or context.get("target_key")
            != binding.run.metadata["native_identity"].get("selected_parent_run_id")
        ):
            raise RunWriteError("native target does not match its admission")
        bindings[key] = binding
    scopes = {
        (binding.run.metadata or {})
        .get("native_identity", {})
        .get("authorization_workspace_id")
        for binding in bindings.values()
    }
    if len(scopes) != 1:
        raise RunWriteError("native authorization evidence is inconsistent")
    spend_cap = experiment_spend_cap_usd(experiment)
    plan = {
        "plan_id": admission_id,
        "execution_key": execution_key or admission_id,
        "operation": operation,
        "experiment_id": str(experiment.id),
        "source_dataset_id": str(experiment.dataset_id),
        "snapshot_dataset_id": str(experiment.snapshot_dataset_id),
        "organization_id": str(experiment.dataset.organization_id),
        "authorization_workspace_id": scopes.pop(),
        **({"spend_cap_usd": float(spend_cap)} if spend_cap is not None else {}),
        "targets": {
            key: _target_for_binding(binding, binding.run)
            for key, binding in sorted(bindings.items())
        },
    }
    digest = _digest(plan)
    for key, context in contexts.items():
        context.update(
            plan_id=admission_id,
            plan_hash=digest,
            row_count=len(plan["targets"][key]["snapshot_row_ids"]),
        )
        run = bindings[key].run
        run_metadata = dict(run.metadata or {})
        if spend_cap is not None:
            envelope = dict(run_metadata.get(_SPEND_CAP_RUN_KEY) or {})
            envelope["spend_cap_usd"] = float(spend_cap)
            run_metadata[_SPEND_CAP_RUN_KEY] = envelope
        run.metadata = {
            **run_metadata,
            "native_dispatch_hash": _digest(context),
            "execution_plan_id": admission_id,
            "execution_plan_hash": digest,
        }
        run.save(update_fields=["metadata", "updated_at"])
    return {"execution_plan": plan, "execution_plan_hash": digest}


def _run_costs(run):
    """The costs of the rows this run paid for. A row carried over from an earlier
    run keeps that run's cost, which must not use up this run's cap."""
    from model_hub.models.experiments import ExperimentRunItem

    # The receipt says so, not a key a dataset row can bring in its own metadata.
    # contains, not a key lookup: an item without the key must stay in the sum.
    carried = {_SPEND_CAP_RUN_KEY: {"claim_receipt": {"kind": "carried"}}}
    return (
        ExperimentRunItem.no_workspace_objects.filter(
            run=run, deleted=False, cost__isnull=False
        )
        .exclude(metadata__contains=carried)
        .values_list("cost", flat=True)
    )


def enforce_run_spend_cap(run, *, added_cost_usd=0, now=None):
    """Stop the run with typed reason ``spend_cap_reached`` once its cap is met.

    Caller holds the run lock (e.g. inside ``experiment_run_writes``).
    Returns the typed ``stop_reason`` dict when stopped, else ``None``.
    """
    from django.utils import timezone

    existing = run_stop_reason(run)
    if existing and existing.get("code") == SPEND_CAP_STOP_REASON_CODE:
        return existing
    if pinned_run_spend_cap_usd(run) is None:
        return None
    reason = check_or_stop_run_spend_cap(
        run,
        item_costs=_run_costs(run),
        added_cost_usd=added_cost_usd,
        now=now or timezone.now(),
    )
    if reason is None:
        return None
    run.save(update_fields=["status", "completed_at", "metadata", "updated_at"])
    if getattr(run, "experiment_id", None):
        ExperimentsTable.no_workspace_objects.filter(
            pk=run.experiment_id,
            status__in=(StatusType.QUEUED.value, StatusType.RUNNING.value),
        ).update(status=StatusType.CANCELLED.value)
    return reason


def assert_run_within_spend_cap(run, *, now=None):
    """Refuse new row claims when the run has reached its spend cap."""
    from django.utils import timezone

    existing = run_stop_reason(run)
    if existing and existing.get("code") == SPEND_CAP_STOP_REASON_CODE:
        _assert_spend_cap_pure(run)
    if pinned_run_spend_cap_usd(run) is None:
        return
    reason = check_or_stop_run_spend_cap(
        run,
        item_costs=_run_costs(run),
        now=now or timezone.now(),
    )
    if reason is not None:
        run.save(update_fields=["status", "completed_at", "metadata", "updated_at"])
        if getattr(run, "experiment_id", None):
            ExperimentsTable.no_workspace_objects.filter(
                pk=run.experiment_id,
                status__in=(StatusType.QUEUED.value, StatusType.RUNNING.value),
            ).update(status=StatusType.CANCELLED.value)
        raise SpendCapReached(
            cap_usd=reason["cap_usd"],
            spent_usd=reason["spent_usd"],
            run_id=getattr(run, "id", None),
            message=reason.get("message"),
        )


def validate_execution_plan(
    experiment, context, run, binding, *, row_id=None, full=False
):
    """Resolve exact history (never the latest cache); reject plan tampering.

    Every worker entry re-reads the persisted plan and checks its digest, scope,
    run binding and, for row entries, membership of that exact row. Setup and
    acknowledgement (full) also re-derive the target from the pinned canonical
    run so a forged plan cannot widen or move the expected items.
    """
    from model_hub.services.experiment_run_writes import RunWriteError, _digest

    metadata = run.metadata or {}
    if not context.get("plan_id") and not metadata.get("execution_plan_id"):
        return  # Already-admitted pre-plan executions keep their original contract.
    config = (
        Dataset.no_workspace_objects.filter(pk=experiment.snapshot_dataset_id)
        .values_list("dataset_config", flat=True)
        .first()
    )
    state = _peek_record(config, context.get("plan_id"))
    plan = state.get("execution_plan") or {}
    target_key = context.get("target_key", context.get("config_id"))
    target = (plan.get("targets") or {}).get(target_key) or {}
    rows = target.get("snapshot_row_ids")
    scope = {
        "experiment_id": str(experiment.id),
        "source_dataset_id": str(experiment.dataset_id),
        "snapshot_dataset_id": str(experiment.snapshot_dataset_id),
        "organization_id": str(experiment.dataset.organization_id),
        "authorization_workspace_id": metadata.get("native_identity", {}).get(
            "authorization_workspace_id"
        ),
    }
    if (
        not plan
        or not target
        or not isinstance(rows, list)
        or plan.get("plan_id") != _binding_admission_id(binding, run)
        or context.get("plan_id") != state.get("admission_id")
        or metadata.get("execution_plan_id") != context.get("plan_id")
        or any(plan.get(key) != value for key, value in scope.items())
        or state.get("execution_plan_hash") != _digest(plan)
        or context.get("plan_hash") != state.get("execution_plan_hash")
        or metadata.get("execution_plan_hash") != context.get("plan_hash")
        or context.get("row_count") != len(rows)
        or (state.get("workflow_args") or {}).get("native_runs", {}).get(target_key)
        != context
        or target.get("config_id") != str(binding.native_config_id)
        or context.get("execution_id") != str(binding.execution_id)
        or context.get("target_key")
        != metadata.get("native_identity", {}).get("selected_parent_run_id")
        or target.get("run_id") != str(run.id)
        or target.get("variant_id") != str(binding.variant_id)
        or target.get("output_column_id") != str(binding.output_column_id)
    ):
        raise RunWriteError(
            "native execution plan does not match committed identity and expected items"
        )
    if row_id is not None and str(row_id) not in set(rows):
        raise RunWriteError("native row is not in the admitted execution plan")
    if full and target != _target_for_binding(binding, run):
        raise RunWriteError(
            "native execution plan does not match committed identity and expected items"
        )


def _resolve_result_cells(native, cells):
    """Translate explicit Results selectors inside the authorized snapshot only.

    Classic row_id selectors remain snapshot IDs; never guess their namespace.
    The caller holds the source/experiment/snapshot locks and has validated scope.
    """
    from model_hub.models.native_experiment_runs import NativeRunBinding
    from model_hub.services.experiment_run_writes import _planned
    from model_hub.services.native_run_binding import (
        run_examples,
        validate_run_references,
    )

    run_ids = {str(cell["run_id"]) for cell in cells if "example_id" in cell}
    if not run_ids:
        return cells
    bindings = {
        str(binding.run_id): binding
        for binding in NativeRunBinding.objects.select_related("run").filter(
            snapshot=native,
            run_id__in=run_ids,
            run__deleted=False,
            run__experiment_id=native.experiment_id,
            variant__experiment_id=native.experiment_id,
            variant__deleted=False,
            output_column__dataset_id=native.snapshot_dataset_id,
            output_column__deleted=False,
        )
    }
    rows = {}
    for run_id, binding in bindings.items():
        validate_run_references(
            binding, binding.run, binding.run.experiment.dataset, retired_ok=True
        )
        rows[run_id] = {
            str(link.version_item.example_id): str(link.snapshot_row_id)
            for link in run_examples(binding, binding.run)
        }
    planned = {
        run_id: {example_id for example_id, _ in _planned(binding.run)}
        for run_id, binding in bindings.items()
    }
    resolved = []
    for cell in cells:
        if "example_id" not in cell:
            resolved.append(cell)
            continue
        run_id, example_id = str(cell["run_id"]), str(cell["example_id"])
        binding = bindings.get(run_id)
        if (
            binding is None
            or str(binding.output_column_id) != str(cell["column_id"])
            or example_id not in rows[run_id]
            or example_id not in planned[run_id]
        ):
            raise ValueError("Results cell not found in the bound experiment run.")
        resolved.append(
            {
                "column_id": cell["column_id"],
                "row_id": rows[run_id][example_id],
                "run_id": run_id,
            }
        )
    return resolved


def _selected_evaluation_cells(native, data):
    """Authorize named stored runs and seal their exact row/receipt selection."""
    from model_hub.models.native_experiment_runs import NativeRunBinding
    from model_hub.services.experiment_run_writes import _planned
    from model_hub.services.native_run_binding import (
        native_output_sources,
        snapshot_examples,
    )

    names = {str(value) for value in data.get("source_ids", [])}
    cells = list(data.get("cells", []))
    if not data.get("user_eval_metric_ids") or not (
        names or any("run_id" in cell for cell in cells)
    ):
        return data, None
    if data.get("failed_only") or (names and cells):
        raise ValueError("Select stored runs or explicit rows, without failed_only.")
    if cells and any(
        "run_id" not in cell or "example_id" not in cell for cell in cells
    ):
        raise ValueError("Every selected scoring cell must name its stored run.")
    run_ids = names or {str(cell["run_id"]) for cell in cells}
    bindings = {
        str(binding.run_id): binding
        for binding in NativeRunBinding.objects.select_related(
            "run", "variant", "output_column"
        ).filter(
            snapshot=native,
            run_id__in=run_ids,
            run__experiment_id=native.experiment_id,
            run__dataset_version_id=native.dataset_version_id,
            run__deleted=False,
            run__completed_at__isnull=False,
            variant__experiment_id=native.experiment_id,
            variant__deleted=False,
            output_column__dataset_id=native.snapshot_dataset_id,
            output_column__deleted=False,
        )
    }
    if set(bindings) != run_ids:
        raise ValueError("Selected stored run not found in this experiment.")
    if any(
        (binding.variant.legacy_prompt_config or {}).get("target_type") == "http"
        for binding in bindings.values()
    ):
        raise ValueError(
            "Selected HTTP stored-output scoring is not supported by this endpoint. "
            "Use Run evaluations for stored HTTP outputs instead."
        )
    for run_id, binding in bindings.items():
        plan = _planned(binding.run)
        if any(trial != 1 for _, trial in plan):
            raise ValueError("Selected stored scoring requires a single-trial run.")
        if names:
            cells.extend(
                {
                    "column_id": str(binding.output_column_id),
                    "run_id": run_id,
                    "example_id": example,
                }
                for example, _ in plan
            )
    if not cells:
        raise ValueError("Selected stored run has no rows to score.")
    resolved = _resolve_result_cells(native, cells)
    parents = {}
    for cell in resolved:
        column, row, run = map(str, (cell["column_id"], cell["row_id"], cell["run_id"]))
        parents.setdefault(column, {}).setdefault(run, {})[row] = run
    links = snapshot_examples(native)
    sources = {}
    for column, selected in sorted(parents.items()):
        sources[column] = {}
        for run_id, rows in sorted(selected.items()):
            binding = bindings[run_id]
            sources[column][run_id] = native_output_sources(
                native,
                binding.variant,
                binding.output_column,
                [link for link in links if str(link.snapshot_row_id) in rows],
                parent_runs=rows,
            )
    return {**data, "source_ids": [], "cells": cells}, sources


def _with_newest_outputs(experiment, native, data):
    """Name the newest stored outputs for an evaluation of the whole experiment.

    An agent's outputs are scored per recorded run, so an experiment that has
    agents names, for every variant and row, the newest run that produced it.
    ``data`` comes back unchanged when that is not the whole work: some row was
    never recorded, a row ran several times, or a base column is scored too.
    """
    from model_hub.models.experiments import (
        ExperimentAgentConfig,
        ExperimentDatasetTable,
        ExperimentRunItem,
    )
    from model_hub.models.native_experiment_runs import NativeRunBinding

    if (
        not data.get("user_eval_metric_ids")
        or data.get("source_ids")
        or data.get("cells")
        or data.get("failed_only")
        or experiment.column_id is not None
        or not ExperimentAgentConfig.no_workspace_objects.filter(
            experiment_dataset__experiment=experiment,
            experiment_dataset__deleted=False,
            deleted=False,
        ).exists()
    ):
        return data
    examples = {
        str(value)
        for value in native.examples.values_list("version_item__example_id", flat=True)
    }
    cells: list[dict[str, str]] = []
    for variant in ExperimentDatasetTable.no_workspace_objects.filter(
        experiment=experiment, deleted=False
    ).order_by("id"):
        missing = set(examples)
        for binding in (
            NativeRunBinding.objects.select_related("run")
            .filter(
                snapshot=native,
                variant=variant,
                run__task_kind__in=["prompt", "graph"],
                run__dataset_version_id=native.dataset_version_id,
                run__deleted=False,
                run__completed_at__isnull=False,
            )
            .order_by("-run__ordinal")
        ):
            identity = (binding.run.metadata or {}).get("native_identity", {})
            if identity.get("execution_mode") == "eval_only":
                continue  # It scored an output that another run produced.
            # A skipped agent row has no outputs to score (graph_outputs).
            scorable = ["completed", "failed"]
            if binding.run.task_kind == "prompt":
                scorable.append("skipped")
            stored = missing & {
                str(value)
                for value in ExperimentRunItem.no_workspace_objects.filter(
                    run_id=binding.run_id,
                    trial_number=1,
                    status__in=scorable,
                    deleted=False,
                ).values_list("example_id", flat=True)
            }
            if not stored:
                continue
            if (binding.effective_settings or {}).get("trials", 1) != 1:
                return data
            missing -= stored
            cells.extend(
                {
                    "column_id": str(binding.output_column_id),
                    "run_id": str(binding.run_id),
                    "example_id": example,
                }
                for example in sorted(stored)
            )
            if not missing:
                break
        if missing:
            return data
    return {**data, "cells": cells}


def stage_subset_submission(
    experiment, data, workspace, execution_key=None, actor=None
):
    """Resolve exact targets before reset under source/experiment/snapshot locks.

    Historical and base-only targets retain their existing executor.
    Native evaluator-only selections pin output receipts, rows and evaluator IDs.
    ``actor`` is the person who asked for the run (see stage_submission).
    """
    from model_hub.models.choices import CellStatus, SourceChoices
    from model_hub.models.develop_dataset import Cell, Column
    from model_hub.models.experiments import (
        ExperimentAgentConfig,
        ExperimentPromptConfig,
    )
    from model_hub.models.native_experiment_runs import NativeExperimentSnapshot
    from model_hub.services.dataset_failed_filters import rerun_failed_rows_for
    from model_hub.services.native_run_binding import (
        snapshot_examples,
        validate_snapshot,
    )

    native = (
        NativeExperimentSnapshot.objects.select_related(
            "dataset_version", "snapshot_dataset"
        )
        .filter(experiment=experiment)
        .first()
    )
    if native is None:
        return None
    validate_snapshot(native, experiment.dataset, experiment)
    snapshot = Dataset.no_workspace_objects.select_for_update().get(
        pk=experiment.snapshot_dataset_id, deleted=False
    )
    if data.get("user_eval_metric_ids") and (
        data.get("source_ids")
        or any("run_id" in cell for cell in data.get("cells", []))
    ):
        from model_hub.services.http_version_rescore import stage_http_version_rescore

        http_state = stage_http_version_rescore(
            experiment,
            data,
            workspace,
            execution_key,
            actor=actor,
        )
        if http_state is not None:
            return http_state
    # The newest results are, or will be, in the cells only: a part of them is
    # then rerun there too, never from the older recorded outputs.
    unrecorded = evaluators_without_version(experiment)
    cells_first = bool(unrecorded) or CELLS_NEWER_KEY in (snapshot.dataset_config or {})
    if not cells_first:
        data = _with_newest_outputs(experiment, native, data)
    data, selected_sources = _selected_evaluation_cells(native, data)
    if selected_sources is not None and unrecorded & {
        str(value) for value in data["user_eval_metric_ids"]
    }:
        raise ValueError(
            "This evaluation scores the whole experiment, not one stored run. "
            "Run it from the experiment's evaluations."
        )
    cells = _resolve_result_cells(native, data.get("cells", []))
    normalized = {
        "source_ids": sorted({str(value) for value in data.get("source_ids", [])}),
        "cells": [
            {"column_id": column, "row_id": row}
            for column, row in sorted(
                {(str(cell["column_id"]), str(cell["row_id"])) for cell in cells}
            )
        ],
        "user_eval_metric_ids": sorted(
            {str(value) for value in data.get("user_eval_metric_ids", [])}
        ),
        "failed_only": bool(data.get("failed_only", False)),
        "max_concurrent_rows": data.get("max_concurrent_rows", 10),
    }
    if data.get("evaluator_version_ids"):
        if selected_sources is None:
            raise ValueError("Version selections require selected stored outputs.")
        normalized["evaluator_version_ids"] = {
            str(key): str(value)
            for key, value in sorted(data["evaluator_version_ids"].items())
        }
    if selected_sources is not None:
        # A key cannot replay against another run, row or immutable receipt.
        normalized["evaluation_sources"] = selected_sources
    runs = data.get("source_runs") or {}
    cell_runs = {}
    for cell in cells:
        if "run_id" in cell:
            cell_runs.setdefault(
                (str(cell["column_id"]), str(cell["row_id"])), set()
            ).add(str(cell["run_id"]))
    # The runs whose own checks pick the failed rows are part of the request.
    if normalized["failed_only"] and runs:
        normalized["source_runs"] = {
            str(variant): sorted(map(str, ids)) for variant, ids in sorted(runs.items())
        }
    # A Results cell's run judges its row. Under a key, a Results cell and the
    # dataset cell it shows replay one admission; without a key, the runs are
    # part of the request, so another run's active request never replays.
    execution_key = validate_execution_key(execution_key)
    if normalized["failed_only"] and cell_runs and execution_key is None:
        normalized["cell_runs"] = sorted(
            [column, row, run]
            for (column, row), ids in cell_runs.items()
            for run in ids
        )
    digest = request_hash(normalized, "subset")
    history = _admission_records(snapshot.dataset_config)
    latest = (snapshot.dataset_config or {}).get(STATE_KEY, {})
    if execution_key is not None:
        matches = [
            record
            for record in history.values()
            if record.get("execution_key") == execution_key
        ]
        if matches:
            if len(matches) != 1 or matches[0].get("request_hash") != digest:
                raise ExecutionKeyConflict(
                    "Idempotency-Key already names a different execution request."
                )
            if matches[0].get("state") == "cancelled":
                raise SubmissionCancelled(
                    "Execution was stopped. Use a new Idempotency-Key for new work."
                )
            return matches[0]
    elif (
        latest.get("request_hash") == digest
        and latest.get("execution_plan", {}).get("operation") == "subset"
        and (
            latest.get("state") == "pending"
            or experiment.status in (StatusType.QUEUED.value, StatusType.RUNNING.value)
        )
    ):
        return latest
    columns = {
        str(column.id): column
        for column in Column.no_workspace_objects.filter(
            pk__in=[cell["column_id"] for cell in normalized["cells"]],
            dataset_id=snapshot.pk,
            deleted=False,
        )
    }
    if set(columns) != {cell["column_id"] for cell in normalized["cells"]}:
        raise ValueError("Columns not found in experiment snapshot.")
    all_metric_ids = {
        str(value)
        for value in experiment.user_eval_template_ids.through.objects.filter(
            experimentstable_id=experiment.pk
        ).values_list("userevalmetric_id", flat=True)
    }
    metrics = set(normalized["user_eval_metric_ids"])
    if metrics - all_metric_ids:
        raise ValueError("Evaluator selectors are outside this experiment.")
    from model_hub.services.http_experiment_source import http_source_ids

    if (
        metrics
        and not columns
        and not normalized["source_ids"]
        and not normalized["failed_only"]
        and http_source_ids(experiment)
    ):
        if run_is_going(experiment):
            raise ExecutionKeyConflict(ACTIVE_SUBSET_REFUSAL)
        if metrics & unrecorded:
            # A stored answer is scored in a recorded run, which can't hold it.
            raise ValueError(HTTP_SCORED_WHEN_SENT)
        return stage_submission(
            experiment,
            normalized,
            "subset",
            authorized_workspace=workspace,
            execution_key=execution_key,
            actor=actor,
            native_eval_only=True,
            evaluator_metric_ids=sorted(metrics),
            eval_only=True,
            eval_template_ids=sorted(metrics),
            dataset_id=str(snapshot.pk),
            edt_ids=http_source_ids(experiment),
            max_concurrent_rows=normalized["max_concurrent_rows"],
        )
    eval_sources = {
        SourceChoices.EXPERIMENT_EVALUATION.value,
        SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
    }
    source_kinds = {column.source for column in columns.values()}
    cell_evals = bool(columns) and source_kinds <= eval_sources
    if (
        source_kinds
        and source_kinds != {SourceChoices.EXPERIMENT.value}
        and not cell_evals
    ):
        return None  # Existing base/graph/mixed classic selector semantics stay intact.
    eval_only = bool(metrics) or cell_evals
    eval_columns = {}
    if cell_evals:
        for column in columns.values():
            left, marker, metric_id = (column.source_id or "").partition("-sourceid-")
            if (
                not marker
                or metric_id not in all_metric_ids
                or len(left) != 73
                or left[36] != "-"
            ):
                raise ValueError("Native evaluator column identity is invalid.")
            eval_columns[str(column.id)] = (left[:36], left[37:], metric_id)
            metrics.add(metric_id)
    if selected_sources is None and cells_first:
        ensure_native_idle(experiment)
        if not eval_only:
            ensure_one_trial(experiment)
        return None
    variants = set(normalized["source_ids"]) | {
        eval_columns[str(column.id)][0] if cell_evals else str(column.source_id)
        for column in columns.values()
    }
    all_prompts = ExperimentPromptConfig.no_workspace_objects.select_related(
        "experiment_dataset"
    ).filter(
        experiment_dataset__experiment=experiment,
        experiment_dataset__deleted=False,
        deleted=False,
    )
    prompts = list(
        all_prompts.filter(experiment_dataset_id__in=variants)
        if variants
        else all_prompts
    )
    all_agents = ExperimentAgentConfig.no_workspace_objects.select_related(
        "experiment_dataset"
    ).filter(
        experiment_dataset__experiment=experiment,
        experiment_dataset__deleted=False,
        deleted=False,
    )
    agents = (
        []
        if eval_only and selected_sources is None
        else list(
            all_agents.filter(experiment_dataset_id__in=variants)
            if variants
            else all_agents
        )
    )
    if variants and (
        {str(config.experiment_dataset_id) for config in prompts + agents} != variants
        or any(not prompt.prompt_version_id for prompt in prompts)
    ):
        return None
    if eval_only:
        from model_hub.models.native_experiment_runs import NativeRunBinding

        # Unproven historical outputs stay classic, never backfilled from Cells.
        prompts = [
            prompt
            for prompt in prompts
            if prompt.prompt_version_id
            and NativeRunBinding.objects.filter(
                variant=prompt.experiment_dataset,
                run__deleted=False,
                run__completed_at__isnull=False,
                run__items__status__in=["completed", "failed", "skipped"],
            ).exists()
        ]
    if not prompts and not agents:
        return None
    if latest.get("state") == "pending" or experiment.status in (
        StatusType.QUEUED.value,
        StatusType.RUNNING.value,
    ):
        raise ExecutionKeyConflict(ACTIVE_SUBSET_REFUSAL)
    ensure_native_idle(experiment)
    links = snapshot_examples(native)
    all_rows = {str(link.snapshot_row_id) for link in links}
    examples = {
        str(link.snapshot_row_id): str(link.version_item.example_id) for link in links
    }
    named = normalized.get("source_runs", {})
    if any(cell["row_id"] not in all_rows for cell in normalized["cells"]):
        raise ValueError("Rows not found in immutable experiment snapshot.")
    # Bulk evaluator retries also own classic base-column failures. Resolve
    # them before any reset, independently of the canonical per-variant rows.
    # The parent retains the classic union-of-failed-rows contract; native
    # children instead read their exact immutable target rows from the plan.
    base_rows = set()
    if normalized["user_eval_metric_ids"] and not columns and normalized["failed_only"]:
        base_columns = Column.no_workspace_objects.filter(
            dataset_id=snapshot.pk,
            deleted=False,
            source_id__in=metrics,
            source__in=[
                SourceChoices.EVALUATION.value,
                SourceChoices.EVALUATION_TAGS.value,
            ],
        ).values_list("id", flat=True)
        base_rows = {
            str(row)
            for row in Cell.no_workspace_objects.filter(
                dataset_id=snapshot.pk,
                column_id__in=base_columns,
                row_id__in=all_rows,
                deleted=False,
                status=CellStatus.ERROR.value,
            ).values_list("row_id", flat=True)
        }
    selected, evaluator_rows, resolved_columns = {}, {}, set()
    evaluation_sources = {}
    for prompt in prompts:
        outputs = list(
            prompt.experiment_dataset.columns.filter(
                dataset_id=snapshot.pk,
                deleted=False,
                source=SourceChoices.EXPERIMENT.value,
            )
        )
        if len(outputs) != 1:
            raise ValueError("Native prompt requires exactly one output column.")
        column = outputs[0]
        variant_id = str(prompt.experiment_dataset_id)
        if cell_evals:
            selected_cells = [
                cell
                for cell in normalized["cells"]
                if eval_columns[cell["column_id"]][0] == variant_id
            ]
            if any(
                eval_columns[cell["column_id"]][1] != str(column.id)
                for cell in selected_cells
            ):
                raise ValueError(
                    "Evaluator column does not belong to this native output."
                )
            if normalized["failed_only"]:
                failed = {
                    (str(c), str(r))
                    for c, r in Cell.no_workspace_objects.filter(
                        dataset_id=snapshot.pk,
                        column_id__in=[cell["column_id"] for cell in selected_cells],
                        row_id__in=[cell["row_id"] for cell in selected_cells],
                        deleted=False,
                        status=CellStatus.ERROR.value,
                    ).values_list("column_id", "row_id")
                }
                selected_cells = [
                    cell
                    for cell in selected_cells
                    if (cell["column_id"], cell["row_id"]) in failed
                ]
            per_row = {}
            for cell in selected_cells:
                per_row.setdefault(cell["row_id"], set()).add(
                    eval_columns[cell["column_id"]][2]
                )
            rows = set(per_row)
            resolved_columns.update(
                key for key, value in eval_columns.items() if value[0] == variant_id
            )
        else:
            resolved_columns.add(str(column.id))
            rows = (
                set(all_rows)
                if variant_id in normalized["source_ids"] or (eval_only and not columns)
                else {
                    cell["row_id"]
                    for cell in normalized["cells"]
                    if cell["column_id"] == str(column.id)
                }
            )
            if normalized["failed_only"]:
                if eval_only:
                    eval_ids = list(
                        Column.no_workspace_objects.filter(
                            dataset_id=snapshot.pk,
                            source__in=eval_sources,
                            deleted=False,
                            source_id__startswith=f"{variant_id}-{column.id}-sourceid-",
                        ).values_list("id", "source_id")
                    )
                    eval_ids = [
                        cid
                        for cid, source_id in eval_ids
                        if source_id.rsplit("-sourceid-", 1)[1] in metrics
                    ]
                    rows &= {
                        str(r)
                        for r in Cell.no_workspace_objects.filter(
                            dataset_id=snapshot.pk,
                            column_id__in=eval_ids,
                            row_id__in=rows,
                            deleted=False,
                            status=CellStatus.ERROR.value,
                        ).values_list("row_id", flat=True)
                    }
                else:
                    # As the Rerun menu counts failed rows: errored, or failed a
                    # check of the run the request named (else the newest run).
                    rows &= rerun_failed_rows_for(
                        native,
                        variant_id,
                        [column.id],
                        rows,
                        examples,
                        named.get(variant_id),
                        cell_runs,
                    )
            per_row = dict.fromkeys(rows, metrics)
        if rows:
            selected[str(prompt.id)] = sorted(rows)
            if eval_only:
                evaluator_rows[str(prompt.id)] = {
                    row: sorted(ids) for row, ids in per_row.items()
                }
                if selected_sources is not None:
                    evaluation_sources[str(prompt.id)] = selected_sources[
                        str(column.id)
                    ]
    for agent in agents:
        output_ids = {
            str(value)
            for value in agent.experiment_dataset.columns.filter(
                dataset_id=snapshot.pk,
                deleted=False,
                source=SourceChoices.EXPERIMENT.value,
            ).values_list("id", flat=True)
        }
        if not output_ids:
            raise ValueError("Native graph has no output columns")
        resolved_columns.update(output_ids)
        chosen_columns = (
            output_ids
            if str(agent.experiment_dataset_id) in normalized["source_ids"]
            else output_ids & set(columns)
        )
        rows = (
            set(all_rows)
            if str(agent.experiment_dataset_id) in normalized["source_ids"]
            else {
                cell["row_id"]
                for cell in normalized["cells"]
                if cell["column_id"] in output_ids
            }
        )
        if normalized["failed_only"]:
            variant_id = str(agent.experiment_dataset_id)
            rows &= rerun_failed_rows_for(
                native,
                variant_id,
                chosen_columns,
                rows,
                examples,
                named.get(variant_id),
                cell_runs,
            )
        if rows:
            selected[str(agent.id)] = sorted(rows)
            if eval_only:
                evaluator_rows[str(agent.id)] = {row: sorted(metrics) for row in rows}
                evaluation_sources[str(agent.id)] = {
                    parent: refs
                    for column in chosen_columns
                    for parent, refs in selected_sources[column].items()
                }
    if set(columns) - resolved_columns:
        if eval_only:
            return None
        raise ValueError("Selected output columns do not belong to native variants.")
    if not selected:
        if base_rows:
            # No native work is covered. Let the unchanged classic bulk path
            # reset and schedule the base failures rather than returning 400.
            return None
        raise ValueError("No rows match the requested subset.")
    # An evaluation of every variant also scores those selected no run for here;
    # the workflow writes these scores to the cells.
    scored_in_cells = (
        eval_only
        and selected_sources is None
        and not variants
        and any(
            str(pk) not in selected
            for configs in (all_prompts, all_agents)
            for pk in configs.values_list("id", flat=True)
        )
    )
    state = stage_submission(
        experiment,
        normalized,
        "subset",
        authorized_workspace=workspace,
        execution_key=execution_key,
        actor=actor,
        cells_only=scored_in_cells,
        subset_rows=selected,
        native_eval_only=eval_only,
        evaluator_metric_ids=sorted(metrics) if eval_only else None,
        evaluator_rows=evaluator_rows if eval_only else None,
        evaluation_sources=evaluation_sources if selected_sources is not None else None,
        dataset_id=str(snapshot.pk),
        prompt_config_ids=[]
        if eval_only
        else sorted(set(selected) & {str(config.id) for config in prompts}),
        agent_config_ids=[]
        if eval_only
        else sorted(set(selected) & {str(config.id) for config in agents}),
        row_ids=sorted(base_rows | {row for rows in selected.values() for row in rows})
        if eval_only
        else [],
        failed_only=False,
        eval_only=eval_only,
        edt_ids=sorted(variants) if eval_only else [],
        eval_template_ids=sorted(metrics if eval_only else all_metric_ids),
        max_concurrent_rows=normalized["max_concurrent_rows"],
    )
    if {
        context["config_id"]
        for context in state.get("workflow_args", {}).get("native_runs", {}).values()
    } != set(selected):
        raise ValueError(
            "Native subset binding did not cover the selected configurations."
        )
    return state


def native_admission_ready(experiment_id, contexts):
    """Read the exact committed acknowledgement; never admit from the worker.

    A live workflow may precede its HTTP start acknowledgement indefinitely.
    Pending is a durable wait state, not a failed execution/setup attempt.
    """
    from model_hub.services.experiment_run_writes import RunWriteError
    from model_hub.views.experiment_runner import _native_dispatch
    from tfc.routers import force_primary

    with force_primary(), transaction.atomic():
        candidate = ExperimentsTable.no_workspace_objects.get(
            id=experiment_id, deleted=False
        )
        Dataset.no_workspace_objects.select_for_update().get(
            id=candidate.dataset_id, deleted=False
        )
        experiment = ExperimentsTable.no_workspace_objects.select_for_update().get(
            id=experiment_id,
            dataset_id=candidate.dataset_id,
            deleted=False,
        )
        snapshot = Dataset.no_workspace_objects.select_for_update().get(
            id=experiment.snapshot_dataset_id,
            deleted=False,
        )
        execution_ids = (
            {
                context.get("plan_id") or context.get("execution_id")
                for context in contexts.values()
            }
            if contexts
            else set()
        )
        if len(execution_ids) != 1 or None in execution_ids:
            raise RunWriteError("native execution identity is missing or inconsistent")
        state = _submission_record(snapshot.dataset_config, execution_ids.pop())
        expected = state.get("workflow_args", {}).get("native_runs", {})
        if contexts and contexts == expected and state.get("state") == "cancelled":
            raise SubmissionCancelled(
                "Native admission was stopped before acknowledgement."
            )
        if (
            not contexts
            or contexts != expected
            or state.get("state") not in {"pending", "accepted"}
        ):
            raise RunWriteError(
                "native execution does not match the committed admission"
            )
        ready = state["state"] == "accepted"
        if ready and not state.get("workflow_id"):
            raise RunWriteError("native admission has no confirmed workflow")
        for target_key, context in contexts.items():
            _, run, binding = _native_dispatch(experiment_id, context, full_plan=True)
            if (
                _binding_admission_id(binding, run) != state.get("admission_id")
                or str(binding.native_config_id) != context.get("config_id")
                or target_key != context.get("target_key", context.get("config_id"))
            ):
                raise RunWriteError("native admission identity is inconsistent")
            if (not ready and run.status != "draft") or (
                ready and run.status in {"draft", "cancelled"}
            ):
                raise RunWriteError(
                    "native execution is not available for this admission"
                )
        return ready


def admit_submission(experiment_id, admission_id=None):
    """Serialize retries while retaining committed intent after ambiguous RPCs."""
    from tfc.temporal.experiments import (
        start_experiment_v2_workflow,
        start_rerun_cells_v2_workflow,
    )

    with transaction.atomic():
        # Native writes lock source dataset before experiment/run. Keep that
        # ordering across request admission and worker acknowledgement.
        candidate = ExperimentsTable.no_workspace_objects.get(id=experiment_id)
        Dataset.no_workspace_objects.select_for_update().get(id=candidate.dataset_id)
        experiment = ExperimentsTable.no_workspace_objects.select_for_update().get(
            id=experiment_id
        )
        snapshot = Dataset.no_workspace_objects.select_for_update().get(
            id=experiment.snapshot_dataset_id
        )
        config = dict(snapshot.dataset_config or {})
        state = _submission_record(config, admission_id)
        if state.get("state") == "cancelled":
            raise SubmissionCancelled(
                "Execution was stopped; submit a new execution request."
            )
        if state.get("state") == "accepted":
            return state
        if not state.get("admission_id"):
            raise ValueError("Submission intent is missing.")
        if config.get(STATE_KEY, {}).get("admission_id") != state["admission_id"]:
            raise ValueError("Pending admission is no longer the active intent.")
        # TX1-B: the staged selectors decide which agent targets would run.
        args = state["workflow_args"]
        subset = state.get("execution_plan", {}).get("operation") == "subset"
        # A prompt-only subset executes no agent: name its prompts so another
        # variant's stored agent target is not admitted (or refused) for it.
        if state.get("http_plan"):
            from model_hub.services.http_experiment_source import (
                ensure_http_mutation_admitted,
            )

            ensure_http_mutation_admitted(str(experiment.id), state["admission_id"])
        else:
            target_admission.ensure_v2_run_admitted(
                str(experiment.id),
                rerun_prompt_config_ids=args.get("rerun_prompt_config_ids")
                or (args.get("prompt_config_ids") if subset else None),
                rerun_agent_config_ids=args.get("rerun_agent_config_ids"),
                rerun_eval_template_ids=args.get("rerun_eval_template_ids")
                or (
                    args.get("eval_template_ids")
                    if subset and args.get("eval_only")
                    else None
                ),
                column_changed=args.get("column_changed", False),
            )
        starter = (
            start_rerun_cells_v2_workflow if subset else start_experiment_v2_workflow
        )
        workflow_id = starter(
            experiment_id=str(experiment.id),
            admission_id=state["admission_id"],
            **state["workflow_args"],
        )
        if not workflow_id:
            raise ValueError("Execution admission was not confirmed.")
        from model_hub.services.http_run_recording import (
            canonical_http_write,
            queue_http_runs,
        )

        with canonical_http_write(
            experiment.pk, state["admission_id"], operation="queue"
        ):
            queue_http_runs(experiment, state["admission_id"])
        # The native parent waits durably on this committed acknowledgement.
        # Only the request-side admission path may queue a draft execution.
        native_runs = state["workflow_args"].get("native_runs", {})
        if native_runs:
            from model_hub.models.evals_metric import UserEvalMetric
            from model_hub.models.native_experiment_runs import NativeRunBinding
            from model_hub.services.native_run_recording import (
                finish_carried_run,
                mark_native_run,
            )

            metric_ids = set()
            for context in native_runs.values():
                mark_native_run(
                    dataset=experiment.dataset,
                    run_id=context["run_id"],
                    status="queued",
                )
                if context.get("row_count") == 0:
                    # Every row was carried: no row is dispatched, so nothing
                    # would ever seal this run but this.
                    finish_carried_run(
                        dataset=experiment.dataset, run_id=context["run_id"]
                    )
                run = NativeRunBinding.objects.get(run_id=context["run_id"]).run
                metric_ids.update(pin["metric_id"] for pin in run.evaluator_versions)
            # Start the selected evaluators exactly once at acknowledgement, not
            # in every row constructor (which could undo a later explicit Stop).
            UserEvalMetric.no_workspace_objects.filter(
                pk__in=metric_ids, deleted=False
            ).update(status=StatusType.RUNNING.value)

        state.update(state="accepted", workflow_id=workflow_id)
        _remember_submission(config, state)
        config[STATE_KEY] = state
        snapshot.dataset_config = config
        snapshot.save(update_fields=["dataset_config"])
        return state


def submit_transaction(method):
    """Commit mutation and intent together, then report confirmed admission."""

    @wraps(method)
    def wrapped(*args, **kwargs):
        if transaction.get_connection().settings_dict.get("ATOMIC_REQUESTS"):
            return Response(
                {
                    "status": False,
                    "detail": "Experiment submission requires autocommit.",
                },
                status=503,
            )
        with transaction.atomic():
            result = method(*args, **kwargs)
            if not isinstance(result, Submission):
                if result.status_code >= 400:
                    transaction.set_rollback(True)
                return result
        if result.start is not None:
            result.start(result.response)
            return result.response
        try:
            if result.admission_id is None:
                admitted = admit_submission(result.experiment_id)
            else:
                admitted = admit_submission(result.experiment_id, result.admission_id)
        except SubmissionCancelled as error:
            return Response(
                {
                    "status": False,
                    "code": "experiment_admission_cancelled",
                    "detail": str(error),
                },
                status=409,
            )
        except target_admission.AgentTargetNotQualified as error:
            # A policy refusal is a 403, never an unconfirmed admission.
            return target_admission.refusal_response(error)
        except Exception as error:  # noqa: BLE001 - admission is confirmed later; logged, never fails the submit
            logger.warning(
                "Experiment admission unconfirmed",
                experiment_id=result.experiment_id,
                error_type=type(error).__name__,
            )
            return Response(
                {
                    "status": False,
                    "code": "experiment_admission_unconfirmed",
                    "detail": (
                        "Configuration saved, but execution admission is unconfirmed. "
                        "Retry the same submission; do not create another experiment. "
                        f"experiment_id={result.experiment_id}"
                    ),
                },
                status=503,
            )
        # The answer was built before the start: name the confirmed workflow.
        body = (result.response.data or {}).get("result")
        started_id = admitted.get("workflow_id") if isinstance(admitted, dict) else None
        if started_id and isinstance(body, dict) and "workflow_id" in body:
            body.update(run_id=started_id, workflow_id=started_id)
        return result.response

    return wrapped
