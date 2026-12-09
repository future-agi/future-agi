"""Carry unchanged rows over from an earlier experiment instead of running them.

``plan`` is a read-only matcher. ``write`` copies the earlier results of the
rows the plan carried into a new run, inside the transaction that admits that
run, through the same claim / record writers every executed item uses.

A row is carried for a variant only when all of these hold against the source:

* the same example (``DatasetVersionItem.example_id``) with the same, non-empty
  ``content_hash``;
* the same variant configuration (``native_config_hash``, the one definition in
  ``native_run_binding``) and the same prompt version;
* the same run policy (error policy and per-row limits), which shapes a row's
  result and is recorded on the source run as ``policy_hash``;
* the same evaluators at the same versions (matched by template and version,
  never by name or order);
* the source item is a usable result: completed, no error, in a completed or
  partial run that recorded a per-row binding;
* source and target belong to the same dataset (so the same organization and
  workspace) and both runs use one trial.

Anything else runs. A failed or skipped source row is re-run, never carried.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from uuid import NAMESPACE_URL, uuid5

from django.db import connection, transaction

from model_hub.models.choices import CellStatus, SourceChoices
from model_hub.models.develop_dataset import Cell, Column
from model_hub.models.experiments import (
    ExperimentAgentConfig,
    ExperimentPromptConfig,
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeExperimentSnapshot,
    NativeRunBinding,
)
from model_hub.services.experiment_run_writes import (
    _RUN_KEY,
    RunWriteError,
    claim_run_item,
    record_run_item_result,
)

COPY_BATCH = 1000

REASON_CONFIG = "the prompt or model settings changed"
REASON_EVALUATORS = "the evaluators or their versions changed"
REASON_NO_SOURCE = "the earlier experiment has no completed result for this variant"
REASON_CLASSIC = (
    "this variant uses an unversioned prompt, which records no per-row "
    "results, so every row runs"
)
REASON_NO_ROWS = "no row is unchanged"
REASON_POLICY = "the experiment's error policy or limits changed"
REASON_TRIALS = "the earlier run used a different number of trials"


class CarryRefused(ValueError):
    """The source cannot be carried from at all; the message is shown as is."""


@dataclass(frozen=True)
class CarryEntry:
    snapshot_row_id: str
    example_id: str
    source_item_id: str
    source_run_id: str


@dataclass
class VariantPlan:
    config_id: str
    variant_id: str
    carry: list = field(default_factory=list)
    run: list = field(default_factory=list)
    reason: str | None = None
    source_run_id: str | None = None

    def summary(self):
        return {
            "variant_id": self.variant_id,
            "carried": len(self.carry),
            "to_run": len(self.run),
            "reason": self.reason,
        }


@dataclass
class CarryPlan:
    source_experiment_id: str
    variants: dict = field(default_factory=dict)

    @property
    def carried(self):
        return sum(len(v.carry) for v in self.variants.values())

    @property
    def to_run(self):
        return sum(len(v.run) for v in self.variants.values())

    def for_config(self, config_id):
        return self.variants.get(str(config_id))

    def summary(self):
        return {
            "carried": self.carried,
            "to_run": self.to_run,
            "variants": [v.summary() for v in self.variants.values()],
        }


def variant_key(identity):
    """Identity of a variant's configuration: never its name or position."""
    if "graph_version_id" in identity:
        return ("graph", str(identity["graph_id"]), str(identity["graph_version_id"]))
    return (
        "prompt",
        str(identity["prompt_version_id"]),
        str(identity["native_config_hash"]),
    )


def _pin_key(pin):
    return (str(pin["template_id"]), str(pin["evaluator_version_id"]))


def _pin_pairs(source_pins, target_pins):
    """{source metric id: target metric id}, or None when the sets differ."""
    source_keys = Counter(_pin_key(p) for p in source_pins)
    target_keys = Counter(_pin_key(p) for p in target_pins)
    if source_keys != target_keys or any(n > 1 for n in source_keys.values()):
        return None
    by_key = {_pin_key(p): str(p["metric_id"]) for p in target_pins}
    return {str(p["metric_id"]): by_key[_pin_key(p)] for p in source_pins}


