"""Carry unchanged rows over from an earlier experiment instead of running them.

``plan`` is a read-only matcher. ``write`` copies the earlier results of the
rows the plan carried into a new run, inside the transaction that admits that
run, as immutable receipts under the rules of every executed item
(``record_carried_results``).

A row is carried for a variant only when all of these hold against the source:

* the same example (``DatasetVersionItem.example_id``) with the same cell values;
* the same dataset columns (id, name and type), because a prompt reads its
  values by column name and an example holds only column ids;
* the same variant configuration (``native_config_hash``, the one definition in
  ``native_run_binding``) and the same prompt version, with no tool or response
  schema it names edited since; for an agent graph also the same definition of
  every graph it runs (``native_graph_plan``);
* the same run policy (error policy and per-row limits), which shapes a row's
  result and is recorded on the source run as ``policy_hash``;
* the same evaluators, at the same versions and with the same settings and
  inputs, as the source run pinned them (never matched by name or order);
* the source item is a usable result: completed, no error and no failed score,
  in a completed or partial run that recorded a per-row binding, and no later run
  of that variant ran the row again;
* source and target belong to the same dataset (so the same organization and
  workspace) and both runs use one trial.

Anything else runs. A failed or skipped source row is re-run, never carried.
"""

from __future__ import annotations

import json
from collections import Counter
from copy import copy
from dataclasses import dataclass, field
from itertools import groupby
from uuid import NAMESPACE_URL, UUID, uuid5

from django.db import connection, transaction

