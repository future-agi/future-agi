"""Atomic definitions and complete, bounded row-level run aggregates."""

from collections import defaultdict
from math import ceil
from uuid import uuid4

from django.db import transaction

from model_hub.models.derived_metrics import DatasetDerivedMetrics
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRunItem
from model_hub.services.derived_metric_formula import (
    RUN_FIELDS,
    compile_formula,
    evaluate_formula,
    field_name,
    finite,
)
from model_hub.services.persisted_run_comparison import _bindings
from model_hub.services.results_analysis import AnalysisUnavailable, _bounded_plan
from model_hub.services.results_catalog import (
    ResultsReadError,
    bounded_list,
    live_runs,
    metric_definitions,
    metric_shape,
)
from model_hub.services.results_grid import assessed_scores, mean

MAX_ITEMS = 20000


def definitions(dataset):
    stored = DatasetDerivedMetrics.objects.filter(dataset=dataset).first()
    return stored.metrics if stored else []


def catalog(dataset):
    runs = bounded_list(
        live_runs(dataset),
        ("metadata", "model_config", "evaluator_versions"),
        limit=500,
    )
    fields = {name: (None, name) for name in RUN_FIELDS}
    for entry in metric_definitions(runs, comparison=True):
        if entry["output_type"] not in {"pass_fail", "score"}:
            continue
        name = field_name(entry["name"])
        for suffix, part in (("", "value"), (".n", "n")):
            key = name + suffix
            fields[key] = None if key in fields else (entry, part)
    return fields


@transaction.atomic
def replace_definitions(dataset, metrics):
    # Serialize replacements, including concurrent creation of the first list.
    locked = (
        Dataset.no_workspace_objects.select_for_update()
        .filter(
            pk=dataset.pk,
            deleted=False,
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
        )
        .first()
    )
    if locked is None:
        raise ResultsReadError("Dataset not found", 404)
    fields = catalog(locked) if metrics else {}
    names, ids, saved = set(), set(), []
    for metric in metrics:
        name = metric["name"]
        if name in names:
            raise ValueError(f"A run metric named “{name}” already exists.")
        if name in fields:
            raise ValueError(f"“{name}” is already a field; pick another name.")
        compile_formula(metric["formula"], fields)
        identity = metric.get("id") or str(uuid4())
        if identity in ids:
            raise ValueError("Run metric IDs must be unique.")
        names.add(name)
        ids.add(identity)
        saved.append({"higher_is_better": True, **metric, "id": identity})
    DatasetDerivedMetrics.objects.update_or_create(
        dataset=locked,
        defaults={"metrics": saved},
    )
    return saved


def _tokens(item):
    usage = item.token_usage
    if not isinstance(usage, dict):
        return None
    total = finite(usage.get("total_tokens"))
    if total is not None:
        return total
    for left, right in (
        ("input_tokens", "output_tokens"),
        ("prompt_tokens", "completion_tokens"),
    ):
        a, b = finite(usage.get(left)), finite(usage.get(right))
        if a is not None and b is not None:
            return finite(a + b)
    return None


def aggregates(runs, fields):
    try:
        plans = {str(run.id): _bounded_plan(run) for run in runs}
    except AnalysisUnavailable as exc:
        raise ResultsReadError(str(exc), 503) from exc
    if sum(len(plan) for plan in plans.values()) > MAX_ITEMS:
        raise ResultsReadError("Selected evidence exceeds the read work limit.", 503)
    items = bounded_list(
        ExperimentRunItem.no_workspace_objects.filter(
            run_id__in=[run.id for run in runs],
            deleted=False,
        ).only(
            "run_id",
            "example_id",
            "trial_number",
            "status",
            "error",
            "score_refs",
            "cost",
            "latency_ms",
            "token_usage",
        ),
        ("score_refs", "error", "token_usage"),
        limit=MAX_ITEMS,
    )
    bindings = {str(run.id): _bindings(run) for run in runs}
    if sum(len(bindings[str(item.run_id)]) for item in items) > 500000:
        raise ResultsReadError("Selected metrics exceed the read work limit.", 503)
    rows = {str(run.id): defaultdict(list) for run in runs}
    for item in items:
        rid, example = str(item.run_id), str(item.example_id)
        if (example, item.trial_number) not in plans[rid]:
            raise ResultsReadError("Recorded item is outside the pinned run plan")
        rows[rid][example].append(item)
    scopes = {}
    for run in runs:
        rid = str(run.id)
        scores, operations, errors = defaultdict(list), defaultdict(list), 0
        for trials in rows[rid].values():
            errors += int(
                all(t.status == "failed" or t.error is not None for t in trials)
            )
            successful = [
                t for t in trials if t.status == "completed" and t.error is None
            ]
            grouped = defaultdict(list)
            for item in trials:
                assessed = assessed_scores(item.score_refs, bindings[rid])
                if item.status == "completed" and item.error is None:
                    for key, score in assessed.items():
                        binary = (
                            metric_shape(bindings[rid][key])["output_type"]
                            == "pass_fail"
                        )
                        if score["status"] == "assessed" and (
                            not binary or score["value"] in (0, 1)
                        ):
                            grouped[key].append(float(score["value"]))
            for key, values in grouped.items():
                scores[key].append(mean(values))
            for name, values in (
                ("cost_usd", [finite(t.cost) for t in successful]),
                ("latency", [finite(t.latency_ms) for t in successful]),
                ("tokens", [_tokens(t) for t in successful]),
            ):
                value = mean(values)
                if value is not None:
                    operations[name].append(value)
        latencies = sorted(operations["latency"])
        visible = len(rows[rid])
        scope = {
            "rows": len({example for example, _ in plans[rid]}),
            "errors": errors,
            "error_rate": errors / visible if visible else None,
            "cost_usd": mean(operations["cost_usd"]),
            "tokens": mean(operations["tokens"]),
            **{
                f"latency_p{p}": latencies[ceil(p / 100 * len(latencies)) - 1]
                if latencies
                else None
                for p in (50, 90)
            },
        }
        for name, descriptor in fields.items():
            if descriptor is None or descriptor[0] is None:
                continue
            entry, part = descriptor
            key = entry["local_metric_ids"].get(rid)
            values = scores.get(key, [])
            if entry["output_type"] == "pass_fail":
                values = [float(value >= 0.5) for value in values]
            scope[name] = len(values) if part == "n" else mean(values)
        scopes[rid] = scope
    return scopes


def derived_values(dataset, runs, formula=None):
    metrics = (
        definitions(dataset)
        if formula is None
        else [
            {
                "id": "draft",
                "name": "draft",
                "formula": formula,
                "format": "number",
            }
        ]
    )
    fields = catalog(dataset)
    values, errors, compiled = {str(run.id): {} for run in runs}, {}, {}
    for metric in metrics:
        try:
            compiled[metric["id"]] = compile_formula(metric["formula"], fields)
        except ValueError as exc:
            errors[metric["id"]] = str(exc)
    scopes = aggregates(runs, fields) if compiled else {}
    for rid, scope in scopes.items():
        for identity, expression in compiled.items():
            values[rid][identity] = evaluate_formula(expression, scope)
    return {"metrics": metrics, "values": values, "errors": errors}
