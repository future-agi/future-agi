"""Classification over captured truth and recorded example/trial outputs."""

import json
import re
from collections import Counter
from math import isfinite, sqrt

from django.db.models import Sum, TextField
from django.db.models.functions import Cast, Length

from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.experiments import ExperimentRunItem
from model_hub.services.experiment_run_writes import RunWriteError
from model_hub.services.results_analysis import (
    AnalysisUnavailable,
    _bounded_items,
    _bounded_plan,
)

MAX_EVIDENCE = 8 * 1024 * 1024


def label_of(value):
    if value is None or isinstance(value, (dict, list)):
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if not isfinite(value):
            return None
        if value.is_integer():
            value = int(value)
    return str(value).strip().lower() or None


def predicted_of(output, path):
    if path == "output":
        return label_of(output)
    value = output
    if isinstance(output, str):
        text = output.strip()
        candidates = [text]
        fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.I)
        if fenced:
            candidates.append(fenced[1].strip())
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            candidates.append(text[start : end + 1])
        value = None
        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
            except (ValueError, RecursionError):
                continue
            if isinstance(parsed, (dict, list)):
                value = parsed
                break
    for key in path.split(".")[1:]:
        value = value.get(key) if isinstance(value, dict) else None
    return label_of(value)


def classify(items, positive):
    scored = [
        (truth, predicted, row)
        for truth, predicted, row in items
        if truth is not None and predicted is not None
    ]
    unparsed = sum(
        truth is not None and predicted is None for truth, predicted, _ in items
    )
    truth_count = Counter(truth for truth, _, _ in scored)
    predicted_count = Counter(predicted for _, predicted, _ in scored)
    labels = sorted(
        truth_count.keys() | predicted_count.keys(),
        key=lambda label: (-truth_count[label], label),
    )
    cells = {}
    for truth, predicted, row in scored:
        cell = cells.setdefault(
            (truth, predicted),
            {
                "truth": truth,
                "predicted": predicted,
                "count": 0,
                "row_ids": [],
            },
        )
        cell["count"] += 1
        cell["row_ids"].append(row)
    classes = []
    for label in labels:
        tp = cells.get((label, label), {}).get("count", 0)
        support, predicted = truth_count[label], predicted_count[label]
        precision = tp / predicted if predicted else 0.0
        recall = tp / support if support else 0.0
        classes.append(
            {
                "label": label,
                "precision": precision,
                "recall": recall,
                "f1": 2 * tp / (support + predicted) if support + predicted else 0.0,
                "support": support,
                "predicted": predicted,
            }
        )
    n = len(scored)
    correct = sum(truth == predicted for truth, predicted, _ in scored)
    accuracy = {"value": correct / n if n else None, "ci": None}
    if n:
        p, z = correct / n, 1.96
        denom = 1 + z * z / n
        center = (p + z * z / (2 * n)) / denom
        half = z / denom * sqrt(p * (1 - p) / n + z * z / (4 * n * n))
        accuracy["ci"] = {"low": max(0, center - half), "high": min(1, center + half)}
    pos = None
    if positive:
        pos = next(
            (item for item in classes if item["label"] == positive),
            {
                "label": positive,
                "precision": 0.0,
                "recall": 0.0,
                "f1": 0.0,
                "support": 0,
            },
        )
        pos = {key: value for key, value in pos.items() if key != "predicted"}
    return {
        "n": n,
        "unparsed": unparsed,
        "correct": correct,
        "accuracy": accuracy,
        "macro_f1": sum(item["f1"] for item in classes) / len(classes)
        if classes
        else None,
        "classes": classes,
        "positive": pos,
        "matrix": {"labels": labels, "cells": list(cells.values())},
    }


def _bounded_values(queryset, identity, value):
    size = queryset.aggregate(size=Sum(Length(Cast(value, TextField()))))["size"]
    if (size or 0) > MAX_EVIDENCE:
        raise AnalysisUnavailable("Classification evidence exceeds the read bound.")
    return {str(key): data for key, data in queryset.values_list(identity, value)}


def build_classification(runs, setup):
    result = {"setup": setup, "runs": {}, "truth_labels": [], "predicted_labels": []}
    if setup is None:
        return result
    plans = [(run, _bounded_plan(run)) for run in runs]
    if sum(len(plan) for _, plan in plans) > 40000:
        raise AnalysisUnavailable("Classification evidence exceeds the read bound.")
    truth_labels, predicted_labels = set(), set()
    column = str(setup["truth_column"])
    for run, plan in plans:
        metadata = run.dataset_version.metadata
        columns = metadata.get("columns", {}) if isinstance(metadata, dict) else {}
        if (
            not isinstance(columns, dict)
            or column not in columns
            or metadata.get("capture") not in {"native-snapshot-v1", "http-append-v1"}
        ):
            raise RunWriteError(
                "Truth column is not captured in the run dataset version.",
            )
        truth_rows = DatasetVersionItem.no_workspace_objects.filter(
            dataset_version=run.dataset_version,
            deleted=False,
            example_id__in={example for example, _ in plan},
        )
        raw_truth = _bounded_values(
            truth_rows,
            "example_id",
            f"input__values__{column}",
        )
        if set(raw_truth) != {example for example, _ in plan}:
            raise RunWriteError("Captured examples are missing from the run version.")
        truth = {key: label_of(value) for key, value in raw_truth.items()}
        truth_labels.update(value for value in truth.values() if value is not None)
        items = _bounded_items(run, plan)
        outputs = _bounded_values(
            ExperimentRunItem.no_workspace_objects.filter(
                run=run,
                id__in=[item.id for item in items],
                deleted=False,
                status="completed",
                error__isnull=True,
            ),
            "id",
            "output",
        )
        observations = []
        for item in items:
            predicted = predicted_of(outputs.get(str(item.id)), setup["predicted"])
            if predicted is not None:
                predicted_labels.add(predicted)
                predicted = setup["label_map"].get(predicted, predicted)
            observations.append(
                (truth[str(item.example_id)], predicted, str(item.example_id))
            )
        result["runs"][str(run.id)] = classify(observations, setup["positive"])
    result["truth_labels"] = sorted(truth_labels)
    result["predicted_labels"] = sorted(predicted_labels)
    return result
