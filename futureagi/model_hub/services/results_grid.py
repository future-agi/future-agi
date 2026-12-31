"""Grid and full-row projections, with explicit missing evidence and bounds."""

import json
from collections import Counter
from math import fsum, isfinite, ldexp, sqrt
from typing import Any

from rest_framework.renderers import JSONRenderer

from model_hub.services.experiment_run_writes import same_dataset_snapshot
from model_hub.services.results_catalog import (
    ResultsReadError,
    metric_definitions,
    metric_shape,
    project_run,
)
from model_hub.services.results_group_values import group_values, metadata_summary
from model_hub.services.results_ops import _tokens
from model_hub.services.results_root_causes import (
    PASS_FAIL_OUTPUTS,
    pinned_pass_rule,
    pinned_score_passes,
)
from model_hub.services.row_failures import coded_message
from model_hub.services.trial_reducers import reducer_key
from tracer.utils.trace_ids import stored_trace_id

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
# A grid cell's stored failure reason; keeps a large failed run under the bound.
MAX_CELL_EXPLANATION = 2000
# The part of a long output a grid cell carries; the full row has all of it.
MAX_CELL_OUTPUT_BYTES = 4096
# The largest n "at least n of the row's tries passing" is served for.
AT_LEAST_MAX = 100
# A try that ran and failed to give an answer: it errored, or its
# infrastructure failed.
FAILED_TRIES = frozenset({"error", "infra"})
_Z = 1.96


def assessed_scores(refs, bindings):
    result = {}
    if not isinstance(refs, list):
        raise ResultsReadError("Score evidence is malformed")
    for ref in refs:
        if not isinstance(ref, dict):
            raise ResultsReadError("Score evidence is malformed")
        key = str(ref.get("metric_id", ""))
        pin = bindings.get(key)
        version = ref.get("evaluator_version_id", ref.get("version_id"))
        if key in result or not pin or str(version) != pin["evaluator_version_id"]:
            raise ResultsReadError("Score evidence does not match the pinned evaluator")
        value = ref.get("value", ref.get("score"))
        status = ref.get("status", "not_assessed")
        finite = type(value) in (bool, int, float) and isfinite(value)
        if status == "assessed" and not finite:
            status, value = "invalid", None
        if status != "assessed":
            value = None
        passed = pinned_score_passes(value, pin) if status == "assessed" else None
        result[key] = {
            "value": value,
            "status": status,
            "passed": passed,
            "evaluator_version_id": str(version),
            "explanation": ref.get("explanation"),
            "reason": ref.get("reason"),
        }
        # The picked labels (picked_labels) and the evaluator's own trace, only
        # for a score that recorded them.
        display, trace_id = ref.get("display"), ref.get("trace_id")
        if status == "assessed" and isinstance(display, str) and display.strip():
            result[key]["display"] = display
        if isinstance(trace_id, str) and trace_id.strip():
            result[key]["eval_trace_id"] = stored_trace_id(trace_id)
    for key, pin in bindings.items():
        result.setdefault(
            key,
            {
                "value": None,
                "passed": None,
                "status": "not_assessed",
                "evaluator_version_id": pin["evaluator_version_id"],
                "explanation": None,
            },
        )
    return result


def trial_record(item, number, run, bindings):
    if item is None:
        active = run.status in {"draft", "queued", "running"}
        return {
            "trial_number": number,
            "status": "queued" if active else "not_reached",
            "output": None,
            "error": None,
            "scores": {},
            "cost_usd": None,
            "wall_ms": None,
            "cost": None,
            "latency_ms": None,
            "tokens": None,
            "trace_id": None,
            "result_id": None,
            "carried": False,
            "availability": "No recorded attempt",
        }
    meta = item.metadata if isinstance(item.metadata, dict) else {}
    err = item.error if isinstance(item.error, dict) else {}
    status = item.status
    if status == "pending":
        status = "queued"
    elif status == "failed" or (status == "completed" and item.error is not None):
        status = "infra" if err.get("kind") in {"infra", "infrastructure"} else "error"
    elif status == "skipped":
        status = "stopped" if err.get("kind") == "stopped_at_cap" else "not_reached"
    scores = assessed_scores(item.score_refs, bindings)
    # A failed execution cannot gain an assessed-success score from a stray ref.
    if status != "completed":
        scores = {
            key: {**score, "value": None, "passed": None, "status": "not_assessed"}
            for key, score in scores.items()
        }
        for score in scores.values():
            score.pop("display", None)
    return {
        "trial_number": number,
        "status": status,
        "output": item.output,
        "error": item.error,
        "scores": scores,
        "cost_usd": item.cost,
        "wall_ms": item.latency_ms,
        "cost": item.cost,
        "latency_ms": item.latency_ms,
        "tokens": _tokens(item.token_usage),
        # Runs record OpenTelemetry's 32 hex digits; trace views use the
        # span store's dashed form of the same id.
        "trace_id": stored_trace_id(item.trace_id),
        "result_id": str(item.id),
        "carried": meta.get("carried") is True,
        "availability": None,
    }