def _lock_source_runs(run_ids):
    if run_ids and connection.in_atomic_block:
        list(
            ExperimentRun.no_workspace_objects.select_for_update(of=("self",))
            .filter(id__in=run_ids)
            .values_list("id", flat=True)
        )


def _source_runs(source_snapshot):
    """The latest completed prompt or graph run of each configuration of the source."""
    bindings = (
        NativeRunBinding.objects.select_related("run")
        .filter(
            snapshot=source_snapshot,
            run__deleted=False,
            run__task_kind__in=["prompt", "graph"],
            run__status__in=["completed", "partial"],
            run__completed_at__isnull=False,
        )
        .order_by("-run__completed_at", "-run__created_at")
    )
    bindings = list(bindings)
    from agent_playground.models.graph_version import GraphVersion

    graph_of = dict(
        GraphVersion.no_workspace_objects.filter(
            id__in=[b.run.agent_version_id for b in bindings if b.run.agent_version_id]
        ).values_list("id", "graph_id")
    )
    latest = {}
    for binding in bindings:
        identity = (binding.run.metadata or {}).get("native_identity", {})
        if identity.get("execution_mode") == "eval_only" or identity.get(
            "selected_parent_run_id"
        ):
            continue
        if not identity.get("native_config_hash"):
            continue
        if binding.run.task_kind == "graph":
            if identity.get("execution_mode") != "graph":
                continue
            key = variant_key(
                {
                    "graph_id": graph_of.get(binding.run.agent_version_id),
                    "graph_version_id": binding.run.agent_version_id,
                }
            )
        else:
            key = variant_key(
                {
                    "prompt_version_id": binding.run.prompt_version_id,
                    "native_config_hash": identity["native_config_hash"],
                }
            )
        latest.setdefault(key, (binding, identity))
    return latest


def _target_pins(target, workspace):
    """The pins create would write for the target's live evaluators."""
    from model_hub.models.evals_metric import UserEvalMetric
    from model_hub.services.native_run_binding import (
        native_evaluator_version,
        native_workspace,
    )

    dataset = target.dataset
    scope = native_workspace(dataset, getattr(workspace, "pk", None), actor=target.user)
    members = target.user_eval_template_ids.through.objects.filter(
        experimentstable_id=target.pk, userevalmetric__deleted=False
    ).values_list("userevalmetric_id", flat=True)
    metrics = UserEvalMetric.no_workspace_objects.filter(id__in=list(members))
    pins = []
    for metric in metrics:
        version = native_evaluator_version(metric, dataset, scope.pk if scope else None)
        pins.append(
            {
                "metric_id": str(metric.id),
                "template_id": str(metric.template_id),
                "evaluator_version_id": str(version.id),
            }
        )
    return pins


