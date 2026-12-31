"""Tenant-scoped projections and cooperative stop/resume for registered runners."""

from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.models.runners_connect import ConnectedMachine, LocalRun
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.runners_connect import (
    RunnerActivity,
    RunnerActivityResponse,
    RunnerControlRequest,
    RunnerEmptyQuery,
    RunnerMachine,
    RunnerMachinesResponse,
    RunnerPageQuery,
)
from model_hub.services.experiment_run_read import plan_identities
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.views.develop_dataset import (
    _request_dataset_queryset,
    _request_organization,
)
from tfc.middleware.workspace_context import get_current_workspace
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request


class ControlConflict(APIException):
    status_code = 409
    default_detail = "Only an unfinished running local run can be stopped or resumed."


class RunnerScope(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [BoundedJSONParser]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.workspace = getattr(request, "workspace", None) or get_current_workspace()
        self.organization = _request_organization(request)
        if (
            not self.workspace
            or not self.organization
            or self.workspace.organization_id != self.organization.id
            or not request.user.can_access_workspace(self.workspace)
        ):
            raise NotFound("Runner not found")

    def machines(self):
        # Explicit workspace equality: no default-workspace/null fallback for
        # machine registrations, even when the dataset helper accepts legacy rows.
        return ConnectedMachine.objects.filter(
            organization=self.organization,
            workspace=self.workspace,
            active=True,
        ).select_related("owner")

    def run(self, request, run_id, *, lock=False):
        runs = ExperimentRun.no_workspace_objects.filter(
            pk=run_id,
            deleted=False,
            task_kind="external",
            dataset_version__deleted=False,
            dataset_version__dataset__in=_request_dataset_queryset(request),
            dataset_version__dataset__organization=self.organization,
            dataset_version__dataset__workspace=self.workspace,
        )
        # Same lock as claim_run_item; no new claim can race a successful stop.
        if lock:
            runs = runs.select_for_update(of=("self",))
        run = runs.first()
        if run is None:
            raise NotFound("Local run not found")
        binding = (
            LocalRun.objects.select_related("machine__owner")
            .filter(
                run=run,
                machine__in=self.machines(),
            )
            .first()
        )
        if binding is None:
            raise NotFound("Local run not found")
        return run, binding

    def machine_data(self, request, machine):
        age = (
            (timezone.now() - machine.last_seen_at).total_seconds()
            if machine.last_seen_at
            else None
        )
        status = (
            "offline" if age is None or age > 120 else "stale" if age > 30 else "online"
        )
        owner = machine.owner
        you = machine.owner_id == request.user.id
        return {
            "id": machine.id,
            "name": machine.name,
            "status": status,
            "last_seen_at": machine.last_seen_at,
            "owner": {
                "id": machine.owner_id,
                "name": (owner.name or owner.email) if owner else "Unknown",
            },
            "you": you,
            "may_use": you or machine.allow_teammates,
            "agents": [],
        }

    def activity(self, request, run, binding, query):
        items = ExperimentRunItem.no_workspace_objects.filter(run=run, deleted=False)
        counts = {
            row["status"]: row["n"]
            for row in items.values("status").annotate(n=Count("id"))
        }
        done = sum(
            counts.get(status, 0) for status in ("completed", "failed", "skipped")
        )
        running = counts.get("running", 0)
        identities = plan_identities(run)
        total = max(len(identities), sum(counts.values()))
        terminal = run.completed_at is not None or run.status in (
            "completed",
            "failed",
            "cancelled",
        )
        state = (
            "done"
            if terminal
            else "waiting"
            if run.status not in ("running", "partial")
            else "stopped"
            if binding.stopped
            else "running"
        )
        finished = items.filter(status__in=("completed", "failed", "skipped")).order_by(
            "-updated_at", "id"
        )
        limit, offset = query["limit"], query["offset"]
        in_slots = list(items.filter(status="running").order_by("id")[:100])
        page = list(finished[offset : offset + limit])
        # A row reads as on the results page: its own name, else its place in
        # the plan, which is sorted by example.
        names = dict(
            DatasetVersionItem.no_workspace_objects.filter(
                dataset_version_id=run.dataset_version_id,
                example_id__in={item.example_id for item in (*in_slots, *page)},
                deleted=False,
            ).values_list("example_id", "external_id")
        )
        planned = dict.fromkeys(str(entry["example_id"]) for entry in identities)
        places = {pk: place for place, pk in enumerate(planned, 1)}

        def row_label(example_id):
            place = places.get(str(example_id))
            return names.get(example_id) or (
                f"Row {place}" if place else f"Row {str(example_id)[:8]}"
            )

        def line(item):
            return {
                "row_id": item.example_id,
                "row_label": row_label(item.example_id),
                "trial": item.trial_number,
                "at": item.updated_at,
                "code_sha": binding.sha,
                "status": item.status,
                # Execution completion is not an evaluator pass verdict.
                "passed": False if item.status == "failed" else None,
                "stopped": False,
                "duration_ms": item.latency_ms,
            }

        data = {
            "run_id": run.id,
            "run_label": f"#{run.ordinal}" if run.ordinal else "this run",
            "state": state,
            "machine": self.machine_data(request, binding.machine),
            "cooperative": True,
            "total": total,
            "done": done,
            "running": running,
            "left": max(total - done - running, 0),
            "failed": counts.get("failed", 0),
            "slots": min(binding.slots, 100),
            "sha": binding.sha,
            "slot_rows": [line(item) for item in in_slots],
            "lines": [line(item) for item in page],
            "count": done,
            "limit": limit,
            "offset": offset,
            "has_more": offset + limit < done,
        }
        return Response({"status": True, "result": RunnerActivity(data).data})


class RunnerMachinesView(RunnerScope):
    @validated_request(
        query_serializer=RunnerPageQuery,
        reject_unknown_fields=True,
        responses={200: RunnerMachinesResponse, **MODEL_HUB_ERROR_RESPONSES},
        operation_id="runners_machines_list",
    )
    def get(self, request):
        query = request.validated_query_data
        limit, offset = query["limit"], query["offset"]
        machines = self.machines()
        count = machines.count()
        return Response(
            {
                "status": True,
                "result": {
                    "results": [
                        RunnerMachine(self.machine_data(request, machine)).data
                        for machine in machines[offset : offset + limit]
                    ],
                    "count": count,
                    "limit": limit,
                    "offset": offset,
                    "has_more": offset + limit < count,
                },
            }
        )


class RunnerActivityView(RunnerScope):
    @validated_request(
        query_serializer=RunnerPageQuery,
        reject_unknown_fields=True,
        responses={200: RunnerActivityResponse, **MODEL_HUB_ERROR_RESPONSES},
        operation_id="runners_activity_read",
    )
    @primary_required
    def get(self, request, run_id):
        run, binding = self.run(request, run_id)
        return self.activity(request, run, binding, request.validated_query_data)


class RunnerControlView(RunnerScope):
    dataset_permissions = {"post": "run"}

    @validated_request(
        query_serializer=RunnerEmptyQuery,
        request_serializer=RunnerControlRequest,
        reject_unknown_fields=True,
        responses={200: RunnerActivityResponse, **MODEL_HUB_ERROR_RESPONSES},
        operation_id="runners_control",
    )
    @primary_required
    @transaction.atomic
    def post(self, request, run_id):
        run, binding = self.run(request, run_id, lock=True)
        if not request.user.can_write_to_workspace(self.workspace):
            raise PermissionDenied("Viewers can't control runs")
        if not (
            binding.machine.owner_id == request.user.id
            or binding.machine.allow_teammates
        ):
            raise PermissionDenied("Only the machine owner can control this run")
        if run.completed_at is not None or run.status not in ("running", "partial"):
            raise ControlConflict()
        binding.stopped = request.validated_data["action"] == "stop"
        binding.save(update_fields=["stopped"])
        return self.activity(request, run, binding, {"limit": 50, "offset": 0})