def mean(values):
    """The mean of the finite values; None without one. While their plain sum
    is a finite float it is the sum divided, as before. Past the largest float
    the values are scaled down by a power of two that keeps every partial sum
    in range, averaged, kept between the smallest and largest value (where
    the mean lies, whatever the rounding) and scaled back, so it stays finite."""
    nums = [v for v in values if type(v) in (bool, int, float) and isfinite(v)]
    if not nums:
        return None
    total = sum(nums)
    if not isinstance(total, float) or isfinite(total):
        return total / len(nums)
    shift = len(nums).bit_length() + 1
    scaled = fsum(ldexp(v, -shift) for v in nums) / len(nums)
    low, high = ldexp(min(nums), -shift), ldexp(max(nums), -shift)
    return ldexp(min(max(scaled, low), high), shift)


def _midpoint(low, high):
    """Halfway between two finite numbers: their sum halved, as before,
    while that sum is a finite float (a sum of whole numbers is exact).
    Past the largest float both have the same sign and are large, so
    halving each first is exact and cannot overflow."""
    total = low + high
    if not isinstance(total, float) or isfinite(total):
        return total / 2
    return low / 2 + high / 2


def median(values):
    """The middle value (halfway between the two middle ones for an even
    count), of the finite values only; None without one."""
    nums = sorted(v for v in values if type(v) in (bool, int, float) and isfinite(v))
    if not nums:
        return None
    middle = len(nums) // 2
    return nums[middle] if len(nums) % 2 else _midpoint(nums[middle - 1], nums[middle])


def _finite(values):
    return [v for v in values if type(v) in (bool, int, float) and isfinite(v)]


def lowest(values):
    """The smallest finite value; None without one."""
    nums = _finite(values)
    return min(nums) if nums else None


def highest(values):
    """The largest finite value; None without one."""
    nums = _finite(values)
    return max(nums) if nums else None


def failed_try_message(trials):
    """The first failed try's coded sentence; None when no failed try has a
    code. The grid's cells render it as given, so it is only ever a sentence
    a code chose (row_failures), never a stored text or object."""
    for t in trials:
        if t["status"] in ("error", "infra"):
            message = coded_message(t.get("error"))
            if message:
                return message
    return None


def first_failure_message(evidence):
    """A run's first failed try's coded sentence, in example and trial order;
    None when no failed try has a code."""
    for _, item in sorted(evidence.items(), key=lambda pair: pair[0]):
        if item.status == "failed" or (
            item.status == "completed" and item.error is not None
        ):
            message = coded_message(item.error)
            if message:
                return message
    return None


def failed_scores(evidence):
    """What a run that answered is missing, as progress keys: how many scores
    its evaluators failed to give, and the usage refusal that is the reason
    most often (None for any other: a stored text may be raw, and only the
    cell's own read shows it). Empty for a run that is missing none."""
    from tfc.utils.error_codes import get_error_message

    refusals = {
        get_error_message("RATE_LIMIT_REACHED"),
        get_error_message("INSUFFICIENT_CREDITS"),
    }
    reasons = [
        ref.get("explanation")
        for item in evidence.values()
        if item.status == "completed"
        and item.error is None
        and isinstance(item.score_refs, list)
        for ref in item.score_refs
        if isinstance(ref, dict) and ref.get("status") == "error"
    ]
    if not reasons:
        return {}
    told = Counter(
        r.strip() for r in reasons if isinstance(r, str) and r.strip() in refusals
    )
    common = told.most_common(1)
    return {
        "scores_failed": len(reasons),
        "scores_failed_reason": common[0][0] if common else None,
    }


def result_cell(trials):
    states = {t["status"] for t in trials}
    state = next(
        (
            s
            for s in ("running", "queued", "infra", "error", "stopped", "not_reached")
            if s in states
        ),
        "completed",
    )
    keys = {key for t in trials for key in t["scores"]}
    scores = {}
    for key in sorted(keys):
        known = [
            t["scores"][key]
            for t in trials
            if key in t["scores"] and t["scores"][key]["status"] == "assessed"
        ]
        scores[key] = {
            "value": mean([v["value"] for v in known]),
            "n": len(known),
            "status": "assessed" if known else "not_assessed",
            "rule": "assessed_trial_mean",
            "total_trials": len(trials),
            # Tries whose evaluator ran and failed, so the cell can say so.
            "error_trials": sum(
                1 for t in trials if t["scores"].get(key, {}).get("status") == "error"
            ),
        }
        # Preserve each try's verdict; the numeric mean is not a verdict.
        scores[key]["trials"] = [t["scores"].get(key, {}).get("passed") for t in trials]
        # The picked labels name the cell only when every scored try picked them.
        labels = {score.get("display") for score in known}
        if len(labels) == 1 and None not in labels:
            scores[key]["display"] = labels.pop()
        # A cell no try scored carries its first failed try's
        # stored reason, as stored (bounded here; the full row keeps it whole).
        stored = next(
            (
                t["scores"][key].get("explanation")
                for t in trials
                if t["scores"].get(key, {}).get("status") == "error"
                and isinstance(t["scores"][key].get("explanation"), str)
                and t["scores"][key]["explanation"].strip()
            ),
            None,
        )
        if stored and not known:
            scores[key]["explanation"] = stored[:MAX_CELL_EXPLANATION]
        # Why no try was scored, as the evaluator's own code for it.
        reasons = [t["scores"].get(key, {}).get("reason") for t in trials]
        if not known and any(reasons):
            scores[key]["reason"] = next(filter(None, reasons))
    completed = [t for t in trials if t["status"] == "completed"]
    first = completed[0] if completed else (trials[0] if trials else {})
    cost = (
        sum(t["cost_usd"] for t in trials)
        if trials and all(t["cost_usd"] is not None for t in trials)
        else None
    )
    return {
        "status": state,
        "output": first.get("output"),
        "scores": scores,
        "error": failed_try_message(trials),
        "output_trial_number": first.get("trial_number"),
        "result_id": first.get("result_id"),
        "trials": len(trials),
        "trials_detail": trials,
        "trace_ids": [t["trace_id"] for t in trials],
        "trace_summary": [
            {
                "status": t["status"],
                "trial_number": t["trial_number"],
                "carried": t["carried"],
            }
            for t in trials
        ],
        "cost_usd": cost,
        "cost": cost,
        "latency_ms": mean([t["wall_ms"] for t in trials]),
        "tokens": (
            sum(t["tokens"] for t in trials)
            if trials and all(t.get("tokens") is not None for t in trials)
            else None
        ),
        "carried": any(t["carried"] for t in trials),
    }


