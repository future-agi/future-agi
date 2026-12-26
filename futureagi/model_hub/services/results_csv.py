"""RFC-4180 CSV export for authorized dataset results selections."""

from __future__ import annotations

import csv
import io
import json
import math
from typing import Any

from django.http import HttpResponse

from model_hub.services.results_catalog import (
    MAX_BYTES,
    ResultsReadError,
    metric_definitions,
)
from model_hub.services.results_grid import row_is_na

MAX_CSV_EXPORT_RUNS = 8
MAX_CSV_BYTES = MAX_BYTES
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _neutralize_csv_text(text: str) -> str:
    """Prefix spreadsheet formula triggers so cells are always rendered as text."""
    if not text:
        return ""
    if text.startswith(_FORMULA_PREFIXES) or text.lstrip(" ").startswith(
        _FORMULA_PREFIXES
    ):
        return f"'{text}"
    return text


def csv_cell(value: Any) -> str:
    """Format a single CSV cell value with formula-injection neutralization."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(value) if math.isfinite(value) else ""
    if isinstance(value, (dict, list)):
        return _neutralize_csv_text(
            json.dumps(value, ensure_ascii=False, sort_keys=True)
        )
    return _neutralize_csv_text(str(value))


def _run_display_labels(runs: list[Any]) -> dict[str, str]:
    """Build deterministic, unique column prefixes for each selected run."""
    raw: dict[str, str] = {}
    counts: dict[str, int] = {}
    for run in runs:
        rid = str(run.id)
        meta = run.metadata if isinstance(run.metadata, dict) else {}
        name = meta.get("name")
        if not isinstance(name, str) or not name.strip():
            exp = getattr(run, "experiment", None)
            exp_name = getattr(exp, "name", None) if exp is not None else None
            if isinstance(exp_name, str) and exp_name.strip():
                name = exp_name.strip()
            elif getattr(run, "ordinal", None) is not None:
                name = f"run_{run.ordinal}"
            else:
                name = rid[:8]
        else:
            name = name.strip()
        raw[rid] = name
        counts[name] = counts.get(name, 0) + 1

    labels: dict[str, str] = {}
    for run in runs:
        rid = str(run.id)
        base = raw[rid]
        labels[rid] = f"{base} ({rid[:8]})" if counts[base] > 1 else base
    return labels


def _metric_columns(selection: Any) -> list[tuple[str, str]]:
    """Return stable (metric_key, unique_display_label) pairs for CSV headers."""
    defs = metric_definitions(selection.runs, comparison=True)
    raw: list[tuple[str, str]] = []
    seen_keys: set[str] = set()
    counts: dict[str, int] = {}
    for definition in defs:
        key = str(definition["key"])
        seen_keys.add(key)
        name = str(definition.get("name") or key).strip() or key
        raw.append((key, name))
        counts[name] = counts.get(name, 0) + 1

    extra_keys: set[str] = set()
    for row in selection.rows:
        for cell in (row.get("results") or {}).values():
            for key in (cell.get("scores") or {}).keys():
                skey = str(key)
                if skey not in seen_keys:
                    extra_keys.add(skey)
    for key in sorted(extra_keys):
        raw.append((key, key))
        counts[key] = counts.get(key, 0) + 1

    columns: list[tuple[str, str]] = []
    for key, name in raw:
        label = f"{name} ({key[:8]})" if counts[name] > 1 else name
        columns.append((key, label))
    return columns


def _eval_cell_values(cell: dict[str, Any], metric_key: str) -> tuple[Any, str]:
    """Extract (score_or_na_value, eval_status) for one run cell and metric."""
    if row_is_na(cell, metric_key):
        return "N/A", "na"
    score = (cell.get("scores") or {}).get(metric_key) or {}
    status = str(score.get("status") or "not_assessed")
    if status == "assessed":
        return score.get("value"), "assessed"
    if (score.get("error_trials") or 0) > 0:
        return score.get("explanation") or "", "error"
    return "", status


def render_results_csv(selection: Any) -> bytes:
    """Serialize an authorized ResultsSelection to bounded RFC-4180 UTF-8 CSV."""
    runs = list(selection.runs)
    if len(runs) > MAX_CSV_EXPORT_RUNS:
        raise ResultsReadError(
            f"CSV export supports at most {MAX_CSV_EXPORT_RUNS} runs.",
            400,
        )

    seen_input_keys: set[str] = set()
    has_scalar_input = False
    for row in selection.rows:
        inputs = row.get("inputs")
        if isinstance(inputs, dict):
            for key in inputs:
                seen_input_keys.add(str(key))
        elif inputs is not None:
            has_scalar_input = True
    input_keys = sorted(seen_input_keys)

    run_labels = _run_display_labels(runs)
    metrics = _metric_columns(selection)
    single_run = len(runs) == 1

    headers: list[str] = ["example_id", "row_label"]
    headers.extend(f"input.{key}" for key in input_keys)
    if has_scalar_input:
        headers.append("input")
    headers.append("expected")

    if single_run:
        headers.extend(
            [
                "run_id",
                "run_name",
                "status",
                "output",
                "error",
                "latency_ms",
                "cost_usd",
            ]
        )
        for _, label in metrics:
            headers.append(f"eval.{label}")
            headers.append(f"eval.{label}.status")
    else:
        for run in runs:
            prefix = run_labels[str(run.id)]
            headers.extend(
                [
                    f"{prefix}.run_id",
                    f"{prefix}.status",
                    f"{prefix}.output",
                    f"{prefix}.error",
                    f"{prefix}.latency_ms",
                    f"{prefix}.cost_usd",
                ]
            )
            for _, label in metrics:
                headers.append(f"{prefix}.eval.{label}")
                headers.append(f"{prefix}.eval.{label}.status")

    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, dialect="excel", lineterminator="\r\n")
    writer.writerow([_neutralize_csv_text(header) for header in headers])

    for row in selection.rows:
        values: list[str] = [
            csv_cell(row.get("example_id")),
            csv_cell(row.get("row_label")),
        ]
        inputs = row.get("inputs")
        input_map = inputs if isinstance(inputs, dict) else {}
        for key in input_keys:
            values.append(csv_cell(input_map.get(key)))
        if has_scalar_input:
            values.append(csv_cell(None if isinstance(inputs, dict) else inputs))
        expected_obj = row.get("expected")
        expected_val = (
            expected_obj.get("value")
            if isinstance(expected_obj, dict)
            else expected_obj
        )
        values.append(csv_cell(expected_val))

        row_results = row.get("results") or {}
        for run in runs:
            rid = str(run.id)
            cell = row_results.get(rid) or {}
            if single_run:
                values.extend(
                    [
                        csv_cell(rid),
                        csv_cell(run_labels[rid]),
                        csv_cell(cell.get("status")),
                        csv_cell(cell.get("output")),
                        csv_cell(cell.get("error")),
                        csv_cell(cell.get("latency_ms")),
                        csv_cell(cell.get("cost_usd")),
                    ]
                )
            else:
                values.extend(
                    [
                        csv_cell(rid),
                        csv_cell(cell.get("status")),
                        csv_cell(cell.get("output")),
                        csv_cell(cell.get("error")),
                        csv_cell(cell.get("latency_ms")),
                        csv_cell(cell.get("cost_usd")),
                    ]
                )
            for metric_key, _ in metrics:
                score_val, score_status = _eval_cell_values(cell, metric_key)
                values.append(csv_cell(score_val))
                values.append(csv_cell(score_status))

        writer.writerow(values)

    encoded = buffer.getvalue().encode("utf-8")
    if len(encoded) > MAX_CSV_BYTES:
        raise ResultsReadError(
            "CSV export exceeds 16 MiB; filter rows or select fewer runs.",
            503,
        )
    return encoded


def build_results_csv_response(selection: Any) -> HttpResponse:
    """Build an RFC-4180 CSV attachment HttpResponse for an authorized selection."""
    payload = render_results_csv(selection)
    dataset_id = str(selection.dataset.id)
    response = HttpResponse(payload, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="dataset-{dataset_id}-results.csv"'
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "no-store"
    return response
