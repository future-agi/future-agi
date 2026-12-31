"""Read-only R5 projection over authorized runs and P03's full selection.

Selection is {example_ids: [str UUID], examples_total: int, complete: True}.
It must use the same filtered identity population as R3, never an R3 page.
"""

from dataclasses import replace
from math import fsum, isfinite
from uuid import UUID

from django.db.models import Q
from rest_framework.exceptions import ValidationError

from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.develop_dataset import Column
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.native_experiment_runs import NativeExperimentSnapshot
from model_hub.services.dataset_runs import run_label
from model_hub.services.evaluator_comparison_identity import (
    comparison_keys,
    comparison_signature,
)
from model_hub.services.experiment_analysis import (
    compare_run_items,
    summarize_run_items,
)
from model_hub.services.experiment_run_writes import (
    RunWriteError,
    _canonical,
    same_dataset_snapshot,
)
from model_hub.services.persisted_run_comparison import (
    _MAX_ITEMS as MAX_RUN_ITEMS,
)
from model_hub.services.persisted_run_comparison import (
    RunComparisonError,
    _bindings,
    _items,
    _plan,
    _records,
)
from model_hub.services.results_catalog import INCOMPLETE_EVIDENCE_CODE
from model_hub.services.results_ops import build_ops
from model_hub.services.results_root_causes import (
    PASS_FAIL_OUTPUTS,
    _external,
    observed_failure_group,
    pinned_metric_direction,
    root_cause_projection,
)

MAX_ITEMS = 40000
MAX_METRIC_ITEMS = 500000


class AnalysisUnavailable(Exception):
    """Complete evidence cannot be read within the S1 work contract (503)."""


def availability(reason=None, *, incompatible=False):
    return {
        "state": ("incompatible" if incompatible else "unavailable")
        if reason
        else "available",
        "reason": reason,
    }


def _finite(value):
    try:
        return value if type(value) in (int, float) and isfinite(value) else None
    except OverflowError:
        return None


def _mean(values):
    scale = max((abs(value) for value in values), default=0.0)
    return (
        fsum(value / scale for value in values) / len(values) * scale if scale else 0.0
    )


def _incompatibility(before, after, metric, shared=False):
    """With ``shared`` only a version or plan mismatch is waived, never a binding one."""
    if not shared:
        if not same_dataset_snapshot(before["run"], after["run"]):
            return "Runs use different immutable dataset versions."
        if before["plan"] != after["plan"]:
            return "Runs do not share the exact example/trial plan."
    left, right = before["signature"].get(metric), after["signature"].get(metric)
    if left is None or right is None:
        return "The evaluator is not pinned in both runs."
    if _canonical(left) != _canonical(right):
        return "Evaluator version or configuration snapshots differ."
    return None


def _comparison(before, after, metric, records, selected, shared=False):
    base_id, run_id = str(before["run"].id), str(after["run"].id)
    result = {
        "run_id": run_id,
        "baseline_run_id": base_id,
        "delta": None,
        "n": 0,
        "expected_n": sum(e in selected for e, _ in after["plan"]),
        "ci95": None,
        "p_value": None,
        "significant": None,
    }
    reason = _incompatibility(before, after, metric, shared)
    if reason:
        result["availability"] = availability(reason, incompatible=True)
        return result
    base_records, run_records = records[base_id], records[run_id]
    if shared:
        common = _shared_identities(before, after, selected)
        planned = [
            {i for i in entry["plan"] if i[0] in selected} for entry in (before, after)
        ]
        result["expected_n"] = len(common)
        result["overlap"] = {
            "n_shared": len(common),
            "excluded_candidate": len(planned[1] - common),
            "excluded_baseline": len(planned[0] - common),
        }
        base_records = [
            r for r in base_records if (str(r.example_id), r.trial_number) in common
        ]
        run_records = [
            r for r in run_records if (str(r.example_id), r.trial_number) in common
        ]
    compared = compare_run_items(base_records, run_records, metric=metric)
    deltas = [
        case.score_delta for case in compared.cases if case.score_delta is not None
    ]
    result["n"] = len(deltas)
    result["delta"] = _mean(deltas) if deltas else None
    result["availability"] = availability(
        None if deltas else "No paired assessed trials in this scope."
    )
    return result