def native_example_view(selection):
    """Read a native experiment's examples by column name, with Expected.

    A native experiment stores each example as {"values": {<source column id>:
    value}} and no expected (native_run_binding.persist_snapshot_identity).
    The runner reads that stored shape, so it stays as it is. This read names
    each value by its captured column and shows the experiment's Expected
    answers column (its column_id) as Expected instead of as an input. The
    create and edit paths point column_id at the snapshot copy of the column,
    so it is read by the source column id it was copied from.
    Returns None when the selection is not one native capture.
    """
    from model_hub.models.dataset_versions import DatasetVersion
    from model_hub.models.develop_dataset import Column
    from model_hub.models.experiments import ExperimentsTable

    # Each experiment captures its own version. Versions with the same rows read
    # through the first run's one, which is where the examples come from.
    first = selection.runs[0]
    version_ids = {getattr(run, "dataset_version_id", None) for run in selection.runs}
    if None in version_ids or (
        len(version_ids) != 1
        and not all(same_dataset_snapshot(first, run) for run in selection.runs)
    ):
        return None
    version = (
        DatasetVersion.no_workspace_objects.filter(pk=first.dataset_version_id)
        .only("id", "metadata")
        .first()
    )
    meta = (
        version.metadata
        if version is not None and isinstance(version.metadata, dict)
        else {}
    )
    columns = meta.get("columns")
    capture = meta.get("capture")
    if capture not in {"native-snapshot-v1", "http-append-v1"} or not isinstance(
        columns, dict
    ):
        return None
    if capture == "http-append-v1":
        from model_hub.models.native_experiment_runs import NativeRunBinding
        from model_hub.services.native_run_binding import validate_run_references

        bindings = NativeRunBinding.objects.filter(run__in=selection.runs)
        if bindings.count() != len(selection.runs):
            return None
        for binding in bindings:
            validate_run_references(
                binding, binding.run, selection.dataset, retired_ok=True
            )
            if columns != binding.snapshot.column_map or meta.get("snapshot_id") != str(
                binding.snapshot_id
            ):
                return None
    names = {
        str(pk): name
        for pk, name in Column.no_workspace_objects.filter(
            id__in=[str(v) for v in columns.values()]
        ).values_list("id", "name")
    }
    labels = {
        str(source): names.get(str(snapshot)) for source, snapshot in columns.items()
    }
    experiment_ids = {
        run.experiment_id
        for run in selection.runs
        if getattr(run, "experiment_id", None)
    }
    picked = (
        set(
            ExperimentsTable.no_workspace_objects.filter(
                id__in=experiment_ids
            ).values_list("column_id", flat=True)
        )
        if experiment_ids
        else set()
    )
    # A snapshot column reads as the source column the stored values use; a
    # source column id (older experiments) stays as it is.
    source_of = {str(snapshot): str(source) for source, snapshot in columns.items()}
    if {str(cid) for cid in picked if cid is not None} - set(source_of) - set(labels):
        # An experiment created on an earlier version shares the version
        # another experiment saved, whose columns name that experiment's
        # copies; its own copy is read through its own snapshot's map.
        from model_hub.models.native_experiment_runs import NativeExperimentSnapshot

        for column_map in NativeExperimentSnapshot.objects.filter(
            experiment_id__in=experiment_ids
        ).values_list("column_map", flat=True):
            if isinstance(column_map, dict):
                for source, snapshot in column_map.items():
                    source_of.setdefault(str(snapshot), str(source))
    # Each experiment's pick, read as a source column; one column when they agree.
    resolved = {
        None if cid is None else source_of.get(str(cid), str(cid)) for cid in picked
    }
    expected_id = (
        next(iter(resolved)) if len(resolved) == 1 and None not in resolved else None
    )
    no_column = picked == {None}
    order = {
        str(cid): i
        for i, cid in enumerate(getattr(selection.dataset, "column_order", None) or [])
    }

    def label(key, taken):
        name = labels.get(key) or key
        return f"{name} ({key})" if name in taken else name

    def view(example):
        stored = example.input
        if (
            example.expected is not None
            or not isinstance(stored, dict)
            or set(stored) != {"values"}
            or not isinstance(stored["values"], dict)
        ):
            return example.input, {"value": example.expected}
        values = stored["values"]
        inputs = {}
        for key in sorted(values, key=lambda k: order.get(k, len(order))):
            if key != expected_id:
                inputs[label(key, inputs)] = values[key]
        if expected_id is not None and expected_id in labels:
            # "primary" names the expected column, as every reader expects
            # (the row drawer's Compare tab, the Output diff, export).
            name = label(expected_id, {})
            value = values.get(expected_id)
            # A blank or missing expected cell is no expected value, as for
            # any row; the experiment still has its expected column, so the
            # row drawer says "No expected value", not "no reference column".
            if value is None or (isinstance(value, str) and not value.strip()):
                return inputs, {"value": None, "primary": name}
            return inputs, {"value": {name: value}, "primary": name}
        if no_column:
            return inputs, {"value": None, "reason": "no_reference_column"}
        return inputs, {"value": None}

    return view