def plan(source, target, *, workspace=None):
    """Which target rows keep the source's result. Reads only (locks sources)."""
    from model_hub.services.native_run_binding import (
        _digest,
        native_config_hash,
        snapshot_examples,
    )

    if source.deleted or str(source.id) == str(target.id):
        raise CarryRefused("The experiment to carry results from was not found.")
    if str(source.dataset_id) != str(target.dataset_id):
        raise CarryRefused(
            "Results can only be carried over from an experiment on the same dataset."
        )
    source_snapshot = NativeExperimentSnapshot.objects.filter(experiment=source).first()
    target_snapshot = NativeExperimentSnapshot.objects.filter(experiment=target).first()
    if source_snapshot is None or target_snapshot is None:
        raise CarryRefused(
            "This experiment was run before results were recorded per row; "
            "run every row."
        )
    if source_snapshot.dataset_version_id == target_snapshot.dataset_version_id:
        raise CarryRefused(
            "The dataset has not changed since that experiment, so there is "
            "nothing to carry over."
        )
    sources = _source_runs(source_snapshot)
    if not sources:
        raise CarryRefused(
            "That experiment has no completed per-row results to carry over; "
            "run every row."
        )
    _lock_source_runs([binding.run_id for binding, _ in sources.values()])

    target_links = snapshot_examples(target_snapshot)
    target_pins = _target_pins(target, workspace)
    target_policy_hash = _digest(target.run_policy or {})
    source_hash_cache = {}
    carry_plan = CarryPlan(source_experiment_id=str(source.id))

    prompts = list(
        ExperimentPromptConfig.no_workspace_objects.select_related(
            "experiment_dataset"
        ).filter(
            experiment_dataset__experiment=target,
            experiment_dataset__deleted=False,
            deleted=False,
        )
    )
    agents = ExperimentAgentConfig.no_workspace_objects.filter(
        experiment_dataset__experiment=target,
        experiment_dataset__deleted=False,
        deleted=False,
    )
    configs = [(agent, False) for agent in agents] + [(p, True) for p in prompts]
    for config, is_prompt in configs:
        variant = VariantPlan(
            config_id=str(config.id),
            variant_id=str(config.experiment_dataset_id),
            run=[str(link.snapshot_row_id) for link in target_links],
        )
        carry_plan.variants[str(config.id)] = variant
        if is_prompt and config.prompt_version_id is None:
            variant.reason = REASON_CLASSIC
            continue
        config_hash = native_config_hash(config, prompt=is_prompt)
        if is_prompt:
            key = variant_key(
                {
                    "prompt_version_id": config.prompt_version_id,
                    "native_config_hash": config_hash,
                }
            )
        else:
            key = variant_key(
                {
                    "graph_id": config.graph_id,
                    "graph_version_id": config.graph_version_id,
                }
            )
        found = sources.get(key)
        if found is not None and found[1].get("native_config_hash") != config_hash:
            found = None
        if found is None:
            same_target = any(k[:2] == key[:2] for k in sources)
            variant.reason = REASON_CONFIG if same_target else REASON_NO_SOURCE
            continue
        binding, identity = found
        if (binding.effective_settings or {}).get("trials", 1) != 1 or (
            target.run_policy or {}
        ).get("trials", 1) != 1:
            variant.reason = REASON_TRIALS
            continue
        if identity.get("policy_hash") != target_policy_hash:
            variant.reason = REASON_POLICY
            continue
        pairs = _pin_pairs(binding.run.evaluator_versions or [], target_pins)
        if pairs is None:
            variant.reason = REASON_EVALUATORS
            continue
        variant.source_run_id = str(binding.run_id)
        required = {str(p["metric_id"]) for p in binding.run.evaluator_versions}
        if binding.run_id not in source_hash_cache:
            source_hash_cache[binding.run_id] = {
                str(link.version_item.example_id): link.version_item.content_hash
                for link in NativeExampleBinding.objects.select_related(
                    "version_item"
                ).filter(snapshot=source_snapshot)
            }
        hashes = source_hash_cache[binding.run_id]
        usable = {}
        for item in ExperimentRunItem.no_workspace_objects.filter(
            run=binding.run, deleted=False, status="completed", trial_number=1
        ):
            refs = item.score_refs if isinstance(item.score_refs, list) else []
            if (
                item.error is None
                and {str(r.get("metric_id")) for r in refs} == required
                and (
                    binding.run.task_kind != "graph"
                    or (item.metadata or {}).get("native_graph", {}).get("sealed")
                )
            ):
                usable[str(item.example_id)] = item
        carry, run = [], []
        for link in target_links:
            example = str(link.version_item.example_id)
            item = usable.get(example)
            same = (
                item is not None
                and link.version_item.content_hash
                and hashes.get(example) == link.version_item.content_hash
            )
            if same:
                carry.append(
                    CarryEntry(
                        snapshot_row_id=str(link.snapshot_row_id),
                        example_id=example,
                        source_item_id=str(item.id),
                        source_run_id=str(binding.run_id),
                    )
                )
            else:
                run.append(str(link.snapshot_row_id))
        if not carry:
            variant.reason = REASON_NO_ROWS
            continue
        variant.carry, variant.run = carry, run
    return carry_plan


