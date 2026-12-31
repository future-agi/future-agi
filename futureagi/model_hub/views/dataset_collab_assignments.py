"""Workspace-scoped assignment reads and atomic row/run assignment mutations."""

from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.organization_membership import OrganizationMembership
from model_hub.models.dataset_collab_assignments import DatasetCollabAssignment
from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.dataset_collab_assignments import (
    MAX_ROWS,
    MEMBER_ERROR,
    ROW_ERROR,
    AssignmentCreateResponseSerializer,
    AssignmentCreateSerializer,
    AssignmentListResponseSerializer,
    AssignmentPatchResponseSerializer,
    AssignmentPatchSerializer,
    AssignmentQuerySerializer,
    AssignmentSerializer,
)
from model_hub.services.dataset_row_state import shown_rows
from model_hub.services.results_catalog import live_runs
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.views.develop_dataset import (
    _request_dataset_queryset,
    _request_row_queryset,
)
from tfc.middleware.workspace_context import get_current_workspace
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope, error_details


class AssignmentError(APIException):
    pass


def refuse(message, status=400):
    error = AssignmentError(message)
    error.status_code = status
    raise error


def validation_error(errors):
    # Keep the prototype's toast sentence and structured field diagnostics.
    details = error_details(errors)
    for value in errors.values():
        if value == ["Unknown field."]:
            errors = value
            break
    while isinstance(errors, (dict, list)):
        errors = next(iter(errors.values())) if isinstance(errors, dict) else errors[0]
    return Response(build_error_envelope(str(errors), details=details), status=400)


def person(user):
    return {"id": str(user.id), "name": user.name or user.email}


def success(result, status=200):
    return Response({"status": True, "result": result}, status=status)


class AssignmentScopeView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [BoundedJSONParser]

    @primary_required
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.workspace = getattr(request, "workspace", None) or get_current_workspace()
        if not self.workspace or not request.user.can_access_workspace(self.workspace):
            refuse("Dataset not found", 404)
        self.dataset = (
            _request_dataset_queryset(request).filter(pk=kwargs["dataset_id"]).first()
        )
        if self.dataset is None:
            refuse("Dataset not found", 404)
        self.can_edit = request.user.can_write_to_workspace(self.workspace)

    def handle_exception(self, exc):
        if isinstance(exc, AssignmentError):
            return Response(
                build_error_envelope(str(exc.detail), status_code=exc.status_code),
                status=exc.status_code,
            )
        return super().handle_exception(exc)

    def lock_dataset(self, request):
        # Lock only the parent, not the nullable default-workspace join.
        dataset = (
            _request_dataset_queryset(request)
            .select_for_update(
                of=("self",),
            )
            .filter(pk=self.dataset.pk)
            .first()
        )
        if dataset is None:
            refuse("Dataset not found", 404)

    def members(self):
        memberships = OrganizationMembership.no_workspace_objects.filter(
            organization_id=self.dataset.organization_id,
            is_active=True,
            deleted=False,
            user__is_active=True,
        ).select_related("user")
        members = [
            {
                **person(m.user),
                "email": m.user.email,
                "can_view": m.user.can_access_workspace(self.workspace),
            }
            for m in memberships
        ]
        return sorted(members, key=lambda m: (m["name"], m["id"]))

    def assignee(self, identity):
        member = next((m for m in self.members() if m["id"] == str(identity)), None)
        if member is None:
            refuse(MEMBER_ERROR)
        if not member["can_view"]:  # type: ignore[index]
            refuse(f"{member['name']} can't view this dataset.")  # type: ignore[index]
        return member

    def run(self, run_id):
        run = live_runs(self.dataset).filter(pk=run_id).first()
        if run is None:
            refuse("That run doesn't exist.")
        return run

    def run_examples(self, version_id):
        # A soft-deleted legacy row does not remove an immutable run example.
        return DatasetVersionItem.no_workspace_objects.filter(
            Q(legacy_row__isnull=True) | Q(legacy_row__dataset=self.dataset),
            dataset_version_id=version_id,
            deleted=False,
        )

    def assignments(self, request):
        examples = self.run_examples(OuterRef("run__dataset_version_id")).filter(
            example_id=OuterRef("example_id"),
        )
        return DatasetCollabAssignment.objects.filter(
            Q(run__isnull=True, row__in=_request_row_queryset(request, self.dataset))
            | (Q(run__in=live_runs(self.dataset).values("pk")) & Q(Exists(examples))),
            Q(row__dataset=self.dataset) | Q(row__isnull=True),
            dataset=self.dataset,
        ).order_by("row__order", "created_at", "pk")