def build_rows(selection):
    rows = []
    view = native_example_view(selection) if selection.runs else None
    for index, example in enumerate(selection.examples):
        eid = str(example.example_id)
        position = selection.row_places.get(eid, index)
        results = {}
        for run in selection.runs:
            rid = str(run.id)
            numbers = selection.trial_numbers[rid][eid]
            trials = [
                trial_record(
                    selection.items.get((rid, eid, n)), n, run, selection.bindings[rid]
                )
                for n in numbers
            ]
            results[rid] = result_cell(trials)
        inputs, expected = (
            view(example) if view else (example.input, {"value": example.expected})
        )
        meta_dict = example.metadata if isinstance(example.metadata, dict) else {}
        legacy_row_id = (
            str(example.legacy_row_id)
            if getattr(example, "legacy_row_id", None)
            else (
                str(meta_dict.get("legacy_row_id") or meta_dict.get("row_id"))
                if (meta_dict.get("legacy_row_id") or meta_dict.get("row_id"))
                else None
            )
        )
        rows.append(
            {
                "example_id": eid,
                # row_id carries the legacy dataset Row ID (matching legacy_row_id).
                "row_id": legacy_row_id,
                "legacy_row_id": legacy_row_id,
                "row_order": position,
                "row_label": example.external_id or str(position + 1),
                "inputs": inputs,
                "expected": expected,
                "values": inputs if isinstance(inputs, dict) else {"input": inputs},
                "metadata": example.metadata,
                "group_values": group_values(example.metadata),
                "results": results,
            }
        )
    from model_hub.services.results_feedback import project_feedback

    project_feedback(rows, selection.runs)
    return rows


def progress_by_run(runs, *, items=None):
    """Example counters from planned terminal/assessed trials, never claims.

    Raw trial counts stay in counts/recorded; the FE progress readers count
    examples. A row is done only after every planned trial is terminal, and
    scored only after every pinned evaluator assessed every successful trial.
    """
    from model_hub.models.experiments import ExperimentRunItem
    from model_hub.services.experiment_run_writes import RunWriteError, _planned
    from model_hub.services.persisted_run_comparison import _bindings
    from model_hub.services.results_catalog import bounded_list

    if items is None:
        items = bounded_list(
            ExperimentRunItem.no_workspace_objects.filter(
                run_id__in=[run.id for run in runs], deleted=False
            ).only(
                "run_id", "example_id", "trial_number", "status", "error", "score_refs"
            ),
            ("error", "score_refs"),
        )
    grouped = {str(run.id): {} for run in runs}
    for item in items:
        rid = str(item.run_id)
        if rid in grouped:
            identity = (str(item.example_id), item.trial_number)
            if identity in grouped[rid]:
                raise ResultsReadError("Recorded progress duplicates the pinned plan")
            grouped[rid][identity] = item
    result = {}
    statuses = {
        "draft": "NotStarted",
        "queued": "Queued",
        "running": "Running",
        "completed": "Completed",
        "failed": "Failed",
        "cancelled": "Cancelled",
    }
    for run in runs:
        rid = str(run.id)
        evidence = grouped[rid]
        status = (
            "PartialCompleted"
            if run.status == "partial" and run.completed_at is not None
            else statuses.get(run.status, run.status)
        )
        progress = {
            "status": status,
            "unit": "examples",
            "total": None,
            "done": None,
            "scored": None,
            "errors": None,
            "recorded": len(evidence),
            "recorded_unit": "trials",
            # Lifted to the run's own first_error by project_run.
            "first_error": first_failure_message(evidence),
            **failed_scores(evidence),
        }
        result[rid] = progress
        try:
            plan = _planned(run)
        except RunWriteError:
            progress["availability"] = "Immutable run plan unavailable"
            continue
        if not set(evidence) <= plan:
            raise ResultsReadError("Recorded progress is outside the pinned plan")
        pins = _bindings(run)
        examples = {}
        for eid, number in plan:
            examples.setdefault(eid, []).append(evidence.get((eid, number)))
        done = scored = errors = 0
        for trials in examples.values():
            terminal = all(
                t is not None and t.status in {"completed", "failed", "skipped"}
                for t in trials
            )
            done += int(terminal)
            errors += int(
                any(
                    t is not None
                    and (
                        t.status == "failed"
                        or (t.status == "completed" and t.error is not None)
                    )
                    for t in trials
                )
            )
            assessed = bool(pins) and all(
                t is not None
                and t.status == "completed"
                and t.error is None
                and all(
                    s["status"] == "assessed"
                    for s in assessed_scores(t.score_refs, pins).values()
                )
                for t in trials
            )
            scored += int(assessed)
        progress.update(
            total=len(examples),
            done=done,
            scored=scored,
            errors=errors,
            trial_total=len(plan),
            availability=None,
        )
    return result


