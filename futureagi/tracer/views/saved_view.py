import copy

import structlog
from django.conf import settings
from django.db import IntegrityError, models, transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from drf_yasg import openapi
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from tfc.constants.roles import RolePermissions
from tfc.routers import uses_db
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ManagementAPIErrorResponseSerializer
from tfc.utils.base_viewset import BaseModelViewSetMixin
from tfc.utils.general_methods import GeneralMethods
from tracer.db_routing import DATABASE_FOR_SAVED_VIEW_LIST
from tracer.models.project import Project
from tracer.models.saved_view import SavedView, SavedViewTabOrder
from tracer.serializers.saved_view import (
    SavedViewConflictResponseSerializer,
    SavedViewCreateSerializer,
    SavedViewDeleteQuerySerializer,
    SavedViewDetailResponseSerializer,
    SavedViewDetailSerializer,
    SavedViewDuplicateSerializer,
    SavedViewForbiddenResponseSerializer,
    SavedViewListQuerySerializer,
    SavedViewListResponseSerializer,
    SavedViewListSerializer,
    SavedViewMessageResponseSerializer,
    SavedViewNotFoundResponseSerializer,
    SavedViewOrderConflictResponseSerializer,
    SavedViewPreconditionResponseSerializer,
    SavedViewReorderResponseSerializer,
    SavedViewReorderSerializer,
    SavedViewUpdateSerializer,
)
from tracer.views.trace_session import (
    _project_queryset_for_request,
    _project_workspace_scope_q,
)

logger = structlog.get_logger(__name__)

READ_ERRORS = {
    400: ManagementAPIErrorResponseSerializer,
    404: SavedViewNotFoundResponseSerializer,
}
WRITE_ERRORS = {
    **READ_ERRORS,
    403: SavedViewForbiddenResponseSerializer,
    409: SavedViewConflictResponseSerializer,
    428: SavedViewPreconditionResponseSerializer,
}

DEFAULT_TABS = [
    {"key": "traces", "label": "Traces", "tab_type": "traces"},
    {"key": "spans", "label": "Spans", "tab_type": "spans"},
    {"key": "voice", "label": "Voice", "tab_type": "voice"},
]


