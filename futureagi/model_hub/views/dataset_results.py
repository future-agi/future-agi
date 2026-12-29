"""R3 grid/full-row/IDs/matrix and CSV export all use the same authorized population."""

import csv
import io
import json

from django.http import HttpResponse
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.dataset_results import (
    DatasetResultsQuerySerializer,
    DatasetResultsResponseSerializer,
)
from model_hub.services.results_catalog import ResultsReadError
from model_hub.services.results_csv import build_results_csv_response
from model_hub.services.results_grid import grid_results
from model_hub.services.results_matrix import matrix_results
from model_hub.services.results_selection import select_results
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.general_methods import GeneralMethods


def _csv_cell(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    return str(value)


def _render_results_csv(selection, query, dataset_id):
    export_query = {**query, "shape": "grid", "ids_only": False, "full": False}
    payload = grid_results(selection, export_query)
    rows = payload.get("rows") or []
    run_ids = [str(run.id) for run in selection.runs]
    metric_keys: list[str] = []
    seen_metrics: set[str] = set()
    for row in rows:
        for rid in run_ids:
            cell = (row.get("results") or {}).get(rid) or {}
            scores = cell.get("scores") or {}
            if isinstance(scores, dict):
                for key in scores:
                    if key not in seen_metrics:
                        seen_metrics.add(key)
                        metric_keys.append(key)

    fieldnames = ["example_id", "row_label", "inputs", "expected"]
    for rid in run_ids:
        prefix = f"run_{rid}" if len(run_ids) > 1 else "run"
        fieldnames.extend(
            [
                f"{prefix}_status",
                f"{prefix}_output",
                f"{prefix}_error",
                f"{prefix}_latency_ms",
                f"{prefix}_cost",
            ]
        )
        for metric_key in metric_keys:
            fieldnames.append(f"{prefix}_metric_{metric_key}")

    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        expected_obj = row.get("expected")
        expected_val = (
            expected_obj.get("value")
            if isinstance(expected_obj, dict) and "value" in expected_obj
            else expected_obj
        )
        record = {
            "example_id": _csv_cell(row.get("example_id")),
            "row_label": _csv_cell(row.get("row_label")),
            "inputs": _csv_cell(row.get("inputs")),
            "expected": _csv_cell(expected_val),
        }
        for rid in run_ids:
            prefix = f"run_{rid}" if len(run_ids) > 1 else "run"
            cell = (row.get("results") or {}).get(rid) or {}
            trials = cell.get("trials") or []
            primary = (
                trials[0]
                if isinstance(trials, list) and trials and isinstance(trials[0], dict)
                else {}
            )
            record[f"{prefix}_status"] = _csv_cell(
                cell.get("status", primary.get("status"))
            )
            record[f"{prefix}_output"] = _csv_cell(
                cell.get("output", primary.get("output"))
            )
            record[f"{prefix}_error"] = _csv_cell(
                cell.get("error", primary.get("error"))
            )
            record[f"{prefix}_latency_ms"] = _csv_cell(
                cell.get("latency_ms", primary.get("latency_ms"))
            )
            record[f"{prefix}_cost"] = _csv_cell(cell.get("cost", primary.get("cost")))
            scores = cell.get("scores") or {}
            for metric_key in metric_keys:
                entry = scores.get(metric_key) if isinstance(scores, dict) else None
                if isinstance(entry, dict):
                    val = entry.get("value", entry.get("score"))
                    if val is None and entry.get("status"):
                        val = entry.get("status")
                else:
                    val = entry
                record[f"{prefix}_metric_{metric_key}"] = _csv_cell(val)
        writer.writerow(record)

    response = HttpResponse(buffer.getvalue(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="dataset-results-{dataset_id}.csv"'
    )
    return response


class DatasetResultsView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=DatasetResultsQuerySerializer,
        responses={200: DatasetResultsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="dataset_results_read",
        operation_description="Immutable Results selection. Grid page_size<=1000; matrix<=500. Full-row and IDs share filters and ordering. Supports export=csv (up to 8 runs) for RFC-4180 CSV download. Scope is complete only for the declared population; incompatible evidence is 409 and bounded-read overflow 503. No writes.",
    )
    @primary_required
    def get(self, request, dataset_id):
        try:
            query = request.validated_query_data
            if query.get("export") == "csv" and not query.get("baseline"):
                query = {**query, "baseline": "none"}
            selection = select_results(request, dataset_id, query)
            if query.get("export") == "csv":
                return build_results_csv_response(selection)
            project = matrix_results if query["shape"] == "matrix" else grid_results
            return GeneralMethods().success_response(project(selection, query))
        except ResultsReadError as exc:
            return Response(
                build_error_envelope(str(exc), status_code=exc.status),
                status=exc.status,
            )