def _value(entry, metric, records, selected):
    binding = entry["bindings"].get(metric)
    summary = summarize_run_items(records, metric=metric)
    expected = sum(e in selected for e, _ in entry["plan"])
    return {
        "run_id": str(entry["run"].id),
        "value": summary.score_average,
        "n": summary.score_count,
        "expected_n": expected,
        "missing_n": expected - summary.item_count,
        "evaluator_version_id": binding["evaluator_version_id"] if binding else None,
        "ci95": None,
        "score_status_counts": dict(summary.score_status_counts),
        "unavailable_reason": (
            None if summary.score_count else "No assessed trials in this scope."
        ),
    }


MAX_SPLIT_GROUPS = 50
NO_SPLIT = object()  # Never equal to a split name, which is always a string.
SPLIT_MEMBERSHIP = {
    "baseline": (
        "Split membership comes from the baseline run's items; an example the baseline "
        "did not record keeps the split its own run recorded."
    ),
    "own": "Split membership comes from each run's own items.",
}


def _shared_identities(before, after, selected):
    return {
        identity
        for identity in before["plan"] & after["plan"]
        if identity[0] in selected
    }


def _metric_records(entry, metric):
    """The run's records for one shared evaluator, scored under its shared key.

    Items and pins name the run's own copy of the evaluator, and every reference
    is checked against those pins before the score takes the shared key.
    """
    local = entry["local_ids"][metric]
    return [
        replace(record, scores={metric: record.scores[local]})
        for record in _records(entry["items"], entry["local_bindings"], local)
    ]


def _split_breakdown(
    loaded,
    baseline,
    metric,
    records,
    selected,
    shared=False,
    labels_of=None,
    group_by="split",
):
    """Per-split values and deltas for one metric; a record in many splits counts in each.

    With a baseline, an example's splits are the baseline run's, so a paired delta
    never loses an example whose membership changed between runs.
    """
    names_of = labels_of or (lambda record: record.split_names)
    membership = {}
    if baseline is not None:
        for record in records[baseline]:
            membership.setdefault(str(record.example_id), names_of(record))
    buckets = {key: {} for key in loaded}
    for key, items in records.items():
        for record in items:
            splits = membership.get(str(record.example_id), names_of(record))
            for label in dict.fromkeys(splits or (NO_SPLIT,)):
                buckets[key].setdefault(label, []).append(record)
    labels = sorted({label for by in buckets.values() for label in by} - {NO_SPLIT})
    if any(NO_SPLIT in by for by in buckets.values()):
        labels.append(NO_SPLIT)
    common = {}
    if shared and baseline is not None:
        common = {
            key: _shared_identities(loaded[baseline], entry, selected)
            for key, entry in loaded.items()
            if key != baseline
        }
    groups = []
    for label in labels[:MAX_SPLIT_GROUPS]:
        per_run, versus = [], []
        for key in loaded:
            summary = summarize_run_items(buckets[key].get(label, []), metric=metric)
            per_run.append(
                {
                    "run_id": key,
                    "value": summary.score_average,
                    "n": summary.score_count,
                }
            )
        for key, entry in loaded.items():
            if baseline is None or key == baseline:
                continue
            delta, n = None, 0
            if _incompatibility(loaded[baseline], entry, metric, shared) is None:
                before, after = (
                    buckets[baseline].get(label, []),
                    buckets[key].get(label, []),
                )
                if shared:
                    keep = common[key]
                    before, after = (
                        [r for r in rows if (str(r.example_id), r.trial_number) in keep]
                        for rows in (before, after)
                    )
                compared = compare_run_items(before, after, metric=metric)
                deltas = [
                    c.score_delta for c in compared.cases if c.score_delta is not None
                ]
                n, delta = len(deltas), (_mean(deltas) if deltas else None)
            versus.append(
                {"run_id": key, "baseline_run_id": baseline, "delta": delta, "n": n}
            )
        groups.append(
            {
                "label": None if label is NO_SPLIT else label,
                "no_split": label is NO_SPLIT,
                "per_run": per_run,
                "vs_baseline": versus,
            }
        )
    source = "own" if baseline is None else "baseline"
    return {
        "group_by": group_by,
        "metric": metric,
        "groups": groups,
        "groups_total": len(labels),
        "truncated": len(labels) > MAX_SPLIT_GROUPS,
        "membership": source,
        "description": SPLIT_MEMBERSHIP[source],
    }