class DatasetAssignmentsView(AssignmentScopeView):
    @validated_request(
        query_serializer=AssignmentQuerySerializer,
        responses={200: AssignmentListResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        validation_error_response=validation_error,
        operation_id="dataset_assignments_list",
    )
    @primary_required
    def get(self, request, dataset_id):
        query = request.validated_query_data
        assignments = self.assignments(request)
        run_id = None
        # Each number here opens the grid on those rows; it hides archived rows.
        population = (
            shown_rows(_request_row_queryset(request, self.dataset))
            .order_by("order", "pk")
            .values_list("pk", flat=True)
        )
        if "run_id" in query:
            try:
                run_id = UUID(query["run_id"]) if query["run_id"] else None
            except ValueError:
                refuse("That run doesn't exist.")
            assignments = assignments.filter(run_id=run_id)
            if run_id:
                run = self.run(run_id)
                population = (
                    self.run_examples(run.dataset_version_id)
                    .order_by("example_id")
                    .values_list("example_id", flat=True)
                )
                assignments = assignments.filter(example_id__in=population)
        if not run_id:
            # Grid summaries omit deleted rows and unmapped native examples.
            assignments = assignments.filter(row__in=population)

        def identity_of(assignment):
            return assignment.example_id if run_id else assignment.row_id

        all_assignments = list(assignments)
        who = query["assignee"]
        identity = str(request.user.id) if who == "me" else who
        scoped = [
            a
            for a in all_assignments
            if who in ("anyone", "nobody") or a.assignee["id"] == identity
        ]
        opened = [a for a in scoped if a.status == "open"]
        all_open = [a for a in all_assignments if a.status == "open"]
        taken = {identity_of(a) for a in all_open}
        # Every read shows this number: the database counts, no row is walked.
        # The taken ones were filtered to this population above.
        unassigned = population.count() - len(taken)
        people_by_id: dict[str, dict[str, Any]] = {}
        for assignment in all_open:
            entry = people_by_id.setdefault(
                assignment.assignee["id"],
                {
                    **assignment.assignee,
                    "open": 0,
                    "rows": set(),
                },
            )
            entry["open"] += 1
            entry["rows"].add(identity_of(assignment))
        people = [{**p, "rows": len(p["rows"])} for p in people_by_id.values()]
        selected_status = query["status"]
        if selected_status not in ("open", "done", "all"):
            selected_status = "open"
        selected = [a for a in scoped if selected_status in ("all", a.status)]
        row_ids = list(dict.fromkeys(str(identity_of(a)) for a in selected))
        if who == "nobody":
            # As many as one assignment takes; the count says how many there are.
            first = population[: MAX_ROWS + len(taken)]
            selected = []
            row_ids = [str(pk) for pk in first if pk not in taken][:MAX_ROWS]
        zone = ZoneInfo(query["timezone"])
        today = timezone.localdate(timezone.now(), zone)
        return success(
            {
                "assignments": AssignmentSerializer(selected, many=True).data,
                "row_ids": row_ids,
                "counts": {
                    "open": len(opened),
                    "overdue": sum(
                        a.due_at is not None
                        and timezone.localdate(a.due_at, zone) < today
                        for a in opened
                    ),
                    "done": sum(a.status == "done" for a in scoped),
                    "unassigned": unassigned,
                },
                "open_rows": len({identity_of(a) for a in opened}),
                "people": sorted(people, key=lambda p: (-p["open"], p["name"])),
                "limits": {"max_rows": MAX_ROWS},
                # Rows are assigned to people who can open this workspace.
                "members": [m for m in self.members() if m["can_view"]],
                "me": {
                    **person(request.user),
                    "perms": {
                        "view": True,
                        "edit": self.can_edit,
                    },
                },
            }
        )

    @validated_request(
        request_serializer=AssignmentCreateSerializer,
        responses={
            201: AssignmentCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        validation_error_response=validation_error,
        operation_id="dataset_assignments_create",
    )
    @primary_required
    @transaction.atomic
    def post(self, request, dataset_id):
        if not self.can_edit:
            refuse("You need edit access to this dataset to assign rows.", 403)
        self.lock_dataset(request)
        data = request.validated_data
        row_ids, run_id = data["row_ids"], data.get("run_id")
        rows = _request_row_queryset(request, self.dataset)
        if run_id is None:
            mapping = {
                pk: pk
                for pk in rows.filter(pk__in=row_ids).values_list("pk", flat=True)
            }
        else:
            run = self.run(run_id)
            mapping = dict(
                self.run_examples(run.dataset_version_id)
                .filter(
                    example_id__in=row_ids,
                )
                .values_list("example_id", "legacy_row_id")
            )
        if set(mapping) != set(row_ids):
            refuse(ROW_ERROR)
        member = self.assignee(data["assignee_id"])
        batch_id, created, moved = f"asgb:{uuid4()}", [], []
        for submitted_id in row_ids:
            identity = {"example_id" if run_id else "row_id": submitted_id}
            assignment = DatasetCollabAssignment.objects.filter(
                dataset=self.dataset,
                run_id=run_id,
                status="open",
                **identity,
            ).first()
            if assignment is None:
                assignment = DatasetCollabAssignment(
                    dataset=self.dataset,
                    row_id=mapping[submitted_id],
                    run_id=run_id,
                    example_id=submitted_id if run_id else None,
                )
            elif assignment.assignee["id"] != member["id"]:
                moved.append({"row_id": str(submitted_id), "from": assignment.assignee})
            assignment.assignee = {key: member[key] for key in ("id", "name")}
            assignment.assigned_by = person(request.user)
            assignment.note, assignment.due_at = data["note"], data["due_at"]
            assignment.batch_id = batch_id
            assignment.save()
            created.append(assignment)
        return success(
            {
                "created": len(created),
                "moved": moved,
                "batch_id": batch_id,
                "assignments": AssignmentSerializer(created, many=True).data,
            },
            201,
        )


class DatasetAssignmentDetailView(AssignmentScopeView):
    # Only this view permits a status-only write by its assignee. Every other
    # mutation below requires the standard can_write_to_workspace check.
    workspace_write_exempt = True

    @validated_request(
        request_serializer=AssignmentPatchSerializer,
        responses={200: AssignmentPatchResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        validation_error_response=validation_error,
        operation_id="dataset_assignment_patch",
    )
    @primary_required
    @transaction.atomic
    def patch(self, request, dataset_id, assignment_id):
        self.lock_dataset(request)
        assignment = self.assignments(request).filter(pk=assignment_id).first()
        if assignment is None:
            refuse("Assignment not found", 404)
        data = request.validated_data
        status_only = set(data) == {"status"}
        mine = assignment.assignee["id"] == str(request.user.id)
        if not self.can_edit and not (status_only and mine):
            refuse(
                "Only the assignee or an editor can mark this done."
                if status_only
                else "You need edit access to this dataset to change assignments.",
                403,
            )
        if data.get("unassign") is True:
            removed = AssignmentSerializer(assignment).data
            assignment.delete()
            return success({"assignment": None, "unassigned": True, "removed": removed})
        extra = {}
        reopening = (status_only and data["status"] == "open") or "assignee_id" in data
        if reopening:
            conflict = (
                DatasetCollabAssignment.objects.filter(
                    dataset=self.dataset,
                    run_id=assignment.run_id,
                    status="open",
                    **(
                        {"example_id": assignment.example_id}
                        if assignment.run_id
                        else {"row_id": assignment.row_id}
                    ),
                )
                .exclude(pk=assignment.pk)
                .exists()
            )
            if conflict:
                refuse("This row already has an open assignment.", 409)
            assignment.status = "open"
            assignment.done_at = assignment.done_by = None
        if status_only:
            assignment.status = data["status"]
            if assignment.status == "done":
                assignment.done_at = timezone.now()
                assignment.done_by = person(request.user)
        elif "assignee_id" in data:
            member = self.assignee(data["assignee_id"])
            assignment.assignee = {key: member[key] for key in ("id", "name")}
            assignment.assigned_by = person(request.user)
            extra["reassigned"] = member
        elif "due_at" in data:
            assignment.due_at = data["due_at"]
        else:
            refuse("Nothing to change.")
        assignment.save()
        return success({"assignment": AssignmentSerializer(assignment).data, **extra})