def _place_after(dataset_id, anchor, column):
    """Put ``column`` right after ``anchor`` in the dataset's column order."""
    from model_hub.models.develop_dataset import Dataset

    dataset = Dataset.no_workspace_objects.select_for_update().get(id=dataset_id)
    order = [c for c in (dataset.column_order or []) if c != str(column.id)]
    at = order.index(str(anchor.id)) + 1 if str(anchor.id) in order else len(order)
    order.insert(at, str(column.id))
    dataset.column_order = order
    dataset.save(update_fields=["column_order"])


def _column_pairs(source_binding, binding):
    """([(source col, target col)] outputs, [(source id, target id)] scored ones).

    A prompt variant has one output column. A graph variant has one per node,
    matched by node (the same graph version has the same nodes); the scored
    ones are its terminal nodes.
    """
    if source_binding.run.task_kind != "graph":
        outputs = [(source_binding.output_column, binding.output_column)]
        return outputs, [(str(old.id), str(new.id)) for old, new in outputs]
    source_plan = source_binding.run.metadata["native_identity"]["graph_plan"]
    target_plan = binding.run.metadata["native_identity"]["graph_plan"]
    source_map = source_plan["node_column_mapping"]
    target_map = target_plan["node_column_mapping"]
    if set(source_map) != set(target_map):
        raise RunWriteError("carry-over graph nodes no longer match the run's graph")
    by_id = {
        str(c.id): c
        for c in Column.no_workspace_objects.filter(
            id__in=[*source_map.values(), *target_map.values()], deleted=False
        )
    }
    outputs = [
        (by_id[str(source_map[node])], by_id[str(target_map[node])])
        for node in sorted(source_map)
    ]
    terminals = {
        str(source_map[node]): str(target_map[node])
        for node in source_map
        if str(source_map[node]) in {str(c) for c in source_plan["terminal_column_ids"]}
    }
    return outputs, sorted(terminals.items())


def _mirror_columns(source_binding, binding, pairs):
    """[(source column, target column)] for the outputs and each paired evaluator."""
    from model_hub.models.evals_metric import UserEvalMetric

    source_dataset = source_binding.snapshot.snapshot_dataset_id
    target_dataset = binding.snapshot.snapshot_dataset_id
    columns, terminals = _column_pairs(source_binding, binding)
    columns = list(columns)
    for source_output, target_output in terminals:
        for source_metric, target_metric in pairs.items():
            old = Column.no_workspace_objects.filter(
                dataset_id=source_dataset,
                source=SourceChoices.EXPERIMENT_EVALUATION.value,
                source_id=f"{source_binding.variant_id}-{source_output}"
                f"-sourceid-{source_metric}",
                deleted=False,
            ).first()
            new = Column.no_workspace_objects.filter(
                dataset_id=target_dataset,
                source=SourceChoices.EXPERIMENT_EVALUATION.value,
                source_id=f"{binding.variant_id}-{target_output}"
                f"-sourceid-{target_metric}",
                deleted=False,
            ).first()
            if old is None or new is None:
                continue
            columns.append((old, new))
            old_reason = Column.no_workspace_objects.filter(
                dataset_id=source_dataset,
                source=SourceChoices.EVALUATION_REASON.value,
                source_id=f"{old.id}-sourceid-{source_metric}",
                deleted=False,
            ).first()
            if old_reason is None:
                continue
            new_reason = Column.no_workspace_objects.filter(
                dataset_id=target_dataset,
                source=SourceChoices.EVALUATION_REASON.value,
                source_id=f"{new.id}-sourceid-{target_metric}",
                deleted=False,
            ).first()
            if new_reason is None:
                metric = UserEvalMetric.no_workspace_objects.filter(
                    id=target_metric
                ).first()
                output_name = (
                    Column.no_workspace_objects.filter(id=target_output)
                    .values_list("name", flat=True)
                    .first()
                )
                new_reason = Column.no_workspace_objects.create(
                    name=f"{metric.name}-{output_name}-reason"
                    if metric
                    else old_reason.name,
                    data_type=old_reason.data_type,
                    dataset_id=target_dataset,
                    source=SourceChoices.EVALUATION_REASON.value,
                    source_id=f"{new.id}-sourceid-{target_metric}",
                    status=old_reason.status,
                )
                binding.variant.columns.add(new_reason)
                _place_after(target_dataset, new, new_reason)
            columns.append((old_reason, new_reason))
    return columns