def _meta_labels(loaded, selected, key):
    """Example id -> (label,) for examples whose metadata `key` is a public scalar.

    An example without the key, with a non-scalar value, or under an internal key
    has no label and falls in the no-group bucket; it is never an error.
    """
    from model_hub.models.dataset_versions import DatasetVersionItem
    from model_hub.services.results_group_values import group_values

    versions = {entry["run"].dataset_version_id for entry in loaded.values()}
    labels = {}
    rows = DatasetVersionItem.no_workspace_objects.filter(
        dataset_version_id__in=versions,
        example_id__in=list(selected),
    ).values_list("example_id", "metadata")
    for example_id, metadata in rows:
        value = group_values(metadata).get(key)
        if value is not None:
            text = str(value).lower() if isinstance(value, bool) else str(value)
            labels.setdefault(str(example_id), (text,))
    return labels


def _bounded_plan(run):
    metadata = run.metadata
    envelope = (
        metadata.get("_futureagi_run_write") if isinstance(metadata, dict) else None
    )
    plan = envelope.get("plan") if isinstance(envelope, dict) else None
    identities = plan.get("identities") if isinstance(plan, dict) else None
    # The primitive uses one error for both a malformed plan and a large list.
    # Only a list that exceeds its actual bound is unavailable work; keep all
    # remaining shape/hash/identity validation in the immutable-plan primitive.
    if isinstance(identities, list) and len(identities) > MAX_RUN_ITEMS:
        raise AnalysisUnavailable(
            f"Run plan exceeds the S1 per-run bound of {MAX_RUN_ITEMS} identities."
        )
    return _plan(run)


def _bounded_items(run, plan):
    try:
        return _items(run, plan)
    except RunComparisonError as exc:
        # The pinned primitive has no typed work-bound error. Translate ONLY
        # its ceiling diagnostic; outside-plan and other integrity errors stay
        # unchanged. Boundary and corruption regressions pin this dependency.
        if str(exc) != f"run has more than {MAX_RUN_ITEMS} recorded items":
            raise RunComparisonError(
                str(exc),
                error_code=INCOMPLETE_EVIDENCE_CODE,
                run_ids=(str(run.id),),
            ) from exc
        raise AnalysisUnavailable(
            f"Run evidence exceeds the S1 per-run bound of {MAX_RUN_ITEMS} recorded items."
        ) from exc


def _metric_names(dataset, runs, metric_ids):
    """Evaluation names to show, the names the Data tab shows.

    The ids come from the authorized runs' own evaluator pins. A name is read
    only for a metric on this dataset or on one of these runs' experiments;
    any other pin keeps its key as its name.
    """
    if not metric_ids:
        return {}
    scope = Q(dataset_id=dataset.id)
    experiments = {str(run.experiment_id) for run in runs if run.experiment_id}
    if experiments:
        scope |= Q(source_id__in=experiments)
    rows = UserEvalMetric._base_manager.filter(scope, id__in=metric_ids).values_list(
        "id", "name"
    )
    return {
        str(pk): name.strip()
        for pk, name in rows
        if isinstance(name, str) and name.strip()
    }