class SavedViewViewSet(BaseModelViewSetMixin, ModelViewSet):
    _gm = GeneralMethods()
    _workspace_roles: dict[object, object]
    permission_classes = [IsAuthenticated]
    serializer_class = SavedViewListSerializer
    lookup_value_regex = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"

    def get_queryset(self):
        queryset = super().get_queryset()
        project_id = self.request.query_params.get("project_id")
        tab_type = self.request.query_params.get("tab_type")
        if project_id:
            queryset = queryset.filter(
                _project_workspace_scope_q(self.request),
                project_id=project_id,
            )
        else:
            # Workspace-scoped views (project-null). Only personal visibility
            # is meaningful here since there's no project to share against.
            queryset = queryset.filter(
                project__isnull=True,
                workspace=self.request.workspace,
                created_by=self.request.user,
                visibility="personal",
            ).exclude(tab_type=SavedView.DATASET_LIST_TAB)
            if tab_type:
                queryset = queryset.filter(tab_type=tab_type)
            return queryset.select_related(
                "created_by", "updated_by", "workspace__organization"
            )

        # Show personal views for current user + all project-shared views
        queryset = queryset.filter(
            models.Q(created_by=self.request.user, visibility="personal")
            | models.Q(visibility="project")
        )
        return queryset.select_related(
            "created_by", "updated_by", "workspace__organization"
        )

    def get_serializer_class(self):
        if self.action == "retrieve":
            return SavedViewDetailSerializer
        return SavedViewListSerializer

    def _mutation_policy(self, instance):
        # Default-workspace expansion can return records from several workspaces.
        # Memoize role lookups per record workspace, never per serializer row.
        if not hasattr(self, "_workspace_roles"):
            self._workspace_roles = {}
        if instance.workspace_id not in self._workspace_roles:
            get_workspace_role = getattr(self.request.user, "get_workspace_role", None)
            self._workspace_roles[instance.workspace_id] = (
                get_workspace_role(instance.workspace)
                if callable(get_workspace_role)
                else None
            )
        owner = (
            instance.created_by_id is not None
            and instance.created_by_id == self.request.user.id
        )
        role = self._workspace_roles[instance.workspace_id]
        can_write = role in RolePermissions.WRITE_ACCESS_ROLES
        # A view shared with the project is maintained by everyone who can
        # write to the workspace; a personal view only by its owner.
        can_change = can_write and (owner or instance.visibility == "project")
        return {
            "is_owner": owner,
            "can_edit": can_change,
            "can_delete": can_change,
        }

    def get_serializer_context(self):
        return {**super().get_serializer_context(), "policy": self._mutation_policy}

    def _detail(self, instance):
        return SavedViewDetailSerializer(
            instance, context=self.get_serializer_context()
        ).data

    @staticmethod
    def _require_expected_revision():
        return bool(getattr(settings, "SAVED_VIEW_REQUIRE_EXPECTED_REVISION", False))

    def _revision_required(self):
        return self._gm.custom_error_response(
            428,
            "This view was loaded without a revision. Refresh the page and try again.",
            code="revision_required",
        )

    def _conflict(self, current):
        return self._gm.custom_error_response(
            409,
            {
                "message": "This view changed since you loaded it.",
                "current": current,
            },
            code="revision_conflict",
        )

    @staticmethod
    def _effective_order(stored, views):
        ids = [str(view.id) for view in views]
        present = set(ids)
        effective = list(dict.fromkeys(pk for pk in stored if pk in present))
        seen = set(effective)
        effective.extend(pk for pk in ids if pk not in seen)
        return effective

    @staticmethod
    def _merge_order(current, requested):
        moved, slots = set(requested), iter(requested)
        return [next(slots) if pk in moved else pk for pk in current]

    def _order_bucket(self, project_id, tab_type):
        return {
            "user": self.request.user,
            "workspace": self.request.workspace,
            "project_id": project_id or None,
            "tab_type": None if project_id else tab_type,
        }

    @staticmethod
    def _order_data(record):
        return {
            "revision": record.revision if record else 0,
            "order": record.order if record else [],
        }

    # ------------------------------------------------------------------
    # LIST — returns default tabs + custom views + personal tab order
    # ------------------------------------------------------------------

    @uses_db(DATABASE_FOR_SAVED_VIEW_LIST, feature_key="feature:saved_view_list")
    @validated_request(
        query_serializer=SavedViewListQuerySerializer,
        responses={200: SavedViewListResponseSerializer, **READ_ERRORS},
    )
    def list(self, request, *args, **kwargs):
        try:
            project_id = request.query_params.get("project_id")
            if project_id:
                # The project must belong to the caller's organization and
                # workspace. Stays on `default`: Project isn't opted in to
                # replica routing, and a stale 404 here would be confusing
                # right after a project create.
                try:
                    _project_queryset_for_request(request).get(id=project_id)
                except Project.DoesNotExist:
                    return self._gm.not_found("Project not found.")

            bucket = self._order_bucket(
                project_id, request.query_params.get("tab_type")
            )
            if request.query_params.get("consistency") == "primary":
                queryset = self.get_queryset().using("default")
                order = (
                    SavedViewTabOrder.objects.using("default").filter(**bucket).first()
                )
            else:
                # Route the saved-view list read to the replica when the
                # feature key is opted in. See tracer/db_routing.py.
                queryset = self.get_queryset().using(DATABASE_FOR_SAVED_VIEW_LIST)
                order = (
                    SavedViewTabOrder.objects.using(DATABASE_FOR_SAVED_VIEW_LIST)
                    .filter(**bucket)
                    .first()
                )
            views = list(queryset.order_by("position", "created_at"))
            by_id = {str(view.id): view for view in views}
            stored = order.order if order else []
            effective = self._effective_order(stored, views)
            serializer = SavedViewListSerializer(
                [by_id[pk] for pk in effective],
                many=True,
                context=self.get_serializer_context(),
            )

            return self._gm.success_response(
                {
                    "default_tabs": DEFAULT_TABS,
                    "custom_views": serializer.data,
                    "tab_order": {
                        "revision": order.revision if order else 0,
                        "order": effective,
                    },
                }
            )
        except Exception as e:
            logger.error(f"Failed to list saved views: {e}", exc_info=True)
            return self._gm.bad_request("Failed to list saved views.")

    # ------------------------------------------------------------------
    # RETRIEVE
    # ------------------------------------------------------------------

    @validated_request(
        query_serializer=SavedViewListQuerySerializer,
        responses={200: SavedViewDetailResponseSerializer, **READ_ERRORS},
    )
    def retrieve(self, request, *args, **kwargs):
        try:
            instance = (
                get_object_or_404(
                    self.get_queryset().using("default"), pk=kwargs[self.lookup_field]
                )
                if request.query_params.get("consistency") == "primary"
                else self.get_object()
            )
            serializer = SavedViewDetailSerializer(
                instance, context=self.get_serializer_context()
            )
            return self._gm.success_response(serializer.data)
        except (Http404, SavedView.DoesNotExist):
            return self._gm.not_found("Saved view not found.")
        except Exception as e:
            logger.error(f"Failed to retrieve saved view: {e}", exc_info=True)
            return self._gm.bad_request("Failed to retrieve saved view.")

    # ------------------------------------------------------------------
    # CREATE
    # ------------------------------------------------------------------

    @validated_request(
        SavedViewCreateSerializer,
        strict_request_validation=False,
        responses={200: SavedViewDetailResponseSerializer, **READ_ERRORS},
    )
    def create(self, request, *args, **kwargs):
        try:
            serializer = SavedViewCreateSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            data = serializer.validated_data
            project_id = data.pop("project_id", None)

            project = None
            if project_id:
                try:
                    project = _project_queryset_for_request(request).get(id=project_id)
                except Project.DoesNotExist:
                    return self._gm.not_found("Project not found.")
            else:
                # Workspace-scoped saved views are personal-only (no project to share against)
                data["visibility"] = "personal"
            if (data.get("config") or {}).get("display_template") is not None and (
                project is None or data.get("tab_type") != "traces"
            ):
                return self._gm.bad_request(
                    "Custom display templates are only supported on project-scoped saved trace views."
                )

            scope_qs = SavedView.scoped(
                request.user,
                project=project,
                workspace=request.workspace,
                tab_type=data.get("tab_type"),
            )

            # Calculate next position (scoped to the same bucket as the new view)
            max_position = scope_qs.aggregate(max_pos=models.Max("position")).get(
                "max_pos"
            )
            next_position = (max_position or 0) + 1

            # Reject duplicates with a clear error instead of silently upserting.
            if scope_qs.filter(name=data["name"]).exists():
                return self._gm.bad_request(
                    f"A view named '{data['name']}' already exists."
                )

            saved_view = SavedView(
                project=project,
                workspace=request.workspace,
                created_by=request.user,
                position=next_position,
                **data,
            )
            try:
                saved_view.save()
            except IntegrityError:
                return self._gm.bad_request(
                    f"A view named '{data['name']}' already exists."
                )

            response_serializer = SavedViewDetailSerializer(
                saved_view, context=self.get_serializer_context()
            )
            return self._gm.success_response(response_serializer.data)
        except Exception as e:
            logger.error(f"Failed to create saved view: {e}", exc_info=True)
            return self._gm.bad_request("Failed to create saved view.")

    # ------------------------------------------------------------------
    # UPDATE / PARTIAL UPDATE
    # ------------------------------------------------------------------

    @validated_request(
        SavedViewUpdateSerializer,
        strict_request_validation=False,
        responses={200: SavedViewDetailResponseSerializer, **WRITE_ERRORS},
    )
    def update(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                # Lock only the saved view: nullable creator joins cannot be locked.
                instance = (
                    self.get_queryset()
                    .select_for_update(of=("self",))
                    .get(pk=kwargs[self.lookup_field])
                )
                if not self._mutation_policy(instance)["can_edit"]:
                    return self._gm.forbidden_response(
                        "You need write access to this workspace to change this view."
                    )
                if "expected_revision" in request.data:
                    try:
                        expected = (
                            SavedViewUpdateSerializer()
                            .fields["expected_revision"]
                            .run_validation(request.data["expected_revision"])
                        )
                    except serializers.ValidationError as exc:
                        return self._gm.bad_request(exc.detail)
                    if instance.revision != expected:
                        return self._conflict(self._detail(instance))
                elif self._require_expected_revision():
                    return self._revision_required()

                # Validate body only after access, permission, and revision checks.
                partial = kwargs.get("partial", False)
                serializer = SavedViewUpdateSerializer(
                    data=request.data, partial=partial
                )
                if not serializer.is_valid():
                    return self._gm.bad_request(serializer.errors)

                data = dict(serializer.validated_data)
                data.pop("expected_revision", None)
                if instance.project_id is None and data.get("visibility") == "project":
                    data["visibility"] = "personal"
                if (data.get("config") or {}).get("display_template") is not None and (
                    instance.project_id is None or instance.tab_type != "traces"
                ):
                    return self._gm.bad_request(
                        "Custom display templates are only supported on project-scoped saved trace views."
                    )

                # Reject renaming onto a name that already exists in the same scope.
                new_name = data.get("name")
                if new_name and new_name != instance.name:
                    duplicate_exists = (
                        SavedView.scoped(
                            instance.created_by,
                            project=instance.project,
                            workspace=instance.workspace,
                            tab_type=instance.tab_type,
                        )
                        .filter(name=new_name)
                        .exclude(id=instance.id)
                        .exists()
                    )
                    if duplicate_exists:
                        return self._gm.bad_request(
                            f"A view named '{new_name}' already exists."
                        )

                for attr, value in data.items():
                    setattr(instance, attr, value)
                instance.updated_by = request.user
                instance.revision += 1
                instance.save()
                return self._gm.success_response(self._detail(instance))
        except (Http404, SavedView.DoesNotExist):
            return self._gm.not_found("Saved view not found.")
        except IntegrityError:
            return self._gm.bad_request("A view with this name already exists.")
        except Exception:
            logger.error("Failed to update saved view", exc_info=True)
            return self._gm.bad_request("Failed to update saved view.")

    @validated_request(
        SavedViewUpdateSerializer,
        strict_request_validation=False,
        responses={200: SavedViewDetailResponseSerializer, **WRITE_ERRORS},
    )
    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    # ------------------------------------------------------------------
    # DESTROY (soft delete)
    # ------------------------------------------------------------------

    @validated_request(
        responses={200: SavedViewMessageResponseSerializer, **WRITE_ERRORS},
        manual_parameters=[
            openapi.Parameter(
                "expected_revision",
                openapi.IN_QUERY,
                type=openapi.TYPE_INTEGER,
                required=False,
                minimum=1,
            ),
            openapi.Parameter(
                "project_id",
                openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                format="uuid",
            ),
        ],
    )
    def destroy(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                instance = (
                    self.get_queryset()
                    .select_for_update(of=("self",))
                    .get(pk=kwargs[self.lookup_field])
                )
                if not self._mutation_policy(instance)["can_delete"]:
                    return self._gm.forbidden_response(
                        "You need write access to this workspace to change this view."
                    )
                if "expected_revision" in request.query_params:
                    serializer = SavedViewDeleteQuerySerializer(
                        data=request.query_params
                    )
                    if not serializer.is_valid():
                        return self._gm.bad_request(serializer.errors)
                    expected = serializer.validated_data.get("expected_revision")
                    if expected is None:
                        return self._gm.bad_request(
                            {"expected_revision": ["A valid integer is required."]}
                        )
                    if instance.revision != expected:
                        return self._conflict(self._detail(instance))
                elif self._require_expected_revision():
                    return self._revision_required()

                instance.delete()  # BaseModel soft delete
                return self._gm.success_response({"message": "View deleted."})
        except (Http404, SavedView.DoesNotExist):
            return self._gm.not_found("Saved view not found.")
        except Exception:
            logger.error("Failed to delete saved view", exc_info=True)
            return self._gm.bad_request("Failed to delete saved view.")

    # ------------------------------------------------------------------
    # DUPLICATE
    # ------------------------------------------------------------------

    @validated_request(
        SavedViewDuplicateSerializer,
        strict_request_validation=False,
        query_serializer=SavedViewListQuerySerializer,
        responses={200: SavedViewDetailResponseSerializer, **READ_ERRORS},
    )
    @action(detail=True, methods=["post"], url_path="duplicate")
    def duplicate(self, request, *args, **kwargs):
        try:
            original = self.get_object()

            scope_qs = SavedView.scoped(
                request.user,
                project=original.project,
                workspace=request.workspace,
                tab_type=original.tab_type,
            )

            # Calculate next position
            max_position = scope_qs.aggregate(max_pos=models.Max("position")).get(
                "max_pos"
            )
            next_position = (max_position or 0) + 1

            # Resolve a free name: an explicit requested name that collides is
            # rejected (same contract as create/update); the auto-generated
            # copy name is uniquified so repeat duplicates keep working.
            existing_names = set(scope_qs.values_list("name", flat=True))
            max_len = SavedView._meta.get_field("name").max_length or 255
            requested_name = request.data.get("name")
            if requested_name is not None and not isinstance(requested_name, str):
                return self._gm.bad_request("View name must be a string.")
            if isinstance(requested_name, str):
                requested_name = requested_name.strip()
            if requested_name:
                if len(requested_name) > max_len:
                    return self._gm.bad_request(
                        "View name cannot exceed 255 characters."
                    )
                new_name = requested_name
                if new_name in existing_names:
                    return self._gm.bad_request(
                        f"A view named '{new_name}' already exists."
                    )
            elif requested_name == "":
                return self._gm.bad_request("View name cannot be empty.")
            else:

                def copy_name(suffix):
                    label = " (Copy)" if suffix is None else f" (Copy {suffix})"
                    return f"{original.name[: max_len - len(label)]}{label}"

                new_name = copy_name(None)
                suffix = 2
                while new_name in existing_names:
                    new_name = copy_name(suffix)
                    suffix += 1

            new_view = SavedView(
                project=original.project,
                workspace=request.workspace,
                created_by=request.user,
                name=new_name,
                tab_type=original.tab_type,
                visibility="personal",
                position=next_position,
                icon=original.icon,
                config=copy.deepcopy(original.config),
            )
            try:
                new_view.save()
            except IntegrityError:
                return self._gm.bad_request(
                    f"A view named '{new_name}' already exists."
                )

            response_serializer = SavedViewDetailSerializer(
                new_view, context=self.get_serializer_context()
            )
            return self._gm.success_response(response_serializer.data)
        except (Http404, SavedView.DoesNotExist):
            return self._gm.not_found("Saved view not found.")
        except Exception as e:
            logger.error(f"Failed to duplicate saved view: {e}", exc_info=True)
            return self._gm.bad_request("Failed to duplicate saved view.")

    # ------------------------------------------------------------------
    # REORDER
    # ------------------------------------------------------------------

    @validated_request(
        SavedViewReorderSerializer,
        strict_request_validation=False,
        responses={
            200: SavedViewReorderResponseSerializer,
            **WRITE_ERRORS,
            409: SavedViewOrderConflictResponseSerializer,
        },
    )
    @action(detail=False, methods=["post"], url_path="reorder")
    def reorder(self, request, *args, **kwargs):
        try:
            has_expected_revision = "expected_revision" in request.data
            if not has_expected_revision and self._require_expected_revision():
                return self._revision_required()

            serializer = SavedViewReorderSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            data = serializer.validated_data
            project_id = data.get("project_id")
            tab_type = data.get("tab_type")
            expected_revision = data.get("expected_revision")
            bucket = self._order_bucket(project_id, tab_type)
            requested = [
                str(item["id"])
                for item in sorted(data["order"], key=lambda item: item["position"])
            ]

            # Start with the same workspace conventions as list, scoped by the
            # submitted bucket rather than the list query parameters.
            accessible = super().get_queryset()
            if project_id:
                if (
                    not _project_queryset_for_request(request)
                    .filter(pk=project_id)
                    .exists()
                ):
                    return self._gm.custom_error_response(
                        400, "The requested order is invalid.", code="invalid_order"
                    )
                accessible = accessible.filter(
                    _project_workspace_scope_q(request),
                    project_id=project_id,
                ).filter(
                    models.Q(created_by=request.user, visibility="personal")
                    | models.Q(visibility="project")
                )
            else:
                accessible = accessible.filter(
                    project__isnull=True,
                    workspace=request.workspace,
                    tab_type=tab_type,
                    created_by=request.user,
                    visibility="personal",
                )

            accessible_ids = {str(pk) for pk in accessible.values_list("id", flat=True)}
            if not set(requested).issubset(accessible_ids):
                return self._gm.custom_error_response(
                    400, "The requested order is invalid.", code="invalid_order"
                )

            with transaction.atomic():
                record = (
                    SavedViewTabOrder.objects.select_for_update()
                    .filter(**bucket)
                    .first()
                )
                if (
                    expected_revision is not None
                    and (record.revision if record else 0) != expected_revision
                ):
                    return self._conflict(self._order_data(record))
                ordered_views = list(accessible.order_by("position", "created_at"))
                merged = self._merge_order(
                    self._effective_order(
                        record.order if record else [], ordered_views
                    ),
                    requested,
                )
                if record:
                    record.order = merged
                    record.revision += 1
                    record.save()
                else:
                    try:
                        # Savepoint keeps the outer transaction usable after a
                        # concurrent first write wins the unique constraint.
                        with transaction.atomic():
                            record = SavedViewTabOrder.objects.create(
                                **bucket, order=merged
                            )
                    except IntegrityError:
                        current = SavedViewTabOrder.objects.select_for_update().get(
                            **bucket
                        )
                        if expected_revision is not None:
                            return self._conflict(self._order_data(current))
                        current.order = self._merge_order(
                            self._effective_order(current.order, ordered_views),
                            requested,
                        )
                        current.revision += 1
                        current.save()
                        record = current
                return self._gm.success_response(
                    {
                        "message": "Views reordered.",
                        "tab_order": self._order_data(record),
                    }
                )
        except Exception:
            logger.error("Failed to reorder saved views", exc_info=True)
            return self._gm.bad_request("Failed to reorder saved views.")