def tries_per_row(numbers):
    """The most tries a row of a run's plan holds ({example id: trial
    numbers}); 1 for a plan with none."""
    return max((len(trials) for trials in numbers.values()), default=0) or 1


def wilson_interval(rate, n):
    """The Wilson 95% interval of a share of n rows, [low, high]; None
    without rows, or when the rate is not a share (outside 0..1). The same
    interval the page draws for a share."""
    if (
        rate is None
        or n <= 0
        or type(rate) not in (bool, int, float)
        or not isfinite(rate)
        or not 0 <= rate <= 1
    ):
        return None
    z2 = _Z * _Z
    denominator = 1 + z2 / n
    centre = (rate + z2 / (2 * n)) / denominator
    half = (_Z / denominator) * sqrt(rate * (1 - rate) / n + z2 / (4 * n * n))
    return [max(0.0, centre - half), min(1.0, centre + half)]


def mean_interval(values):
    """Mean +/- 1.96 sd / sqrt(n) of row values (sample sd), [low, high];
    None for fewer than 2 rows, or when the values are too large for it to
    be a finite number. The same interval the page draws for a mean."""
    if len(values) < 2:
        return None
    average = mean(values)
    # A product, not a power: a float power past the float range raises,
    # a product becomes inf and is caught below.
    spread = sum((v - average) * (v - average) for v in values)
    if not isfinite(spread):
        return None
    half = _Z * sqrt(spread / (len(values) - 1)) / sqrt(len(values))
    low, high = average - half, average + half
    return [low, high] if isfinite(low) and isfinite(high) else None


def row_tries(trials, key, binary=False):
    """One row's tries on a metric, read for the per-try aggregates.

    Returns (values, judged, tried):
    values  the metric's assessed value on each try it scored;
    judged  the verdict (True/False) of each scored try the run's pass rule
            gave one;
    tried   judged, plus a failed verdict for each try that errored or whose
            infrastructure failed: a try that did not pass did not pass.
    A try still queued or running, never reached, stopped, or not scored is
    in none of them. With `binary` (a pass/fail evaluation), an assessed
    value other than 0 or 1 is no pass/fail evidence: that try is unknown,
    in none of them either, whatever verdict it carries.
    """
    values, judged, tried = [], [], []
    for trial in trials:
        status = trial.get("status")
        if status in FAILED_TRIES:
            tried.append(False)
            continue
        if status != "completed":
            continue
        score = (trial.get("scores") or {}).get(key) or {}
        value = score.get("value")
        if (
            score.get("status") != "assessed"
            or type(value) not in (bool, int, float)
            or not isfinite(value)
            or (binary and value not in (0, 1))
        ):
            continue
        values.append(float(value))
        passed = score.get("passed")
        if type(passed) is bool:
            judged.append(passed)
            tried.append(passed)
    return values, judged, tried


def _share_of(rows):
    value = mean(rows)
    return {"value": value, "n": len(rows), "ci95": wilson_interval(value, len(rows))}


def per_try_aggregates(rows, run_id, key, binding, k):
    """A run's per-try aggregates of one metric, over the rows in view.

    Each row's tries become one value, and the run's number is the mean of
    its rows' values, like the mean of the assessed values:
    mode        the most common verdict of the row's scored tries (1 pass,
                0 fail; a tie is a fail)
    max         the best assessed value of the row's tries
    median      the middle of the row's assessed values, an errored try as 0
                (the page's Median is the middle of the rows' values instead)
    pass_at_k   1 when at least one of the row's tries passed
    pass_hat_k  1 when every one of the row's tries passed; each row is read
                against its own planned tries, so a row with a try that did
                not count (still running, not scored, unknown) is left out
    at_least:n  1 when at least n of the row's tries passed, n from 1 to k
    Errored and infrastructure-failed tries count as failed tries for
    pass_at_k, pass_hat_k and at_least (row_tries). A row none of whose tries
    counts is left out. An evaluation with no pass/fail rule has no verdicts:
    only max and median have a value. On a pass/fail evaluation an assessed value other
    than 0 or 1 is unknown for every one of them. `k` is the most tries a
    row of the run holds.
    Each entry is {value, n (rows counted), ci95}: a share carries its
    Wilson interval, the best value of a score its mean interval.
    """
    binding = binding or {}
    has_rule = pinned_pass_rule(binding)
    # The shape the interval of Best reads, and the type the verdicts read:
    # either makes its values pass/fail evidence, 0 or 1 only.
    pass_fail = (
        metric_shape(binding)["output_type"] == "pass_fail"
        or binding.get("output_type_normalized") in PASS_FAIL_OUTPUTS
    )
    best, middle, mode, at_k, hat_k = [], [], [], [], []
    at_least = {n: [] for n in range(1, min(max(k, 1), AT_LEAST_MAX) + 1)}
    for row in rows:
        cell = row["results"].get(run_id)
        if cell is None:
            continue
        # The row's own planned tries, one record each.
        trials = cell.get("trials_detail") or []
        values, judged, tried = row_tries(trials, key, binary=pass_fail)
        if values:
            best.append(max(values))
        errored = sum(trial.get("status") == "error" for trial in trials)
        if values or errored:
            middle.append(median([*values, *[0.0] * errored]))
        if not has_rule:
            continue
        if judged:
            passes = sum(judged)
            mode.append(1 if passes > len(judged) - passes else 0)
        if tried:
            passes = sum(tried)
            at_k.append(1 if passes else 0)
            if len(tried) == len(trials):
                hat_k.append(1 if passes == len(tried) else 0)
            for n, shares in at_least.items():
                shares.append(1 if passes >= n else 0)

    def of_values(rows):
        value = mean(rows)
        interval = (
            wilson_interval(value, len(rows)) if pass_fail else mean_interval(rows)
        )
        return {"value": value, "n": len(rows), "ci95": interval}

    return {
        "mode": _share_of(mode),
        "max": of_values(best),
        "median": of_values(middle),
        "pass_at_k": _share_of(at_k),
        "pass_hat_k": _share_of(hat_k),
        **{f"at_least:{n}": _share_of(shares) for n, shares in at_least.items()},
    }