def _binary_label(value):
    """Only explicit binary labels count; absent/blank/other values are skipped."""
    if isinstance(value, str):
        return {
            "true": True,
            "pass": True,
            "1": True,
            "false": False,
            "fail": False,
            "0": False,
        }.get(value.strip().lower())
    if type(value) in (bool, int, float) and value in (0, 1):
        return bool(value)
    return None


def _classification_labels(run, selected, column):
    """Read the captured column, never current cells or a name-based guess."""
    metadata = run.dataset_version.metadata
    columns = metadata.get("columns", {}) if isinstance(metadata, dict) else {}
    captured = isinstance(metadata, dict) and metadata.get("capture") in {
        "native-snapshot-v1",
        "http-append-v1",
    }
    source = None
    if captured and isinstance(columns, dict):
        source_of = {str(snapshot): str(source) for source, snapshot in columns.items()}
        if column not in columns and column not in source_of and run.experiment_id:
            # As in Results, an earlier-version experiment has its own copies.
            for column_map in NativeExperimentSnapshot.objects.filter(
                experiment_id=run.experiment_id,
                dataset_version_id=run.dataset_version_id,
            ).values_list("column_map", flat=True):
                if isinstance(column_map, dict):
                    for source, snapshot in column_map.items():
                        source_of.setdefault(str(snapshot), str(source))
        source = column if column in columns else source_of.get(column)
    try:
        source = str(UUID(source)) if source is not None else None
    except (ValueError, TypeError, AttributeError):
        source = None
    if (
        source is None
        or source not in columns
        or not Column.all_objects.filter(
            id=source,
            dataset_id=run.dataset_version.dataset_id,
        ).exists()
    ):
        raise ValidationError(
            {
                "expected_column_id": "Expected column must belong to the run's dataset version.",
            }
        )
    rows = DatasetVersionItem.no_workspace_objects.filter(
        dataset_version=run.dataset_version,
        example_id__in=selected,
        deleted=False,
    ).values_list("example_id", f"input__values__{source}")
    return {str(example): _binary_label(value) for example, value in rows}


def _classification(entry, metric, records, expected_n, column):
    """One observation per planned example/trial, consistent with the Summary."""
    counts = dict.fromkeys(("tp", "fp", "tn", "fn"), 0)
    for record in records:
        score = record.scores.get(metric, {})
        label = entry["labels"].get(str(record.example_id))
        if (
            record.status != "completed"
            or score.get("status") != "assessed"
            or label is None
        ):
            continue
        predicted = _binary_label(score.get("value"))
        if predicted is not None:
            key = ("t" if predicted == label else "f") + ("p" if predicted else "n")
            counts[key] += 1
    tp, fp, tn, fn = (counts[key] for key in ("tp", "fp", "tn", "fn"))
    used = sum(counts.values())
    return {
        "expected_column_id": column,
        **counts,
        "n_used": used,
        "n_skipped": expected_n - used,
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / (tp + fn) if tp + fn else None,
        "f1": 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else None,
        "accuracy": (tp + tn) / used if used else None,
    }