def _copy_cells(source_binding, binding, entries, pairs):
    """Mirror the earlier cells by example, never by row order."""
    if not entries:
        return 0
    source_rows = {
        str(link.version_item.example_id): link.snapshot_row_id
        for link in NativeExampleBinding.objects.select_related("version_item").filter(
            snapshot=source_binding.snapshot
        )
    }
    pairs_of_rows = [
        (source_rows[e.example_id], e.snapshot_row_id)
        for e in entries
        if e.example_id in source_rows
    ]
    source_dataset = source_binding.snapshot.snapshot_dataset_id
    target_dataset = binding.snapshot.snapshot_dataset_id
    written = 0
    for old, new in _mirror_columns(source_binding, binding, pairs):
        for start in range(0, len(pairs_of_rows), COPY_BATCH):
            batch = pairs_of_rows[start : start + COPY_BATCH]
            origin = {
                cell.row_id: cell
                for cell in Cell.no_workspace_objects.filter(
                    dataset_id=source_dataset,
                    column=old,
                    row_id__in=[s for s, _ in batch],
                    deleted=False,
                )
            }
            existing = {
                cell.row_id: cell
                for cell in Cell.no_workspace_objects.filter(
                    dataset_id=target_dataset,
                    column=new,
                    row_id__in=[t for _, t in batch],
                    deleted=False,
                )
            }
            create, update = [], []
            for source_row, target_row in batch:
                cell = origin.get(source_row)
                if cell is None:
                    continue
                values = {
                    "value": cell.value,
                    "value_infos": cell.value_infos,
                    "status": cell.status or CellStatus.PASS.value,
                    "prompt_tokens": cell.prompt_tokens,
                    "completion_tokens": cell.completion_tokens,
                    "response_time": cell.response_time,
                }
                current = existing.get(target_row)
                if current is None:
                    create.append(
                        Cell(
                            dataset_id=target_dataset,
                            column=new,
                            row_id=target_row,
                            **values,
                        )
                    )
                else:
                    for name, value in values.items():
                        setattr(current, name, value)
                    update.append(current)
            if create:
                Cell.no_workspace_objects.bulk_create(create)
            if update:
                Cell.no_workspace_objects.bulk_update(update, list(values))
            written += len(create) + len(update)
    return written


def _remapped(value, mapping):
    """``value`` with every id in ``mapping`` replaced, in keys as well as values.

    Evaluator outcomes name their metric and output column; a carried copy must
    name this run's, never the earlier experiment's.
    """
    if isinstance(value, str):
        return mapping.get(value, value)
    if isinstance(value, list):
        return [_remapped(v, mapping) for v in value]
    if isinstance(value, dict):
        return {
            ":".join(mapping.get(part, part) for part in k.split(":"))
            if isinstance(k, str)
            else k: _remapped(v, mapping)
            for k, v in value.items()
        }
    return value


def _remapped_refs(refs, mapping):
    return _remapped(refs, mapping)