def row_is_na(cell, key):
    """Whether the evaluator answered N/A on the row: none of its tries has an
    assessed value and at least one carries the stored status "na"."""
    trials = (cell or {}).get("trials_detail") or []
    scores = [t.get("scores", {}).get(key) for t in trials]
    if any(s and s.get("status") == "assessed" for s in scores):
        return False
    return any(s and s.get("status") == "na" for s in scores)


def summary(selection):
    defs = metric_definitions(selection.runs, comparison=True)
    # How many tries a row of each run holds. The runs of one selection share
    # one plan, so every run in view holds the same number.
    tries = {
        str(run.id): tries_per_row(selection.trial_numbers[str(run.id)])
        for run in selection.runs
    }
    bindings = getattr(selection, "bindings", None) or {}
    runs = []
    progress = progress_by_run(selection.runs, items=selection.items.values())
    for run in selection.runs:
        counts = {}
        for (rid, _, _), item in selection.items.items():
            if rid == str(run.id):
                counts[item.status] = counts.get(item.status, 0) + 1
        runs.append(
            project_run(
                run,
                include=("target",),
                counts=counts,
                progress=progress[str(run.id)],
            )
        )
    # How each run reads a row's tries, when it set anything but their mean.
    own = {
        run["run_id"]: run["trial_reducer"]
        for run in runs
        if reducer_key(run["trial_reducer"])
    }
    aggregates = {}
    for definition in defs:
        key = definition["key"]
        # The page's default reading of this column: each run by its own rule.
        definition["run_reducers"] = {
            rid: own[rid] for rid in definition["runs"] if rid in own
        }
        # The page offers the per-try aggregates when a run in view plays
        # more than one try per row.
        definition["trials_k"] = max(
            (tries[rid] for rid in definition["runs"] if rid in tries), default=1
        )
        aggregates[key] = {}
        for run in selection.runs:
            rid = str(run.id)
            vals = [
                row["results"][rid]["scores"].get(key, {}).get("value")
                for row in selection.rows
            ]
            known = [v for v in vals if v is not None]
            # Rows the evaluator answered N/A on, and the share of the rows it
            # answered (assessed or N/A) that were N/A.
            n_na = sum(
                1 for row in selection.rows if row_is_na(row["results"].get(rid), key)
            )
            if n_na:
                definition["answers_na"] = True
            aggregates[key][rid] = {
                "n_na": n_na,
                "na_rate": (round(n_na / (n_na + len(known)), 4) if n_na else 0),
                "value": mean(known),
                "n": len(known),
                "rule": "assessed_example_mean",
                "total": len(vals),
                # The middle of the same row values (the
                # page's Median).
                "median": median(known),
                # The smallest and largest of the same row values (the
                # page's Minimum and Maximum). Same rows, no extra read.
                "lowest": lowest(known),
                "highest": highest(known),
                # Most common, Best, pass@k, pass^k and
                # at least n, each from the row's tries.
                "reducers": per_try_aggregates(
                    selection.rows, rid, key, bindings.get(rid, {}).get(key), tries[rid]
                ),
                # The entry of `reducers` the run itself is read by; None: `value`.
                "run_reducer": reducer_key(own.get(rid)),
            }
    return {
        "runs": runs,
        "metrics": defs,
        "human_metrics": [],
        "system_metrics": [],
        "aggregates": aggregates,
        "examples_total": len(selection.examples),
        "examples_in_view": len(selection.rows),
        **metadata_summary(e.metadata for e in selection.examples),
        "baseline_run_id": selection.baseline_run_id,
        # Rows worse, better and changed against the baseline (None
        # without a baseline and a run to compare with it).
        "show_counts": getattr(selection, "show_counts", None),
        "availability": {
            "human": "Not implemented in S1",
            "deltas": "Use analysis endpoint",
            "aggregation": "Assessed values only; unknowns are excluded, never zero-filled",
        },
    }