def build_analysis(dataset, runs, selection, query):
    """Caller must authorize all runs first. No writes or read-side backfill."""
    if not 1 <= len(runs) <= 8:
        raise ValidationError("Select 1-8 distinct runs.")
    loaded = {}
    incomplete_run_ids = []
    last_write_error = None
    for run in runs:
        wrong_dataset = run.dataset_version.dataset_id != dataset.id
        too_many = (
            not isinstance(run.evaluator_versions, list)
            or len(run.evaluator_versions) > 64
        )
        if (wrong_dataset or too_many) and incomplete_run_ids:
            # An earlier run already refused for incomplete evidence; that is
            # the first failure, so it decides the answer, as it always did.
            break
        if wrong_dataset:
            raise RunComparisonError("Run is not on the selected dataset")
        if too_many:
            raise AnalysisUnavailable("Evaluator bindings exceed the S1 read bound.")
        try:
            plan = _bounded_plan(run)
            local_bindings = _bindings(run)
            keys = comparison_keys(run)
            signature = comparison_signature(run)
        except RunWriteError as exc:
            incomplete_run_ids.append(str(run.id))
            last_write_error = exc
            continue
        except Exception:
            # Any other failure after an incomplete run keeps the earlier,
            # first failure's answer (incomplete evidence), as it always did.
            if incomplete_run_ids:
                break
            raise
        # Each experiment has its own copy of an evaluator, so runs are compared
        # by the shared key and settings their pins were sealed with.
        loaded[str(run.id)] = {
            "run": run,
            "plan": plan,
            "bindings": {keys[local]: pin for local, pin in local_bindings.items()},
            "local_bindings": local_bindings,
            "local_ids": {keys[local]: local for local in local_bindings},
            "signature": signature,
        }
    if incomplete_run_ids:
        raise RunComparisonError(
            "Immutable run evidence is incomplete or incompatible with analysis.",
            error_code=INCOMPLETE_EVIDENCE_CODE,
            run_ids=tuple(incomplete_run_ids),
        ) from last_write_error
    if len(loaded) != len(runs):
        raise ValidationError("Run IDs must be unique.")
    union = {example for entry in loaded.values() for example, _ in entry["plan"]}
    if selection.get("complete") is not True:
        raise AnalysisUnavailable(
            "The shared selector did not provide the full filtered population."
        )
    raw_ids = selection.get("example_ids")
    if not isinstance(raw_ids, (list, tuple)) or len(raw_ids) > MAX_ITEMS:
        raise AnalysisUnavailable("Invalid or oversized selected population.")
    if any(not isinstance(value, str) for value in raw_ids):
        raise AnalysisUnavailable("Selected example identities must be strings.")
    selected = set(raw_ids)
    if len(selected) != len(raw_ids) or not selected <= union:
        raise AnalysisUnavailable(
            "Selected identities are duplicated or outside the immutable plans."
        )
    if type(selection.get("examples_total")) is not int or selection[
        "examples_total"
    ] != len(union):
        raise AnalysisUnavailable(
            "Shared population count does not match the immutable plan union."
        )
    scored = [set(entry["bindings"]) for entry in loaded.values()]
    every_metric = sorted(set().union(*scored))
    # Runs may score different evaluators. Compare on the ones every selected run
    # pins; the rest are reported in ``unshared_evaluators``, never compared.
    metric_ids = sorted(set.intersection(*scored))
    if every_metric and not metric_ids:
        raise RunComparisonError(
            "The selected runs share no evaluator, so there is nothing to compare."
        )
    plan_count = sum(len(entry["plan"]) for entry in loaded.values())
    if (
        len(metric_ids) > 64
        or plan_count > MAX_ITEMS
        or plan_count * len(metric_ids) > MAX_METRIC_ITEMS
    ):
        raise AnalysisUnavailable(
            "Complete analysis exceeds the S1 work bound; narrow the run set."
        )
    # A caller may also name a run's own copy of a shared evaluator.
    shared_key = {
        local: key
        for entry in loaded.values()
        for key, local in entry["local_ids"].items()
    }
    query = {
        **query,
        **{
            field: shared_key.get(query[field], query[field])
            for field in ("bmetric", "wmetric")
            if query.get(field) is not None and query[field] not in metric_ids
        },
    }
    for field in ("bmetric", "wmetric"):
        if query.get(field) is not None and query[field] not in metric_ids:
            raise ValidationError({field: "Metric is not pinned in the selected runs."})
    baseline = query.get("baseline")
    if baseline == "none" or len(runs) < 2:
        baseline = None
    elif baseline is None:
        baseline = str(runs[0].id)
    if baseline is not None and baseline not in loaded:
        raise ValidationError({"baseline": "Baseline must be a selected run."})
    candidate = str(query["cand"]) if query.get("cand") else None
    if candidate is not None and (
        candidate not in loaded or candidate == baseline or baseline is None
    ):
        raise ValidationError(
            {"cand": "Candidate must be a selected non-baseline run with a baseline."}
        )
    if baseline and candidate is None:
        candidate = next(key for key in loaded if key != baseline)
    column = query.get("expected_column_id")
    column = str(column) if column is not None else None
    for entry in loaded.values():
        if column is not None:
            entry["labels"] = _classification_labels(
                entry["run"],
                {e for e, _ in entry["plan"] if e in selected},
                column,
            )
        entry["items"] = [
            item
            for item in _bounded_items(entry["run"], entry["plan"])
            if str(item.example_id) in selected
        ]
    descriptors = []
    for run_id, entry in loaded.items():
        run = entry["run"]
        planned = sum(e in selected for e, _ in entry["plan"])
        name = run.metadata.get("name") if isinstance(run.metadata, dict) else None
        descriptors.append(
            {
                "run_id": run_id,
                "dataset_id": str(dataset.id),
                "experiment_id": str(run.experiment_id) if run.experiment_id else None,
                "dataset_version_id": str(run.dataset_version_id),
                "task_kind": run.task_kind,
                "label": run_label(run.ordinal) or run_id,
                "name": name if isinstance(name, str) else None,
                "status": run.status,
                "planned_trials": planned,
                "recorded_trials": len(entry["items"]),
                "missing_trials": planned - len(entry["items"]),
            }
        )
    ops, cost_totals = build_ops(
        loaded, baseline, selected, query.get("overlap") == "shared"
    )
    for descriptor in descriptors:
        price = cost_totals[descriptor["run_id"]]
        descriptor["cost_total"] = price["total"]
        descriptor["cost_n"] = price["n"]
        descriptor["cost_expected_n"] = price["expected_n"]
    local_names = _metric_names(dataset, runs, set(shared_key))
    names = {
        shared_key[local]: name
        for local, name in sorted(local_names.items(), reverse=True)
    }
    unshared = [
        {
            "key": metric,
            "name": names.get(metric, metric),
            "scored_run_ids": [
                key for key, entry in loaded.items() if metric in entry["bindings"]
            ],
            "missing_run_ids": [
                key for key, entry in loaded.items() if metric not in entry["bindings"]
            ],
        }
        for metric in every_metric
        if metric not in metric_ids
    ]
    metrics, verdicts, groups = [], [], []
    breakdown = None
    primary = query.get("bmetric") or (metric_ids[0] if metric_ids else None)
    for metric in metric_ids:
        records = {key: _metric_records(entry, metric) for key, entry in loaded.items()}
        group_by = query.get("group_by", "none")
        if group_by.startswith("meta:") and metric == primary:
            by_example = _meta_labels(loaded, selected, group_by[5:])
            breakdown = _split_breakdown(
                loaded,
                baseline,
                metric,
                records,
                selected,
                query.get("overlap") == "shared",
                labels_of=lambda record, by=by_example: by.get(
                    str(record.example_id), ()
                ),
                group_by=group_by,
            )
        elif group_by == "split" and metric == primary:
            breakdown = _split_breakdown(
                loaded,
                baseline,
                metric,
                records,
                selected,
                query.get("overlap") == "shared",
            )
        pins = [
            entry["bindings"][metric]
            for entry in loaded.values()
            if metric in entry["bindings"]
        ]
        directions = [pinned_metric_direction(pin) for pin in pins]
        thresholds = [_finite(pin.get("pass_threshold")) for pin in pins]
        direction = (
            directions[0]
            if all(type(d) is bool and d == directions[0] for d in directions)
            else None
        )
        threshold = (
            thresholds[0] if all(t == thresholds[0] for t in thresholds) else None
        )
        comparisons = (
            []
            if baseline is None
            else [
                _comparison(
                    loaded[baseline],
                    entry,
                    metric,
                    records,
                    selected,
                    query.get("overlap") == "shared",
                )
                for key, entry in loaded.items()
                if key != baseline
            ]
        )
        metrics.append(
            {
                "key": metric,
                "name": names.get(metric, metric),
                "family": "eval",
                "aggregation": "assessed_trial_mean",
                "denominator_unit": "example_trial",
                "higher_is_better": direction,
                "pass_threshold": threshold,
                "per_run": [
                    _value(entry, metric, records[key], selected)
                    for key, entry in loaded.items()
                ],
                "vs_baseline": comparisons,
            }
        )
        if column is not None:
            for key, value in zip(loaded, metrics[-1]["per_run"], strict=False):
                pin = loaded[key]["bindings"].get(metric, {})
                output = _external(pin).get("output_type") or pin.get(
                    "output_type_normalized"
                )
                if output in PASS_FAIL_OUTPUTS:
                    value["classification_summary"] = _classification(
                        loaded[key],
                        metric,
                        records[key],
                        value["expected_n"],
                        column,
                    )
        for pair in comparisons:
            verdicts.append(
                {
                    "run_id": pair["run_id"],
                    "baseline_run_id": baseline,
                    "metric": metric,
                    "status": "observed_difference"
                    if pair["delta"] is not None
                    else "unavailable",
                    "delta": pair["delta"],
                    "n": pair["n"],
                    "significant": None,
                    "reason": pair["availability"]["reason"]
                    or "Observed mean candidate-minus-baseline delta on paired assessed trials; no significance claim.",
                }
            )
        if query.get("include") == "root_causes":
            for key, entry in loaded.items():
                group = observed_failure_group(
                    key, metric, records[key], entry["bindings"].get(metric, {})
                )
                if group is not None:
                    groups.append(group)
    root = root_cause_projection(
        groups, requested=query.get("include") == "root_causes"
    )
    unavailable = {
        "uncertainty": availability(
            "Confidence intervals, p-values and significance are not estimated in S1."
        ),
        "candidate": availability(
            "Candidate is explicit or the first selected non-baseline run, not a ranked winner."
        ),
        "root_causes": root["availability"],
        "ops": availability(
            "No latency, token or price figures are stored for these runs."
        ),
        "actions": availability(
            "Choose winner, rescore and download need verified canonical-to-native mappings; use classic pages."
        ),
    }
    for field in ("preference", "human", "agent", "worklist", "breakdown"):
        unavailable[field] = availability(
            f"{field.replace('_', ' ').capitalize()} evidence is not available in this S1 adapter."
        )
    if ops is not None:
        unavailable["ops"] = availability(None)
    if breakdown is not None:
        unavailable["breakdown"] = availability(None)
    return {
        "dataset_id": str(dataset.id),
        "running": any(run.status in {"draft", "queued", "running"} for run in runs),
        "runs": descriptors,
        "metrics": metrics,
        "unshared_evaluators": unshared,
        "verdicts": verdicts,
        "baseline_run_id": baseline,
        "baseline_label": next(
            (r["label"] for r in descriptors if r["run_id"] == baseline), None
        ),
        "candidate_run_id": candidate,
        "examples_in_view": len(selected),
        "examples_total": len(union),
        "scope": {"population": "full_filtered_plan", "complete": True},
        "default_evals": [],
        "preference": None,
        "human": None,
        "agent": None,
        "worklist": None,
        "breakdown": breakdown,
        "ops": ops,
        "breakdown_options": ["split"] if breakdown is not None else [],
        "pattern": root["pattern"],
        "root_causes": root["root_causes"],
        "observed_failures": root["observed_failures"],
        "availability": unavailable,
    }
