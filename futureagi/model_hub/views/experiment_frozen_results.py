from __future__ import annotations

from rest_framework import serializers

from tfc.utils.api_contracts import validated_request

"""Tenant-scoped REST views for E753-6 frozen experiment results snapshots & diffs."""


from uuid import UUID  # noqa: E402

from django.db import transaction  # noqa: E402
from django.http import Http404  # noqa: E402
from rest_framework.exceptions import PermissionDenied  # noqa: E402
from rest_framework.permissions import IsAuthenticated  # noqa: E402
from rest_framework.response import Response  # noqa: E402
from rest_framework.views import APIView  # noqa: E402

from model_hub.models.experiments import ExperimentRun, ExperimentsTable  # noqa: E402
from model_hub.services.experiment_frozen_results import (  # noqa: E402
    DEFAULT_NOISE_THRESHOLD,
    FrozenResultsError,
    check_experiment_tenant_scope,
    diff_against_frozen_snapshot,
    extract_run_rows_and_metrics,
    freeze_experiment_results,
    get_frozen_snapshot,
    list_frozen_snapshots,
)
from model_hub.utils.json_parser import BoundedJSONParser  # noqa: E402
from model_hub.utils.workspace_scope import scoped_dataset_queryset  # noqa: E402
from tfc.routers import primary_required  # noqa: E402

try:
    from tfc.utils.tenant_scope import caller_organization, caller_workspace
except ImportError:
    from model_hub._compat.tenant_scope import caller_organization, caller_workspace


def _resolve_experiment(request, experiment_id):
    organization = getattr(request, "organization", None) or caller_organization(
        request
    )
    workspace = getattr(request, "workspace", None) or caller_workspace(request)
    if organization is None or workspace is None:
        raise Http404("Experiment not found")
    experiment = (
        ExperimentsTable.no_workspace_objects.select_related("dataset")
        .filter(
            dataset__in=scoped_dataset_queryset(request),
            deleted=False,
            pk=experiment_id,
        )
        .first()
    )
    try:
        check_experiment_tenant_scope(
            experiment,
            organization_id=organization.id,
            workspace_id=workspace.id,
            workspace_is_default=bool(getattr(workspace, "is_default", False)),
        )
    except FrozenResultsError as exc:
        raise Http404(str(exc)) from exc
    return experiment


def _resolve_run(experiment, run_id):
    try:
        parsed = UUID(str(run_id))
    except (TypeError, ValueError) as exc:
        raise FrozenResultsError("Invalid run_id.", status_code=400) from exc
    run = ExperimentRun.no_workspace_objects.filter(
        experiment=experiment,
        dataset_version__dataset=experiment.dataset,
        deleted=False,
        dataset_version__deleted=False,
        pk=parsed,
    ).first()
    if run is None:
        raise Http404("Experiment run not found")
    return run


def _require_write_access(request):
    workspace = getattr(request, "workspace", None) or caller_workspace(request)
    if workspace is None or not request.user.can_write_to_workspace(workspace):
        raise PermissionDenied("Workspace write access required")


class ExperimentFrozenResultCreateSerializer(serializers.Serializer):
    label = serializers.CharField(required=False, allow_blank=True, default="")
    run_id = serializers.CharField(required=False, allow_null=True)
    rows = serializers.ListField(child=serializers.DictField(), required=False)
    metrics = serializers.DictField(required=False)


class ExperimentFrozenResultsListView(APIView):
    """List or create immutable frozen results snapshots for one experiment."""

    permission_classes = [IsAuthenticated]
    parser_classes = [BoundedJSONParser]

    @primary_required
    def get(self, request, experiment_id):
        experiment = _resolve_experiment(request, experiment_id)
        return Response(
            {
                "status": True,
                "result": {
                    "experiment_id": str(experiment.id),
                    "snapshots": list_frozen_snapshots(experiment),
                },
            }
        )

    @primary_required
    @validated_request(
        ExperimentFrozenResultCreateSerializer, strict_request_validation=False
    )
    def post(self, request, experiment_id):
        _require_write_access(request)
        if not isinstance(request.data, dict):
            return Response(
                {"status": False, "result": "Request body must be a JSON object."},
                status=400,
            )
        body = request.data
        label = body.get("label", "")
        run_id = body.get("run_id")
        rows = body.get("rows")
        metrics = body.get("metrics")

        if run_id is not None and (rows is not None or metrics is not None):
            return Response(
                {
                    "status": False,
                    "result": (
                        "Cannot supply custom rows or metrics when run_id is "
                        "provided; results are extracted authoritatively server-side."
                    ),
                },
                status=400,
            )

        try:
            with transaction.atomic():
                experiment = _resolve_experiment(request, experiment_id)
                locked = (
                    ExperimentsTable.no_workspace_objects.select_for_update()
                    .select_related("dataset")
                    .get(pk=experiment.pk)
                )
                run = _resolve_run(locked, run_id) if run_id else None
                if run is None and rows is None:
                    run = (
                        ExperimentRun.no_workspace_objects.filter(
                            experiment=locked,
                            dataset_version__dataset=locked.dataset,
                            deleted=False,
                            dataset_version__deleted=False,
                        )
                        .order_by("-created_at")
                        .first()
                    )
                snapshot = freeze_experiment_results(
                    locked,
                    run,
                    label=label,
                    rows=rows,
                    metrics=metrics,
                    actor=request.user,
                )
        except FrozenResultsError as exc:
            return Response(
                {"status": False, "result": str(exc)},
                status=exc.status_code,
            )

        return Response({"status": True, "result": snapshot}, status=201)


class ExperimentFrozenResultsDetailView(APIView):
    """Read one frozen snapshot, optionally diffed against a candidate run."""

    permission_classes = [IsAuthenticated]
    parser_classes = [BoundedJSONParser]

    @primary_required
    def get(self, request, experiment_id, snapshot_id):
        experiment = _resolve_experiment(request, experiment_id)
        snapshot = get_frozen_snapshot(experiment, snapshot_id)
        if snapshot is None:
            return Response(
                {"status": False, "result": "Frozen snapshot not found."},
                status=404,
            )

        compare_run_id = request.query_params.get("compare_run_id")
        if not compare_run_id:
            return Response(
                {
                    "status": True,
                    "result": {
                        "snapshot": snapshot,
                        "compare_run_id": None,
                        "diff": None,
                    },
                }
            )

        raw_threshold = request.query_params.get("noise_threshold")
        noise_threshold = DEFAULT_NOISE_THRESHOLD
        if raw_threshold is not None and str(raw_threshold).strip() != "":
            try:
                noise_threshold = float(raw_threshold)
            except (TypeError, ValueError):
                return Response(
                    {"status": False, "result": "Invalid noise_threshold."},
                    status=400,
                )

        try:
            candidate_run = _resolve_run(experiment, compare_run_id)
            candidate_rows, candidate_metrics = extract_run_rows_and_metrics(
                candidate_run
            )
            diff = diff_against_frozen_snapshot(
                snapshot,
                candidate_rows,
                candidate_metrics,
                noise_threshold=noise_threshold,
            )
        except FrozenResultsError as exc:
            return Response(
                {"status": False, "result": str(exc)},
                status=exc.status_code,
            )

        return Response(
            {
                "status": True,
                "result": {
                    "snapshot": snapshot,
                    "compare_run_id": str(candidate_run.id),
                    "diff": diff,
                },
            }
        )