def baseline_state(pin, base, cell, key):
    """How a run's cell moved from the baseline's on one metric.

    Returns (state, baseline value, run value); state is improved, regressed,
    unchanged or not_comparable. Categorical values are pass rates; an
    unassessed or direction-less metric is not comparable."""
    shape = metric_shape(pin)
    categorical = shape["output_type"] in {"choice", "pass_fail"}
    direction = True if categorical else shape["higher_is_better"]
    values = []
    for side in (base, cell):
        score = side["scores"].get(key, {})
        value = mean(score.get("trials", [])) if categorical else score.get("value")
        values.append(value if score.get("status") == "assessed" else None)
    bv, cv = values
    if bv is None or cv is None or direction is None:
        return "not_comparable", bv, cv
    if cv == bv:
        return "unchanged", bv, cv
    return ("improved" if (cv > bv) == direction else "regressed"), bv, cv


def vs_baseline_counts(selection, *, regressions=None):
    """Count shared recorded rows before paging; categorical values are pass rates."""
    baseline = selection.baseline_run_id
    if baseline is None:
        return None
    from model_hub.services.evaluator_comparison_identity import comparison_trial
    from model_hub.services.results_catalog import checked_runs

    runs = {str(run.id): run for run in selection.runs}
    candidates = [rid for rid in runs if rid != baseline]
    base_run = runs.get(baseline) or checked_runs(selection.dataset, [baseline])[0]
    recorded = {
        rid: {eid for run, eid, _ in selection.items if run == rid}
        for rid in [baseline, *candidates]
    }
    numbers = {}
    for eid, number in sorted(selection.plans[baseline]):
        numbers.setdefault(eid, []).append(number)
    pins = selection.bindings[baseline]
    counts = {
        key: {
            rid: dict.fromkeys(
                ("improved", "regressed", "unchanged", "not_comparable"), 0
            )
            for rid in candidates
        }
        for key in pins
    }
    for row in selection.rows:
        eid = row["example_id"]
        if eid not in recorded[baseline]:
            continue
        base = row["results"].get(baseline) or result_cell(
            [
                comparison_trial(
                    selection.items.get((baseline, eid, n)), n, base_run, pins
                )
                for n in numbers[eid]
            ]
        )
        for key, pin in pins.items():
            for rid in candidates:
                if eid not in recorded[rid]:
                    continue
                state, bv, cv = baseline_state(pin, base, row["results"][rid], key)
                counts[key][rid][state] += 1
                if state == "regressed" and regressions is not None:
                    regressions.append(
                        {
                            "example_id": eid,
                            "metric_id": key,
                            "run_id": rid,
                            "baseline_score": bv,
                            "score": cv,
                        }
                    )
    return counts


def response_parts(selection, query):
    from model_hub.services.result_columns import definitions

    total = len(selection.rows)
    page, size = query.get("page", 0), query.get("page_size", 1000)
    start = page * size
    more = start + size < total
    return {
        "total": total,
        "summary": {
            **summary(selection),
            "custom_columns": definitions(selection.dataset),
        },
        "vs_baseline": vs_baseline_counts(selection),
        "pagination": {
            "page": page,
            "page_size": size,
            "total": total,
            "has_more": more,
            "next": page + 1 if more else None,
        },
        "scope": {
            "population": total,
            "complete": True,
            "selection_id": selection.selection_id,
        },
    }


def bound_response(payload):
    if len(JSONRenderer().render(payload)) > MAX_RESPONSE_BYTES:
        raise ResultsReadError(
            "Response exceeds 8 MiB; reduce page_size or select fewer runs.", 503
        )
    return payload


def attach_reasons(selection, rows):
    """Add the evaluators' texts to the tries of these rows.

    A large selection is read without them (results_catalog.bounded_list);
    here only the rows on show are read again.
    """
    from model_hub.models.experiments import ExperimentRunItem
    from model_hub.services.evaluator_comparison_identity import comparison_keys

    tries = {
        trial["result_id"]: trial
        for row in rows
        for cell in row["results"].values()
        for trial in cell["trials_detail"]
        if trial["result_id"]
    }
    keys = {str(run.id): comparison_keys(run) for run in selection.runs}
    stored = ExperimentRunItem.no_workspace_objects.filter(
        id__in=list(tries), deleted=False
    ).values_list("id", "run_id", "score_refs")
    for item_id, run_id, refs in stored:
        shown = keys.get(str(run_id), {})
        for ref in refs if isinstance(refs, list) else []:
            score = tries[str(item_id)]["scores"].get(
                shown.get(str(ref.get("metric_id")))
            )
            if score is not None:
                # A failed evaluation's text is raw: it only goes out under that
                # status, by which the page knows to word it itself.
                raw = ref.get("status") == "error" and score["status"] != "error"
                score["explanation"] = None if raw else ref.get("explanation")