from model_hub.models.choices import CellStatus, SourceChoices
from model_hub.models.develop_dataset import Cell, Column
from model_hub.models.experiments import (
    ExperimentAgentConfig,
    ExperimentDatasetTable,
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
from model_hub.services.dataset_schema import EXCLUDED_SOURCES
from model_hub.services.experiment_run_read import plan_identities
from model_hub.services.experiment_run_writes import (
    CarriedResult,
    RunWriteError,
    record_carried_results,
)

COPY_BATCH = 1000

REASON_CONFIG = "the prompt or model settings changed"
REASON_GRAPH = "the agent graph changed"
REASON_COLUMNS = "a dataset column was added, removed, renamed or changed type"
REASON_EVALUATORS = "the evaluators, their versions or their settings changed"
REASON_NO_SOURCE = "the earlier experiment has no completed result for this variant"
REASON_CLASSIC = (
    "this variant uses an unversioned prompt, which records no per-row "
    "results, so every row runs"
)
REASON_NO_ROWS = "no row is unchanged"
REASON_NO_RESULTS = (
    "the newest results of the earlier experiment failed or came from other settings"
)
REASON_POLICY = "the experiment's error policy or limits changed"
REASON_TRIALS = "rows that run more than one trial are never carried over"
REASON_EXTERNAL = (
    "an endpoint, an agent, a tool or a harness you host is called for every row"
)
REFUSED_UNRECORDED = (
    "That experiment did not record its results per row, so every row runs."
)
REFUSED_CELLS_NEWER = (
    "The newest results of that experiment are not recorded per row, so every row runs."
)
REFUSED_SAME_VERSION = (
    "That experiment ran on this same saved dataset version, so every row runs again."
)
REFUSED_CLASSIC = (
    "This experiment runs without per-row results (it has more than 10,000 rows, "
    "a dataset in no workspace, or an evaluation that is not recorded per row), so "
    "every row runs."
)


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
    # The variant's place in the request's prompt_config.
    order: int = 0
    carry: list = field(default_factory=list)
    run: list = field(default_factory=list)
    reason: str | None = None
    # {source run id: {source metric id: target metric id}}
    evaluator_pairs: dict = field(default_factory=dict)

    def summary(self):
        return {
            "variant_id": self.variant_id,
            "order": self.order,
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
            "variants": [
                v.summary()
                for v in sorted(self.variants.values(), key=lambda v: v.order)
            ],
        }


#: Model settings the app stores to show the model; no run reads them.
DISPLAY_PARAMS = ("providers", "provider", "logoUrl", "logo_url")


def _effective(resolved):
    """A resolved prompt's settings without what changes no result: the model's
    logo and provider name, and the empty tool list an untouched form sends."""
    configuration = dict(resolved["configuration"])
    if not configuration.get("tools") and configuration.get("tool_choice") in (
        None,
        "",
        "auto",
    ):
        configuration.pop("tools", None)
        configuration.pop("tool_choice", None)
    params = resolved["model_params"]
    return {
        **resolved,
        "configuration": configuration,
        "model_params": {k: v for k, v in params.items() if k not in DISPLAY_PARAMS},
    }


def _uuids(values):
    """The ids among ``values``; a definition written out, "text" or None is none."""
    ids = []
    for value in values:
        try:
            ids.append(UUID(str(value)))
        except ValueError:
            continue
    return ids


def _edited_since(resolved, moment):
    """Whether a tool or response schema that the settings name by id was edited
    after ``moment``. A run reads it when it calls the model, so the digest of
    the settings does not show the edit."""
    from model_hub.models.openai_tools import Tools
    from model_hub.models.run_prompt import UserResponseSchema

    configuration, params = resolved["configuration"], resolved["model_params"]
    formats = (configuration.get("response_format"), params.get("response_format"))
    return any(
        model.no_workspace_objects.filter(id__in=ids, updated_at__gt=moment).exists()
        for model, ids in (
            (Tools, _uuids(configuration.get("tools") or [])),
            (UserResponseSchema, _uuids(formats)),
        )
        if ids
    )


def _same_config(binding, identity, config_hash, resolved):
    """Whether a source run ran what the new variant (``resolved``) would run."""
    from model_hub.services.native_run_binding import (
        native_config_hash,
        native_prompt_config,
    )

    recorded = identity.get("native_config_hash")
    if resolved is not None and _edited_since(resolved, binding.run.created_at):
        return False
    if recorded == config_hash:
        return True
    if resolved is None:
        return False
    # The run kept only a digest. The source's own saved settings stand for it
    # while they still give that digest (an edited experiment's do not).
    earlier = (
        ExperimentPromptConfig.no_workspace_objects.select_related(
            "experiment_dataset__experiment__dataset", "prompt_version"
        )
        .filter(pk=binding.native_config_id)
        .first()
    )
    if earlier is None:
        return False
    try:
        kept = native_prompt_config(earlier)
    except RunWriteError:
        return False
    return native_config_hash(
        earlier, prompt=True, resolved=kept
    ) == recorded and _effective(kept) == _effective(resolved)


def _pin_version(pin):
    return (str(pin["template_id"]), str(pin["evaluator_version_id"]))


def _pin_key(pin):
    """What an evaluator does to a row: its version, settings and inputs."""
    return (
        *_pin_version(pin),
        pin.get("definition_hash") or "",
        bool(pin.get("explicit_pin")),
    )


def _pin_pairs(source_pins, target_pins):
    """{source metric id: target metric id}, or None when the sets differ."""
    if any(not pin.get("definition_hash") for pin in source_pins):
        return None
    by_key: dict = {}
    for pin in target_pins:
        by_key.setdefault(_pin_key(pin), []).append(str(pin["metric_id"]))
    if Counter(map(_pin_key, source_pins)) != Counter(map(_pin_key, target_pins)):
        return None
    return {str(pin["metric_id"]): by_key[_pin_key(pin)].pop(0) for pin in source_pins}


def _with_ids(value, ids):
    """``value`` with every id in ``ids`` replaced, also as ``<id>.<path>``."""
    text = json.dumps(value)
    for old, new in ids.items():
        text = text.replace(old, new)
    return json.loads(text)


def _policy_hashes(policy, concurrency):
    """The digests of every run policy that gives a row the same result.

    A run records only the digest of its policy. How many rows run at once, and
    whether a single trial was said or left out, change no row's result.
    """
    from model_hub.services.native_run_binding import _digest

    kept = {k: v for k, v in policy.items() if k not in ("trials", "max_concurrency")}
    return {
        _digest({**kept, **trials, **at_once})
        for trials in ({}, {"trials": 1})
        for at_once in ({}, {"max_concurrency": concurrency})
    }


def _columns_of(snapshot):
    """{source column id: (name, data type)} of the columns a snapshot copied."""
    copied = {
        str(column.id): (column.name, column.data_type)
        for column in Column.no_workspace_objects.filter(
            dataset_id=snapshot.snapshot_dataset_id,
            id__in=list(snapshot.column_map.values()),
            deleted=False,
        )
    }
    return {old: copied.get(new) for old, new in snapshot.column_map.items()}


def _texts(value):
    """Every text in a JSON value, as its letters and digits only: a template
    writes a column's name or id with other spacing and signs."""
    if isinstance(value, dict):
        value = [*value, *value.values()]
    if isinstance(value, (list, tuple)):
        for part in value:
            yield from _texts(part)
    elif value is not None:
        yield "".join(char for char in str(value).casefold() if char.isalnum())


def _evaluator_reads(target):
    """(what the target's evaluators name, whether one of them gets the whole row)."""
    from common.utils.data_injection import normalize
    from model_hub.models.evals_metric import UserEvalMetric

    members = target.user_eval_template_ids.through.objects.filter(
        experimentstable_id=target.pk, userevalmetric__deleted=False
    ).values_list("userevalmetric_id", flat=True)
    configs = [
        config
        for metric in UserEvalMetric.no_workspace_objects.select_related(
            "template", "pinned_version"
        ).filter(id__in=list(members))
        for config in (
            metric.config,
            metric.template.config,
            metric.pinned_version and metric.pinned_version.config_snapshot,
        )
        if isinstance(config, dict)
    ]
    whole_row = any(
        normalize(holder.get("data_injection"))["full_row"]
        for config in configs
        for holder in (config, config.get("run_config"))
        if isinstance(holder, dict)
    )
    return list(_texts(configs)), whole_row


def _unread_columns(snapshot, resolved, evaluator_reads):
    """The dataset's evaluation and label columns that a prompt variant and its
    evaluators read nowhere: {source column id}.

    The dataset fills them after an experiment, and a saved version holds none of
    them, so their values say nothing about whether the row itself changed.
    """
    named, whole_row = evaluator_reads
    if whole_row:
        return frozenset()
    named = [*named, *_texts(resolved)]
    source_ids = {new: old for old, new in snapshot.column_map.items()}
    unread = set()
    for column in Column.no_workspace_objects.filter(
        dataset_id=snapshot.snapshot_dataset_id,
        id__in=list(source_ids),
        source__in=EXCLUDED_SOURCES,
    ):
        source_id = source_ids[str(column.id)]
        # A dotted name is read part by part, from its first one on.
        keys = [*_texts([column.name.split(".")[0], str(column.id), source_id])]
        if not any(key in text for key in keys for text in named):
            unread.add(source_id)
    return frozenset(unread)


def _row_values(item, unread):
    """What a run reads of an example: its cells but the ``unread`` columns'."""
    data = item.input
    if unread and isinstance(data, dict) and isinstance(data.get("values"), dict):
        cells = {k: v for k, v in data["values"].items() if k not in unread}
        data = {**data, "values": cells}
    return data, item.expected


def _lock_source_runs(run_ids):
    if run_ids and connection.in_atomic_block:
        list(
            ExperimentRun.no_workspace_objects.select_for_update(of=("self",))
            .filter(id__in=run_ids)
            .values_list("id", flat=True)
        )


def _source_runs(source_snapshot):
    """{prompt version or graph version id: [(binding, identity)]} of the source's
    finished runs, newest first: a rerun of some rows holds only those rows."""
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
    runs: dict = {}
    for binding in bindings:
        identity = (binding.run.metadata or {}).get("native_identity", {})
        if identity.get("execution_mode") == "eval_only" or identity.get(
            "selected_parent_run_id"
        ):
            continue
        if not identity.get("native_config_hash"):
            continue
        graph = binding.run.task_kind == "graph"
        if graph and identity.get("execution_mode") != "graph":
            continue
        key = binding.run.agent_version_id if graph else binding.run.prompt_version_id
        runs.setdefault(str(key), []).append((binding, identity))
    return runs


def _ran_again(source_snapshot):
    """{run id: the examples a later run of the same variant ran again}.

    A variant has one set of result cells. A later run wrote its own answers over
    them, whatever its settings and however it ended, so an older run no longer
    stands for those rows.
    """
    later: dict = {}
    again = {}
    for binding in (
        NativeRunBinding.objects.select_related("run")
        .filter(
            snapshot=source_snapshot,
            run__deleted=False,
            run__task_kind__in=["prompt", "graph"],
        )
        .order_by("-run__created_at", "-run__id")
    ):
        run = binding.run
        identity = (run.metadata or {}).get("native_identity", {})
        if identity.get("execution_mode") == "eval_only":
            continue  # It scored the outputs that another run wrote.
        covered = later.setdefault(binding.variant_id, set())
        again[str(run.id)] = frozenset(covered)
        covered.update(str(item["example_id"]) for item in plan_identities(run))
    return again


def _target_pins(target, workspace, source_ids):
    """The pins create would write for the target's live evaluators.

    ``source_ids`` maps the target's copied column ids to the source's: an
    evaluator's inputs name its own experiment's copy of a dataset column.
    """
    from model_hub.models.evals_metric import UserEvalMetric
    from model_hub.services.native_run_binding import (
        native_evaluator_definition,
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
        as_source = copy(metric)
        as_source.config = _with_ids(metric.config, source_ids)
        pins.append(
            {
                "metric_id": str(metric.id),
                "template_id": str(metric.template_id),
                "evaluator_version_id": str(version.id),
                "definition_hash": native_evaluator_definition(as_source, version),
                # The rule of native_run_binding.native_evaluator_pins.
                "explicit_pin": metric.pinned_version_id is not None
                and str(metric.pinned_version_id) == str(version.id)
                and not version.deleted,
            }
        )
    return pins


def _outside_variants(target, rows):
    """Variants Future AGI does not run itself: every row of them runs."""
    sources = ExperimentDatasetTable.no_workspace_objects.filter(
        experiment=target,
        deleted=False,
        legacy_prompt_config__target_type__in=["http", "harness"],
    )
    return {
        str(source.id): VariantPlan(
            config_id=str(source.id),
            variant_id=str(source.id),
            order=(source.legacy_prompt_config or {}).get("order", 0),
            run=list(rows),
            reason=REASON_EXTERNAL,
        )
        for source in sources
    }


def _run_refusal(binding, identity, policy, target_pins):
    """(why nothing of this source run is kept, or None; its evaluator pairs)."""
    settings = binding.effective_settings or {}
    if settings.get("trials", 1) != 1 or policy.get("trials", 1) != 1:
        return REASON_TRIALS, None
    if identity.get("policy_hash") not in _policy_hashes(
        policy, settings.get("concurrency")
    ):
        return REASON_POLICY, None
    pairs = _pin_pairs(binding.run.evaluator_versions or [], target_pins)
    if pairs is None:
        return REASON_EVALUATORS, None
    return None, pairs


def _usable(item, required, *, graph):
    """Whether a source item is a result: completed and scored by every evaluator."""
    refs = item.score_refs if isinstance(item.score_refs, list) else []
    return (
        item.status == "completed"
        and item.error is None
        and {str(ref.get("metric_id")) for ref in refs} == required
        and not any(ref.get("status") == "error" for ref in refs)
        and (
            not graph
            or bool((item.metadata or {}).get("native_graph", {}).get("sealed"))
        )
    )


def _latest_results(runs, policy, target_pins, ran_again):
    """({example id: (item, run id)}, {run id: evaluator pairs}, reason).

    The newest run that covered an example decides it: a row whose last attempt
    failed, or ran with other settings (``ran_again``), is not taken from an older
    run.
    """
    decided, results, pairs_of, reason = set(), {}, {}, None
    for binding, identity in runs:
        refused, pairs = _run_refusal(binding, identity, policy, target_pins)
        reason = reason or refused
        run = binding.run
        replaced = ran_again.get(str(run.id), frozenset())
        required = {str(pin["metric_id"]) for pin in run.evaluator_versions or []}
        for item in ExperimentRunItem.no_workspace_objects.filter(
            run=run, deleted=False, trial_number=1
        ):
            example = str(item.example_id)
            if example in decided or example in replaced:
                continue
            decided.add(example)
            if pairs is not None and _usable(
                item, required, graph=run.task_kind == "graph"
            ):
                results[example] = (item, str(run.id))
        if pairs is not None:
            pairs_of[str(run.id)] = pairs
    return results, pairs_of, reason


def refusal(source, *, recorded, dataset_version_id=None):
    """Why nothing of ``source`` can be carried, as far as that is known before the
    new experiment has its copy of the dataset; None when only the copy can tell.

    ``recorded``: the new experiment records its results per row.
    ``dataset_version_id``: the saved version it runs on.
    """
    from model_hub.services.experiment_submit import CELLS_NEWER_KEY

    snapshot = (
        NativeExperimentSnapshot.objects.select_related("snapshot_dataset")
        .filter(experiment=source)
        .first()
    )
    if snapshot is None:
        return REFUSED_UNRECORDED
    if not recorded:
        return REFUSED_CLASSIC
    if CELLS_NEWER_KEY in (snapshot.snapshot_dataset.dataset_config or {}):
        # Its recorded runs are older than what its page shows.
        return REFUSED_CELLS_NEWER
    if snapshot.dataset_version_id == dataset_version_id:
        return REFUSED_SAME_VERSION
    return None


def plan(source, target, *, workspace=None, lock_source=True):
    """Which target rows keep the source's result. Reads only, and locks the
    source's runs for the ``write`` that follows (``lock_source``; a count has
    none)."""
    from model_hub.services.experiment_submit import (
        evaluators_without_version,
        native_graph_plan,
    )
    from model_hub.services.native_run_binding import (
        native_config_hash,
        native_prompt_config,
        snapshot_examples,
    )

    if source.deleted or str(source.id) == str(target.id):
        raise CarryRefused("The experiment to carry results from was not found.")
    if str(source.dataset_id) != str(target.dataset_id):
        raise CarryRefused(
            "Results can only be carried over from an experiment on the same dataset."
        )
    target_snapshot = NativeExperimentSnapshot.objects.filter(experiment=target).first()
    refused = refusal(
        source,
        recorded=target_snapshot is not None and not evaluators_without_version(target),
        dataset_version_id=target_snapshot and target_snapshot.dataset_version_id,
    )
    if refused:
        raise CarryRefused(refused)
    source_snapshot = NativeExperimentSnapshot.objects.get(experiment=source)
    sources = _source_runs(source_snapshot)
    if not sources:
        raise CarryRefused(
            "That experiment has no completed per-row results to carry over, so "
            "every row runs."
        )
    if lock_source:
        _lock_source_runs(
            [binding.run_id for runs in sources.values() for binding, _ in runs]
        )
    ran_again = _ran_again(source_snapshot)

    target_links = snapshot_examples(target_snapshot)
    target_rows = [str(link.snapshot_row_id) for link in target_links]
    policy = target.run_policy or {}
    same_columns = _columns_of(source_snapshot) == _columns_of(target_snapshot)
    target_pins = (
        _target_pins(
            target,
            workspace,
            {
                new: source_snapshot.column_map[old]
                # refusal() above stops a target without a snapshot.
                for old, new in target_snapshot.column_map.items()  # type: ignore[union-attr]
            },
        )
        if same_columns
        else []
    )
    evaluator_reads = _evaluator_reads(target)
    earlier_rows = {
        str(link.version_item.example_id): link.version_item
        for link in NativeExampleBinding.objects.select_related("version_item").filter(
            snapshot=source_snapshot
        )
    }
    carry_plan = CarryPlan(
        source_experiment_id=str(source.id),
        variants=_outside_variants(target, target_rows),
    )

    prompts = list(
        ExperimentPromptConfig.no_workspace_objects.select_related(
            "experiment_dataset"
        ).filter(
            experiment_dataset__experiment=target,
            experiment_dataset__deleted=False,
            deleted=False,
        )
    )
    agents = ExperimentAgentConfig.no_workspace_objects.select_related(
        "experiment_dataset"
    ).filter(
        experiment_dataset__experiment=target,
        experiment_dataset__deleted=False,
        deleted=False,
    )
    configs = [(agent, False) for agent in agents] + [(p, True) for p in prompts]
    for config, is_prompt in configs:
        variant = VariantPlan(
            config_id=str(config.id),
            variant_id=str(config.experiment_dataset_id),
            order=config.order,
            run=list(target_rows),
        )
        carry_plan.variants[str(config.id)] = variant
        if is_prompt and config.prompt_version_id is None:
            variant.reason = REASON_CLASSIC
            continue
        if not same_columns:
            variant.reason = REASON_COLUMNS
            continue
        resolved = native_prompt_config(config) if is_prompt else None
        config_hash = native_config_hash(config, prompt=is_prompt, resolved=resolved)
        earlier = sources.get(
            str(config.prompt_version_id if is_prompt else config.graph_version_id), []
        )
        runs = [
            (binding, identity)
            for binding, identity in earlier
            if _same_config(binding, identity, config_hash, resolved)
        ]
        if not runs:
            variant.reason = REASON_CONFIG if earlier else REASON_NO_SOURCE
            continue
        if not is_prompt:
            definitions = native_graph_plan(
                config, target_snapshot, workspace=workspace
            )["definition_hashes"]
            runs = [
                (binding, identity)
                for binding, identity in runs
                if (identity.get("graph_plan") or {}).get("definition_hashes")
                == definitions
            ]
            if not runs:
                variant.reason = REASON_GRAPH
                continue
        results, pairs, refused = _latest_results(runs, policy, target_pins, ran_again)
        # A graph reads columns by the names its nodes give them: compare them all.
        unread = (
            _unread_columns(target_snapshot, resolved, evaluator_reads)
            if is_prompt
            else frozenset()
        )
        carry, run = [], []
        for link in target_links:
            example = str(link.version_item.example_id)
            item, source_run_id = results.get(example, (None, None))
            earlier_row = earlier_rows.get(example)
            # The cells, not content_hash: a saved version also hashes the row's
            # place, splits and times, which a copy of the current rows lacks.
            if (
                item is not None
                and earlier_row is not None
                and _row_values(earlier_row, unread)
                == _row_values(link.version_item, unread)
            ):
                carry.append(
                    CarryEntry(
                        snapshot_row_id=str(link.snapshot_row_id),
                        example_id=example,
                        source_item_id=str(item.id),
                        source_run_id=source_run_id,
                    )
                )
            else:
                run.append(str(link.snapshot_row_id))
        if not carry:
            variant.reason = (
                refused
                if refused and not pairs
                else REASON_NO_ROWS
                if results
                else REASON_NO_RESULTS
            )
            continue
        variant.carry, variant.run = carry, run
        variant.evaluator_pairs = pairs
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


@transaction.atomic
def write(run, binding, variant_plan, *, source):
    """Copy the carried rows' results into ``run``; all or nothing.

    Runs inside the admission transaction. Every item goes through
    ``record_carried_results`` so plan membership, pins and the immutable
    terminal receipt apply as for an executed item.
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
    by_run = sorted(variant_plan.carry, key=lambda entry: entry.source_run_id)
    for source_run_id, entries in groupby(by_run, key=lambda e: e.source_run_id):
        _write_from(
            run,
            binding,
            list(entries),
            variant_plan.evaluator_pairs.get(source_run_id),
            source=source,
            source_run_id=source_run_id,
        )
    return len(variant_plan.carry)


def _same_pins(source_pins, target_pins, pairs):
    """Whether ``pairs`` names every pin of both runs, version by version."""
    earlier = {str(p["metric_id"]): _pin_version(p) for p in source_pins or []}
    pinned = {str(p["metric_id"]): _pin_version(p) for p in target_pins or []}
    return (
        pairs is not None
        and set(pairs) == set(earlier)
        and set(pairs.values()) == set(pinned)
        and all(earlier[old] == pinned[new] for old, new in pairs.items())
    )


def _write_from(run, binding, entries, pairs, *, source, source_run_id):
    """Copy ``entries``, the rows ``run`` keeps from one run of the source."""
    dataset = binding.snapshot.experiment.dataset
    source_run = ExperimentRun.no_workspace_objects.select_for_update(of=("self",)).get(
        id=source_run_id, deleted=False
    )
    source_binding = NativeRunBinding.objects.select_related(
        "snapshot__snapshot_dataset", "output_column"
    ).get(run=source_run)
    if str(source_binding.snapshot.experiment_id) != str(source.id):
        raise RunWriteError("carry-over run does not belong to the source experiment")
    if not _same_pins(source_run.evaluator_versions, run.evaluator_versions, pairs):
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
            id__in=[e.source_item_id for e in entries],
            deleted=False,
        )
    }
    results = []
    for entry in entries:
        origin = items.get(entry.source_item_id)
        if (
            origin is None
            or origin.status != "completed"
            or origin.error is not None
            or str(origin.example_id) != entry.example_id
        ):
            raise RunWriteError("carry-over source result is no longer usable")
        metadata = {
            "carried": True,
            "carried_from": {
                "experiment_id": str(source.id),
                "run_id": str(source_run.id),
                "item_id": str(origin.id),
            },
        }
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
        results.append(
            CarriedResult(
                example_id=entry.example_id,
                receipt_key=str(uuid5(NAMESPACE_URL, f"carry:{run.id}:{origin.id}")),
                output=origin.output,
                trace_id=origin.trace_id,
                root_span_id=origin.root_span_id,
                latency_ms=origin.latency_ms,
                token_usage=origin.token_usage,
                cost=origin.cost,
                score_refs=_remapped(origin.score_refs, mapping),
                metadata=metadata,
            )
        )
    record_carried_results(
        run_id=run.id,
        organization_id=dataset.organization_id,
        workspace_id=dataset.workspace_id,
        results=results,
    )
    _copy_cells(source_binding, binding, entries, pairs)