@transaction.atomic
def write(run, binding, variant_plan, *, source):
    """Copy the carried rows' results into ``run``; all or nothing.

    Runs inside the admission transaction. Every item goes through
    ``claim_run_item`` and ``record_run_item_result`` so plan membership,
    pins and the immutable terminal receipt apply as for an executed item.
    """
    if not variant_plan.carry:
        return 0
    dataset = binding.snapshot.experiment.dataset
    source_experiment = ExperimentsTable.no_workspace_objects.get(
        id=source.id, deleted=False
    )
    if str(source_experiment.dataset_id) != str(dataset.id) or str(
        binding.snapshot.experiment.dataset_id
    ) != str(dataset.id):
        raise RunWriteError("carry-over source is outside the target dataset")
    source_run = ExperimentRun.no_workspace_objects.select_for_update(of=("self",)).get(
        id=variant_plan.source_run_id, deleted=False
    )
    source_binding = NativeRunBinding.objects.select_related(
        "snapshot__snapshot_dataset", "output_column"
    ).get(run=source_run)
    if str(source_binding.snapshot.experiment_id) != str(source.id):
        raise RunWriteError("carry-over run does not belong to the source experiment")
    pairs = _pin_pairs(source_run.evaluator_versions, run.evaluator_versions)
    if pairs is None:
        raise RunWriteError("carry-over evaluators no longer match the run's pins")
    outputs, _ = _column_pairs(source_binding, binding)
    mapping = {
        **{str(old.id): str(new.id) for old, new in outputs},
        **pairs,
    }
    items = {
        str(item.id): item
        for item in ExperimentRunItem.no_workspace_objects.filter(
            run=source_run,
            id__in=[e.source_item_id for e in variant_plan.carry],
            deleted=False,
        )
    }
    scope = {
        "organization_id": dataset.organization_id,
        "workspace_id": dataset.workspace_id,
    }
    for entry in variant_plan.carry:
        origin = items.get(entry.source_item_id)
        if (
            origin is None
            or origin.status != "completed"
            or origin.error is not None
            or str(origin.example_id) != entry.example_id
        ):
            raise RunWriteError("carry-over source result is no longer usable")
        key = str(uuid5(NAMESPACE_URL, f"carry:{run.id}:{origin.id}"))
        item = claim_run_item(
            run_id=run.id,
            example_id=entry.example_id,
            trial_number=1,
            receipt_key=key,
            carried=True,
            **scope,
        )
        item = record_run_item_result(
            item_id=item.id,
            status="completed",
            receipt_key=key,
            output=origin.output,
            trace_id=origin.trace_id,
            root_span_id=origin.root_span_id,
            latency_ms=origin.latency_ms,
            token_usage=origin.token_usage,
            cost=origin.cost,
            score_refs=_remapped_refs(origin.score_refs, mapping),
            carried=True,
            **scope,
        )
        metadata = dict(item.metadata or {})
        envelope = dict(metadata.get(_RUN_KEY, {}))
        claim = dict(envelope.get("claim_receipt", {}))
        claim["kind"] = "carried"
        envelope["claim_receipt"] = claim
        metadata[_RUN_KEY] = envelope
        metadata["carried"] = True
        if run.task_kind == "graph":
            # The earlier row's sealed graph record, so a later stored-output
            # evaluation reads the same terminal evidence as for an executed row.
            graph = origin.metadata.get("native_graph", {})
            metadata["native_graph"] = {
                key: _remapped(graph[key], mapping)
                for key in (
                    "graph_execution_id",
                    "node_results",
                    "child_results",
                    "evaluator_results",
                    "sealed",
                )
                if key in graph
            }
        metadata["carried_from"] = {
            "experiment_id": str(source.id),
            "run_id": str(source_run.id),
            "item_id": str(origin.id),
        }
        item.metadata = metadata
        item.save(update_fields=["metadata", "updated_at"])
    _copy_cells(source_binding, binding, variant_plan.carry, pairs)
    return len(variant_plan.carry)