def attach_cell_reasons(selection, row):
    """The open row's reasons of a run recorded before its scores kept them.

    The experiment's own "-reason" cell holds the text of the last try that
    wrote it, so it is read only for the try it was written in: between that
    try's claim and its seal. A text of any other time says nothing about this
    score and is left out.
    """
    from model_hub.models.choices import CellStatus, SourceChoices
    from model_hub.models.develop_dataset import Cell
    from model_hub.services.evaluator_comparison_identity import comparison_keys
    from model_hub.services.results_feedback import feedback_targets

    def missing(trial, key):
        score = trial["scores"].get(key) or {}
        return score.get("status") == "assessed" and not score.get("explanation")

    keys = {str(run.id): comparison_keys(run) for run in selection.runs}
    if not any(
        missing(trial, key)
        for cell in row["results"].values()
        for trial in cell["trials_detail"]
        for key in trial["scores"]
    ):
        return
    wanted: dict[Any, Any] = {}
    for rid, target in feedback_targets(selection.runs).items():
        cell = row["results"].get(rid) or {}
        if not cell.get("feedback_row_id"):
            continue
        for metric_id, column_id in target["metrics"].items():
            if column_id:
                source = f"{column_id}-sourceid-{metric_id}"
                wanted.setdefault((source, str(cell["feedback_row_id"])), []).append(
                    (rid, keys[rid].get(metric_id))
                )
    if not wanted:
        return
    cells = Cell.no_workspace_objects.filter(
        column__source=SourceChoices.EVALUATION_REASON.value,
        column__source_id__in={source for source, _ in wanted},
        column__deleted=False,
        row_id__in={row_id for _, row_id in wanted},
        status=CellStatus.PASS.value,
        deleted=False,
    ).values_list("column__source_id", "row_id", "value", "updated_at")
    for source_id, row_id, reason, written in cells:
        if not isinstance(reason, str) or not reason.strip():
            continue
        for rid, key in wanted.get((source_id, str(row_id)), []):
            for trial in row["results"][rid]["trials_detail"]:
                item = selection.items.get(
                    (rid, row["example_id"], trial["trial_number"])
                )
                if (
                    item is not None
                    and missing(trial, key)
                    and item.created_at <= written <= item.updated_at
                ):
                    trial["scores"][key]["explanation"] = reason


def scores_with_reasons(cell, limit=None):
    """A cell's scores with the text of one try each: a failing try's first.

    Only a try that did not error: a cell no try scored keeps the text of its
    failure, which result_cell already gave it.
    """
    result = {}
    for key, score in cell["scores"].items():
        tries = [trial["scores"].get(key) or {} for trial in cell["trials_detail"]]
        texts = [
            (t.get("passed") is not False, t["explanation"])
            for t in tries
            if t.get("status") != "error"
            and isinstance(t.get("explanation"), str)
            and t["explanation"].strip()
        ]
        if texts and "explanation" not in score:
            text = min(texts, key=lambda entry: entry[0])[1]
            score = {**score, "explanation": text[:limit]}
        result[key] = score
    return result


def grid_output(value):
    """A grid cell's copy of an output: (value, whether it is cut, its bytes).

    A long text stays text: it is cut between two characters and ends with the
    page's cut mark. An agent's one answer ({port: text}) keeps its shape; any
    other long value is cut as its JSON.
    """
    if value is None:
        return None, False, 0
    port, text = None, value
    if isinstance(value, dict) and len(value) == 1:
        port, text = next(iter(value.items()))
    if not isinstance(text, str):
        port = None
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    raw = text.encode("utf-8", "replace")
    if len(raw) <= MAX_CELL_OUTPUT_BYTES:
        return value, False, len(raw)
    cut = raw[:MAX_CELL_OUTPUT_BYTES].decode("utf-8", "ignore") + "…"
    return (cut if port is None else {port: cut}), True, len(raw)


def grid_results(selection, query):
    from model_hub.services.result_columns import attach_columns

    payload = response_parts(selection, query)
    rows = selection.rows
    if query.get("full"):
        wanted = str(query["example_id"])
        position = next(
            (i for i, r in enumerate(rows) if r["example_id"] == wanted), None
        )
        if position is None:
            raise ResultsReadError("Example not found in this selection", 404)
        row = {
            **rows[position],
            "neighbors": {
                "prev": rows[position - 1]["example_id"] if position else None,
                "next": rows[position + 1]["example_id"]
                if position + 1 < len(rows)
                else None,
                "position": position + 1,
                "total": len(rows),
            },
        }
        attach_columns(selection, [row])
        attach_reasons(selection, [row])
        attach_cell_reasons(selection, row)
        row["results"] = {
            rid: {**cell, "scores": scores_with_reasons(cell)}
            for rid, cell in row["results"].items()
        }
        payload["rows"] = [row]
        payload["pagination"].update(page=0, page_size=1, has_more=False, next=None)
    else:
        start = query.get("page", 0) * query.get("page_size", 1000)
        page_rows = rows[start : start + query.get("page_size", 1000)]
        if query.get("ids_only"):
            payload["example_ids"] = [r["example_id"] for r in page_rows]
        else:
            attach_columns(selection, page_rows)
            if query.get("reasons"):
                attach_reasons(selection, page_rows)
            output_rows = []
            for row in page_rows:
                cells = {}
                for rid, original in row["results"].items():
                    cell = {k: v for k, v in original.items() if k != "trials_detail"}
                    if query.get("reasons"):
                        cell["scores"] = scores_with_reasons(
                            original, MAX_CELL_EXPLANATION
                        )
                    # Match the row Runs trace contract without repeating large
                    # outputs or evaluator explanations in a paginated grid.
                    cell["trials_detail"] = [
                        {
                            key: trial[key]
                            for key in ("trial_number", "status", "trace_id")
                        }
                        for trial in original.get("trials_detail", [])
                    ]
                    cell["output"], cell["output_truncated"], cell["output_bytes"] = (
                        grid_output(cell["output"])
                    )
                    cells[rid] = cell
                output_rows.append({**row, "results": cells})
            payload["rows"] = output_rows
    return bound_response(payload)
