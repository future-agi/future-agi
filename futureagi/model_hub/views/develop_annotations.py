import ast
import json
import traceback
import uuid
from typing import Any

import numpy as np
import pandas as pd
import requests
import structlog
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Case, CharField, Q, Value, When
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, MethodNotAllowed, NotFound
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import is_support_session
from accounts.models import User
from accounts.permissions import RefusesSupportSession
from accounts.utils import get_request_organization
from agentic_eval.core.embeddings.embedding_manager import (
    EmbeddingManager,
)
from agentic_eval.core.embeddings.serving_client import (
    SERVING_UNAVAILABLE_MESSAGE,
    require_serving,
)

# from ee.agenthub.feedback_agent_updated.utils import RAG
from model_hub.models import AnnotationTask
from model_hub.models.choices import (
    AnnotationTypeChoices,
    CellStatus,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_annotations import Annotations, AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.serializers.annotation import AnnotationTaskSerializer
from model_hub.serializers.dataset_summary import DatasetSummaryQuerySerializer
from model_hub.serializers.develop_annotations import (
    AnnotateRowQuerySerializer,
    AnnotationActionMessageResponseSerializer,
    AnnotationLabelCreateResponseSerializer,
    AnnotationLabelRestoreResponseSerializer,
    AnnotationLabelsListQuerySerializer,
    AnnotationsLabelsSerializer,
    AnnotationsSerializer,
    AnnotationSummaryResponseSerializer,
    AnnotationTaskListQuerySerializer,
    BulkDestroyAnnotationsRequestSerializer,
    BulkDestroyAnnotationsResponseSerializer,
    PreviewAnnotationsRequestSerializer,
    PreviewAnnotationsResponseSerializer,
    ResetAnnotationsRequestSerializer,
    UpdateAnnotationCellsRequestSerializer,
    UserSerializer,
)
from model_hub.services.annotation_label_archive import archive_label
from model_hub.services.dataset_summary_scope import resolve_summary_row_ids
from model_hub.utils.auto_annotate import generate_annotations_task
from model_hub.utils.utils import corpus_builder
from tfc.constants.levels import Level
from tfc.ee_gating import FeatureUnavailable
from tfc.permissions.utils import get_org_membership, is_workspace_admin
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiTextErrorResponseSerializer,
    EmptyRequestSerializer,
)
from tfc.utils.base_viewset import (
    BaseModelViewSetMixinWithUserOrg,
    no_workspace_q,
    reads_every_workspace_of,
    workspace_q,
)
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination

logger = structlog.get_logger(__name__)

ERROR_RESPONSES = {
    400: ApiTextErrorResponseSerializer,
    403: ApiTextErrorResponseSerializer,
    500: ApiTextErrorResponseSerializer,
}


class _AnnotationListPagination(ExtendedPageNumberPagination):
    """The query serializers accept ``limit`` up to 500; keep that cap."""

    max_page_size = 500


class AnnotationTaskViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = AnnotationTaskSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = _AnnotationListPagination

    @swagger_auto_schema(
        manual_parameters=[
            openapi.Parameter(
                "predictive_journey",
                openapi.IN_QUERY,
                description="Optional AI model id to filter annotation tasks.",
                type=openapi.TYPE_STRING,
                format=openapi.FORMAT_UUID,
                required=False,
            )
        ]
    )
    def list(self, request, *args, **kwargs):
        query_serializer = AnnotationTaskListQuerySerializer(data=request.query_params)
        if not query_serializer.is_valid():
            return GeneralMethods().bad_request(query_serializer.errors)
        return super().list(request, *args, **kwargs)

    def get_queryset(self):
        queryset = (
            AnnotationTask.objects.select_related(
                "ai_model", "organization", "workspace"
            )
            .prefetch_related("assigned_users")
            .filter(is_deleted=False)
            .order_by("-created_at")
        )

        org = getattr(self.request, "organization", None)
        if org is None or not hasattr(self.request, "workspace"):
            return queryset.none()
        queryset = queryset.filter(organization=org)

        workspace = getattr(self.request, "workspace", None)
        if workspace:
            if workspace.organization_id != org.pk:
                return queryset.none()
            if getattr(workspace, "is_default", False):
                queryset = queryset.filter(
                    Q(workspace=workspace)
                    | Q(
                        workspace__is_default=True,
                        workspace__organization=workspace.organization,
                    )
                    | Q(workspace__isnull=True)
                )
            else:
                queryset = queryset.filter(workspace=workspace)
        elif not reads_every_workspace_of(self.request, org):
            return queryset.none()

        query_serializer = AnnotationTaskListQuerySerializer(
            data=self.request.query_params
        )
        query_serializer.is_valid(raise_exception=True)
        predictive_journey = query_serializer.validated_data.get("predictive_journey")
        if predictive_journey:
            queryset = queryset.filter(ai_model_id=predictive_journey)

        return queryset


class AnnotationsLabelsViewSet(BaseModelViewSetMixinWithUserOrg, viewsets.ModelViewSet):
    serializer_class = AnnotationsLabelsSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = _AnnotationListPagination
    _gm = GeneralMethods()

    def get_permissions(self):
        # Support sessions may read labels, not change them.
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def _get_validated_query_params(self):
        if hasattr(self, "_validated_query_params"):
            return self._validated_query_params
        query_serializer = AnnotationLabelsListQuerySerializer(
            data=self.request.query_params
        )
        query_serializer.is_valid(raise_exception=True)
        self._validated_query_params = query_serializer.validated_data
        return self._validated_query_params

    def _scope_all_objects_to_request(self, queryset):
        """Scope an ``AnnotationsLabels.all_objects`` queryset to the request's
        workspace and organization, as the mixin does for live rows.

        The organization is the request's, else the user's active membership,
        and neither means no rows (``for_request_organization``).
        """
        request = getattr(self, "request", None)
        org = getattr(request, "organization", None)
        if request is None or org is None or not hasattr(request, "workspace"):
            return queryset.none()
        queryset = queryset.filter(organization=org)
        workspace = getattr(request, "workspace", None)
        if workspace:
            if workspace.organization_id != org.pk:
                return queryset.none()
            return queryset.filter(
                workspace_q(workspace, "workspace", AnnotationsLabels)
            )
        if not reads_every_workspace_of(request, org):
            return queryset.none()
        return queryset

    def get_queryset(self):
        if getattr(self, "action", None) == "restore":
            # Same scoped archived queryset the archived list uses.
            return self._scope_all_objects_to_request(
                AnnotationsLabels.all_objects.select_related("project").filter(
                    deleted=True
                )
            )
        query_params = self._get_validated_query_params()
        dataset_id = query_params.get("dataset")
        project_id = query_params.get("project_id")
        label_type = query_params.get("type")
        search = query_params.get("search")
        include_usage_count = query_params.get("include_usage_count", False)
        archived = query_params.get("archived")
        # ``include_archived=true`` returns soft-deleted labels alongside live
        # ones so the frontend can offer a "show archived" toggle. The mixin's
        # default queryset filters ``deleted=False``; using
        # ``AnnotationsLabels.all_objects`` bypasses that.
        include_archived = query_params.get("include_archived", False)

        if archived is True:
            queryset = self._scope_all_objects_to_request(
                AnnotationsLabels.all_objects.select_related("project").filter(
                    deleted=True
                )
            )
        elif include_archived:
            # Re-apply the mixin's workspace and organization scope here: this
            # list starts from all_objects, not the mixin's get_queryset.
            queryset = self._scope_all_objects_to_request(
                AnnotationsLabels.all_objects.select_related("project")
            )
        else:
            # Get base queryset with automatic filtering from mixin
            queryset = super().get_queryset().select_related("project")

        if project_id:
            queryset = queryset.filter(project_id=project_id)
            # Add output_type based on annotation type
            queryset = queryset.annotate(
                output_type=Case(
                    When(
                        type=AnnotationTypeChoices.CATEGORICAL.value,
                        then=Value("choices"),
                    ),
                    When(type=AnnotationTypeChoices.TEXT.value, then=Value("text")),
                    When(
                        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
                        then=Value("Pass/Fail"),
                    ),
                    default=Value("score"),
                    output_field=CharField(),
                )
            )

        if label_type:
            queryset = queryset.filter(type=label_type)

        if search:
            queryset = queryset.filter(name__icontains=search)

        if include_usage_count:
            from django.db.models import Count, Q
            from django.db.models.functions import Coalesce

            queryset = queryset.annotate(
                trace_annotations_count=Coalesce(
                    Count(
                        "annotation_label",
                        filter=Q(annotation_label__deleted=False),
                        distinct=True,
                    ),
                    Value(0),
                ),
                annotation_count=Coalesce(
                    Count(
                        "scores",
                        filter=Q(scores__deleted=False),
                        distinct=True,
                    ),
                    Value(0),
                ),
            )

        if dataset_id:
            valid_label_ids = []
            col_ids = Column.objects.filter(
                dataset_id=dataset_id, deleted=False
            ).values_list("id", flat=True)
            valid_column_ids = set(map(str, col_ids))
            for label in list(queryset):
                is_valid = True
                if label.type == AnnotationTypeChoices.CATEGORICAL.value:
                    input_columns = label.settings.get("inputs", [])
                    if input_columns:
                        for col_id in input_columns:
                            try:
                                if col_id not in valid_column_ids:
                                    is_valid = False
                                    break

                            except Exception:
                                is_valid = False
                                break

                if is_valid:
                    valid_label_ids.append(label.id)

            queryset = queryset.filter(id__in=valid_label_ids)

        return queryset.order_by("-created_at")

    def perform_create(self, serializer):
        try:
            serializer.save(
                organization=getattr(self.request, "organization", None)
                or self.request.user.organization
            )
            return self._gm.success_response("Annotation label created successfully")
        except ValidationError as e:
            raise serializers.ValidationError(e)  # noqa: B904
        except Exception as e:
            logger.exception(f"Error in annotation label creation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("ANNOTATION_LABEL_CREATION_FAILED")
            )

    def perform_update(self, serializer):
        try:
            serializer.save()
            return self._gm.success_response("Annotation label updated successfully")
        except ValidationError as e:
            raise serializers.ValidationError(e)  # noqa: B904
        except Exception as e:
            logger.exception(f"Error in annotation label updation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("ANNOTATION_LABEL_UPDATION_FAILED")
            )

    def perform_destroy(self, instance):
        try:
            archive_label(instance)
            return self._gm.success_response("Annotation label deleted successfully")
        except Exception as e:
            logger.exception(f"Error in annotation label deletion: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("ANNOTATION_LABEL_DELETION_FAILED")
            )

    def add_output_type(self, data):
        for item in data:
            label_type = item.get("type")
            if label_type == AnnotationTypeChoices.CATEGORICAL.value:
                item["output_type"] = "choices"
            elif label_type == AnnotationTypeChoices.TEXT.value:
                item["output_type"] = "text"
            elif label_type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
                item["output_type"] = "Pass/Fail"
            else:
                item["output_type"] = "score"

        return data

    @swagger_auto_schema(
        manual_parameters=[
            openapi.Parameter(
                "dataset",
                openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                format=openapi.FORMAT_UUID,
                required=False,
            ),
            openapi.Parameter(
                "project_id",
                openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                format=openapi.FORMAT_UUID,
                required=False,
            ),
            openapi.Parameter(
                "type",
                openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                enum=[choice.value for choice in AnnotationTypeChoices],
                required=False,
            ),
            openapi.Parameter(
                "search",
                openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                required=False,
            ),
            openapi.Parameter(
                "include_usage_count",
                openapi.IN_QUERY,
                type=openapi.TYPE_BOOLEAN,
                required=False,
            ),
            openapi.Parameter(
                "include_archived",
                openapi.IN_QUERY,
                type=openapi.TYPE_BOOLEAN,
                required=False,
            ),
            openapi.Parameter(
                "archived",
                openapi.IN_QUERY,
                type=openapi.TYPE_BOOLEAN,
                required=False,
            ),
        ],
        responses={200: AnnotationsLabelsSerializer(many=True), **ERROR_RESPONSES},
    )
    def list(self, request, *args, **kwargs):
        try:
            query_serializer = AnnotationLabelsListQuerySerializer(
                data=request.query_params
            )
            if not query_serializer.is_valid():
                return self._gm.bad_request(query_serializer.errors)
            self._validated_query_params = query_serializer.validated_data

            queryset = self.get_queryset()

            # Apply pagination
            page = self.paginate_queryset(queryset)
            if page is not None:
                serializer = self.get_serializer(page, many=True)
                data = serializer.data

                # Add output_type to each item
                data = self.add_output_type(data)

                return self.get_paginated_response(data)

            # If no pagination is applied, return all data
            serializer = self.get_serializer(queryset, many=True)
            data = serializer.data

            data = self.add_output_type(data)

            return self._gm.success_response(data)
        except Exception as e:
            logger.exception(f"Error in listing annotation labels: {str(e)}")
            return self._gm.internal_server_error_response(
                "Failed to list annotation labels"
            )

    @validated_request(
        request_serializer=AnnotationsLabelsSerializer,
        serializer_context=lambda request: {"request": request},
        responses={200: AnnotationLabelCreateResponseSerializer, **ERROR_RESPONSES},
    )
    def create(self, request, *args, **kwargs):
        """Custom create to provide clearer error responses in GM format."""
        serializer = request.validated_serializer

        try:
            serializer.save(organization=get_request_organization(request))
        except serializers.ValidationError as exc:
            # Serializer or model raised duplicate-label validation.
            detail = exc.detail
            logger.warning(f"Annotation label save failed: {detail}")
            return self._gm.bad_request(f"Annotation label creation failed: {detail}")
        except ValidationError as exc:
            # AnnotationsLabels.save() calls full_clean() which raises Django's
            # ValidationError on bad settings (e.g. numeric min >= max). Catch
            # it here so the API returns 400 instead of bubbling up to a 500.
            detail = exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            logger.warning(f"Annotation label save failed (model validation): {detail}")
            return self._gm.bad_request(f"Annotation label creation failed: {detail}")

        return self._gm.success_response(serializer.data)

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: AnnotationLabelRestoreResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="restore")
    def restore(self, request, pk=None):
        """Restore a soft-deleted (archived) annotation label."""
        try:
            label = self.get_object()
        except Http404:
            return self._gm.not_found("Label not found or not archived.")

        duplicate_qs = AnnotationsLabels.objects.filter(
            name__iexact=label.name,
            type=label.type,
            deleted=False,
        ).exclude(pk=label.pk)
        if label.organization_id is not None:
            duplicate_qs = duplicate_qs.filter(organization_id=label.organization_id)
            if label.project_id is None:
                duplicate_qs = duplicate_qs.filter(project__isnull=True)
            else:
                duplicate_qs = duplicate_qs.filter(project_id=label.project_id)
        if duplicate_qs.exists():
            return self._gm.bad_request(
                "A label with this name and type already exists "
                "in the selected project."
            )

        label.deleted = False
        label.deleted_at = None
        try:
            label.save(update_fields=["deleted", "deleted_at", "updated_at"])
        except (ValidationError, IntegrityError):
            return self._gm.bad_request(
                "A label with this name and type already exists "
                "in the selected project."
            )

        serializer = self.get_serializer(label)
        return self._gm.success_response(serializer.data)


def _is_uuid(value):
    try:
        uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return False
    return True


def _keep_progress_unsaved(annotation: Any) -> None:
    """Let the serializer work out ``annotation``'s progress without saving it.

    ``AnnotationsSerializer`` saves the progress it works out, even on a read.
    With ``save`` replaced on this one object, the answer is the same and the
    stored row does not change.
    """
    annotation.save = lambda *args, **kwargs: None


class AnnotationsViewSet(BaseModelViewSetMixinWithUserOrg, viewsets.ModelViewSet):
    serializer_class = AnnotationsSerializer
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def get_permissions(self):
        # Support sessions may read annotations, not write them for the person.
        # The preview is a POST that only reads.
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if (
            request is not None
            and request.method not in SAFE_METHODS
            and getattr(self, "action", None) != "preview_annotations"
        ):
            permissions.append(RefusesSupportSession())
        return permissions

    def get_serializer(self, instance=None, *args, **kwargs):
        # A support session's list and retrieve must not write either.
        if instance is not None and is_support_session(self.request):
            annotations = instance if kwargs.get("many") else [instance]
            for annotation in annotations:
                _keep_progress_unsaved(annotation)
        return super().get_serializer(instance, *args, **kwargs)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # Annotation and dataset ids are UUIDs. Check them here, before any
        # handler runs, so a malformed id is answered as not found (path) or
        # as a bad request (query) by every action alike.
        lookup = self.lookup_url_kwarg or self.lookup_field
        if lookup in kwargs and not _is_uuid(kwargs[lookup]):
            raise NotFound(get_error_message("ANNOTATION_ID_NOT_EXIST"))
        dataset_id = request.query_params.get("dataset")
        if dataset_id and not _is_uuid(dataset_id):
            raise serializers.ValidationError({"dataset": ["Must be a valid UUID."]})

    def _request_organization(self):
        return (
            getattr(self.request, "organization", None)
            or self.request.user.organization
        )

    def _workspace_filter(self, field_name="workspace"):
        workspace = getattr(self.request, "workspace", None)
        if not workspace:
            # Every workspace for an organization Admin or Owner, else none.
            return no_workspace_q(self.request)
        if getattr(workspace, "is_default", False):
            return (
                Q(**{field_name: workspace})
                | Q(
                    **{
                        f"{field_name}__is_default": True,
                        f"{field_name}__organization": workspace.organization,
                    }
                )
                | Q(**{f"{field_name}__isnull": True})
            )
        return Q(**{field_name: workspace})

    def _scoped_datasets(self):
        return Dataset.objects.filter(
            self._workspace_filter(),
            organization=self._request_organization(),
            deleted=False,
        )

    def _scoped_labels(self):
        return AnnotationsLabels.objects.filter(
            self._workspace_filter(),
            organization=self._request_organization(),
            deleted=False,
        )

    def get_queryset(self):
        dataset_id = self.request.query_params.get("dataset", None)

        # Get base queryset with automatic filtering from mixin
        queryset = (
            super()
            .get_queryset()
            .select_related("dataset")
            .prefetch_related("assigned_users", "labels", "columns")
        )

        if dataset_id:
            queryset = queryset.filter(
                dataset_id=dataset_id,
                dataset__in=self._scoped_datasets(),
            )

        return queryset

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        try:
            # Extract label requirements before modifying request data
            labels_data = request.data.get("labels", [])
            label_requirements = {}
            has_required_labels = False

            # Create a new request.data with only label IDs
            modified_data = request.data.copy()
            modified_data["labels"] = []

            for label_item in labels_data:
                if isinstance(label_item, dict):
                    label_id = label_item["id"]
                    required = label_item.get("required", True)
                    modified_data["labels"].append(label_id)
                    label_requirements[str(label_id)] = required
                    has_required_labels = has_required_labels or bool(required)
                else:
                    modified_data["labels"].append(label_item)
                    label_requirements[str(label_item)] = True
                    has_required_labels = True

            if has_required_labels:
                from tfc.ee_gating import EEFeature, check_ee_feature

                org = (
                    getattr(request, "organization", None) or request.user.organization
                )
                check_ee_feature(EEFeature.REQUIRED_LABELS, org_id=str(org.id))

            serializer = self.get_serializer(data=modified_data)
            serializer.is_valid(raise_exception=True)

            dataset = get_object_or_404(
                self._scoped_datasets(),
                id=serializer.validated_data.get("dataset").id,
            )
            label_ids = [str(label_id) for label_id in modified_data["labels"]]
            labels = list(self._scoped_labels().filter(id__in=label_ids))
            if len(labels) != len(set(label_ids)):
                return self._gm.not_found("Annotation label not found")

            annotation = serializer.save(
                organization=self._request_organization(),
                workspace=getattr(request, "workspace", None),
                dataset=dataset,
            )

            # Then set M2M fields and validate them
            assigned_users = request.data.get("assigned_users", [])
            if assigned_users:
                annotation.assigned_users.set(assigned_users)
                # Explicitly run M2M validations
                annotation.validate_assigned_users()

            # Set and validate labels
            if labels:
                annotation.labels.set(labels)
                annotation.validate_labels()

            self.process_new_annotaion(
                annotation, annotation.labels.all(), label_requirements
            )

            # Emit storage usage event for annotation creation
            try:
                import json as _json

                try:
                    from ee.usage.schemas.events import UsageEvent
                except ImportError:
                    UsageEvent = None
                try:
                    from ee.usage.services.emitter import emit
                except ImportError:
                    emit = None

                org = (
                    getattr(request, "organization", None) or request.user.organization
                )
                annotation_size = len(
                    _json.dumps(serializer.validated_data, default=str).encode()
                )
                # Non-chargeable tracking event — annotation creation is free.
                # "annotation_creation" is intentionally not in billing.yaml.
                emit(
                    UsageEvent(
                        org_id=str(org.id),
                        event_type="annotation_creation",
                        amount=annotation_size,
                        properties={
                            "source": "annotation",
                            "source_id": str(annotation.id),
                            "workspace_id": str(
                                getattr(getattr(request, "workspace", None), "id", None)
                                or ""
                            ),
                        },
                    )
                )
            except Exception:
                logger.debug("emit_annotation_event_failed")

            return self._gm.success_response("Annotation created successfully")
        except Http404:
            transaction.set_rollback(True)
            return self._gm.not_found("Dataset not found")
        except (ValidationError, serializers.ValidationError):
            transaction.set_rollback(True)
            return self._gm.bad_request(get_error_message("ANNOTATION_CREATION_FAILED"))
        except FeatureUnavailable:
            raise
        except Exception as e:
            logger.exception(f"Error in creating annotation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("ANNOTATION_CREATION_FAILED")
            )

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            partial = kwargs.pop("partial", False)

            if not self._can_manage_annotation(request, instance):
                return self._gm.forbidden_response(
                    get_error_message("NOT_AUTHORIZED_TO_UPDATE")
                )

            # Process labels and their requirements
            labels_payload_present = "labels" in request.data
            assigned_users_payload_present = "assigned_users" in request.data
            labels_data = request.data.get("labels", [])
            label_requirements = {}
            modified_data = request.data.copy()
            has_required_labels = False
            label_ids = []

            if labels_payload_present:
                modified_data["labels"] = []
                for label_item in labels_data:
                    if isinstance(label_item, dict):
                        label_id = label_item["id"]
                        required = label_item.get("required", True)
                        modified_data["labels"].append(label_id)
                        label_ids.append(str(label_id))
                        label_requirements[str(label_id)] = required
                        has_required_labels = has_required_labels or bool(required)
                    else:
                        modified_data["labels"].append(label_item)
                        label_ids.append(str(label_item))
                        label_requirements[str(label_item)] = True
                        has_required_labels = True

            if has_required_labels:
                from tfc.ee_gating import EEFeature, check_ee_feature

                org = (
                    getattr(request, "organization", None) or request.user.organization
                )
                check_ee_feature(EEFeature.REQUIRED_LABELS, org_id=str(org.id))

            serializer = self.get_serializer(
                instance, data=modified_data, partial=partial
            )
            serializer.is_valid(raise_exception=True)

            # Validate all tenant references before serializer.save() mutates
            # either the annotation or its label relations.
            dataset = serializer.validated_data.get("dataset", instance.dataset)
            if (
                not dataset
                or not self._scoped_datasets().filter(id=dataset.id).exists()
            ):
                return self._gm.not_found("Dataset not found")
            labels = []
            if labels_payload_present:
                labels = list(self._scoped_labels().filter(id__in=label_ids))
                if len(labels) != len(set(label_ids)):
                    return self._gm.not_found("Annotation label not found")

            # Get the old labels before saving
            old_labels = set(instance.labels.all())
            old_users = set(instance.assigned_users.all())
            old_responses = instance.responses

            # Save the updated annotation
            annotation = serializer.save()
            new_responses = annotation.responses
            new_labels = old_labels

            # Then set M2M fields and validate them
            if assigned_users_payload_present:
                assigned_users = request.data.get("assigned_users", [])
                annotation.assigned_users.set(assigned_users)
                annotation.validate_assigned_users()
                new_users = set(annotation.assigned_users.all())
                removed_users = old_users - new_users
                removed_user_ids = [str(user.id) for user in removed_users]

                cells = Cell.objects.filter(
                    dataset=annotation.dataset,
                    column__in=annotation.columns.all(),
                    deleted=False,
                    feedback_info__annotation__user_id__in=removed_user_ids,
                )

                for cell in cells:
                    feedback_info = cell.feedback_info or {}
                    if "annotation" in feedback_info:
                        feedback_info["annotation"]["user_id"] = None
                        cell.value = None
                        cell.feedback_info = feedback_info

                if cells:
                    Cell.objects.bulk_update(cells, ["value", "feedback_info"])

            # Set and validate labels.
            if labels_payload_present:
                annotation.labels.set(labels)
                annotation.validate_labels()
                new_labels = set(annotation.labels.all())

            # Find removed and added labels
            removed_labels = old_labels - new_labels
            added_labels = new_labels - old_labels

            rows = Row.objects.filter(dataset=annotation.dataset, deleted=False)

            if removed_labels:
                for label in removed_labels:
                    source_id = f"{annotation.id}-sourceid-{label.id}"
                    columns_to_delete = Column.objects.filter(
                        source_id=source_id, dataset=annotation.dataset, deleted=False
                    )

                    # Delete cells for these columns
                    Cell.objects.filter(
                        dataset=annotation.dataset,
                        row__in=rows,
                        column__in=columns_to_delete,
                        deleted=False,
                    ).update(deleted=True, deleted_at=timezone.now())

                    # Bulk update columns
                    columns_list = list(columns_to_delete)
                    column_ids = [str(column.id) for column in columns_list]

                    # Update dataset configuration
                    annotation.dataset.column_order = [
                        col
                        for col in annotation.dataset.column_order
                        if col not in column_ids
                    ]
                    annotation.dataset.column_config = {
                        k: v
                        for k, v in annotation.dataset.column_config.items()
                        if k not in column_ids
                    }

                    # Bulk update columns
                    now = timezone.now()
                    for column in columns_list:
                        column.deleted = True
                        column.deleted_at = now

                    Column.objects.bulk_update(columns_list, ["deleted", "deleted_at"])

                    # Remove columns from annotation's columns in bulk
                    annotation.columns.remove(*columns_list)

                # Save dataset and annotation changes
                annotation.dataset.save()
                annotation.save()

            # Handle response count changes
            if old_responses != new_responses:
                existing_labels = old_labels & new_labels

                if new_responses < old_responses:
                    # Get columns to delete for reduced responses
                    columns_to_delete = []

                    for label in existing_labels:
                        source_id = f"{annotation.id}-sourceid-{label.id}"
                        columns = Column.objects.filter(
                            source_id__startswith=source_id,
                            dataset=annotation.dataset,
                            deleted=False,
                        ).order_by("created_at")[: old_responses - new_responses]
                        columns_to_delete.extend(columns)

                    # Delete associated cells
                    Cell.objects.filter(
                        dataset=annotation.dataset,
                        row__in=rows,
                        column__in=columns_to_delete,
                        deleted=False,
                    ).update(deleted=True, deleted_at=timezone.now())

                    # Update dataset configuration
                    for column in columns_to_delete:
                        if str(column.id) in annotation.dataset.column_order:
                            annotation.dataset.column_order.remove(str(column.id))
                        if str(column.id) in annotation.dataset.column_config:
                            del annotation.dataset.column_config[str(column.id)]

                        # Remove column from annotation's columns
                        annotation.columns.remove(column)

                        # Mark column as deleted
                        column.deleted = True
                        column.deleted_at = timezone.now()
                        column.save()

                    # Save dataset changes
                    annotation.dataset.save()
                    annotation.save()

                if new_responses > old_responses:
                    # Create new columns for additional responses
                    for label in existing_labels:
                        for response in range(old_responses, new_responses):
                            column_name = f"{annotation.name}:{label.name}:{response}"
                            column = Column.objects.create(
                                id=uuid.uuid4(),
                                name=column_name,
                                data_type=self.get_data_type_for_label(label.type),
                                source=SourceChoices.ANNOTATION_LABEL.value,
                                dataset=annotation.dataset,
                                source_id=f"{annotation.id}-sourceid-{label.id}",
                            )

                            # Add column to annotation and update dataset config
                            annotation.columns.add(column)
                            annotation.dataset.column_order.append(str(column.id))
                            annotation.dataset.column_config[str(column.id)] = {
                                "is_frozen": False,
                                "is_visible": True,
                            }

                    annotation.dataset.save()
                    annotation.save()

            if labels_payload_present:
                annotation.summary["label_requirements"] = label_requirements
                annotation.save()

            if added_labels:
                self.process_new_annotaion(annotation, added_labels, label_requirements)

            return self._gm.success_response("Annotation updated successfully")
        except Http404:
            transaction.set_rollback(True)
            return self._gm.not_found(get_error_message("ANNOTATION_NOT_FOUND"))
        except (ValidationError, serializers.ValidationError):
            transaction.set_rollback(True)
            return self._gm.bad_request(
                get_error_message("FAILED_TO_UPDATE_ANNOTATION")
            )
        except FeatureUnavailable:
            raise
        except Exception as e:
            logger.exception(f"Error in updating annotation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_UPDATE_ANNOTATION")
            )

    def _can_manage_annotation(self, request, annotation):
        membership = get_org_membership(
            request.user, organization=annotation.organization
        )
        org_admin = membership is not None and membership.level_or_legacy >= Level.ADMIN
        target_workspace = (
            annotation.workspace
            or getattr(annotation.dataset, "workspace", None)
            or getattr(request, "workspace", None)
        )
        return (
            annotation.assigned_users.filter(id=request.user.id).exists()
            or org_admin
            or (
                target_workspace is not None
                and is_workspace_admin(request.user, target_workspace)
            )
        )

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        try:
            annotation = self.get_object()

            if not self._can_manage_annotation(request, annotation):
                return self._gm.forbidden_response(
                    "You do not have permission to delete this annotation."
                )

            rows = Row.objects.filter(dataset=annotation.dataset)
            columns_qs = Column.objects.filter(
                source_id__startswith=f"{annotation.id}",
                dataset=annotation.dataset,
                deleted=False,
            )
            column_ids = list(columns_qs.values_list("id", flat=True))
            cells = Cell.objects.filter(
                dataset=annotation.dataset,
                row__in=rows,
                column_id__in=column_ids,
                deleted=False,
            )

            dataset = annotation.dataset
            # Remove column from column_order and column_config
            column_str_ids = [str(col_id) for col_id in column_ids]
            dataset.column_order = [
                col_id
                for col_id in dataset.column_order
                if col_id not in column_str_ids
            ]

            # Remove from column_config if it exists
            for col_id in column_str_ids:
                dataset.column_config.pop(col_id, None)

            now = timezone.now()
            columns_qs.update(deleted=True, deleted_at=now)
            cells.update(deleted=True, deleted_at=now)
            dataset.save()

            annotation.delete()

            return self._gm.success_response("Annotation deleted successfully")
        except Http404:
            return self._gm.not_found(get_error_message("ANNOTATION_NOT_FOUND"))
        except ValidationError:
            transaction.set_rollback(True)
            return self._gm.bad_request(
                get_error_message("FAILED_TO_DELETE_ANNOTATION")
            )
        except Exception as e:
            transaction.set_rollback(True)
            logger.exception(f"Error in deleting annotation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DELETE_ANNOTATION")
            )

    @validated_request(
        request_serializer=BulkDestroyAnnotationsRequestSerializer,
        responses={200: BulkDestroyAnnotationsResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=False, methods=["post"])
    @transaction.atomic
    def bulk_destroy(self, request):
        """
        Bulk delete annotations and their associated data
        Expected input: {"annotation_ids": ["uuid1", "uuid2", ...]}
        """
        try:
            annotation_ids = request.validated_data["annotation_ids"]

            annotations = self.get_queryset().filter(id__in=annotation_ids)

            if not annotations.exists():
                return self._gm.not_found(get_error_message("ANNOTATION_NOT_FOUND"))

            deleted_count = 0
            errors = []
            responses = []

            for annotation in annotations:
                try:
                    self.kwargs["pk"] = annotation.id
                    response = self.destroy(request)
                    responses.append(response)
                    if (
                        status.HTTP_200_OK
                        <= response.status_code
                        < status.HTTP_300_MULTIPLE_CHOICES
                    ):
                        deleted_count += 1
                    elif response.status_code == status.HTTP_403_FORBIDDEN:
                        errors.append(
                            f"Not authorized to delete annotation {annotation.id}"
                        )
                    else:
                        errors.append(
                            f"Failed to delete annotation {annotation.id} "
                            f"(status {response.status_code})"
                        )
                except Exception as e:
                    errors.append(
                        f"Failed to delete annotation {annotation.id}: {str(e)}"
                    )

            if deleted_count == 0 and any(
                response.status_code == status.HTTP_403_FORBIDDEN
                for response in responses
            ):
                return self._gm.forbidden_response(
                    "You do not have permission to delete these annotations."
                )

            response_data = {
                "message": f"Successfully deleted {deleted_count} annotations",
                "deleted_count": deleted_count,
            }

            if errors:
                response_data["errors"] = errors

            return self._gm.success_response(response_data)

        except Exception as e:
            logger.exception(f"Error in deleting annotation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DELETE_ANNOTATION")
            )

    def get_data_type_for_label(self, label_type):
        # Map annotation types to column data types
        type_mapping = {
            AnnotationTypeChoices.NUMERIC.value: DataTypeChoices.FLOAT.value,
            AnnotationTypeChoices.TEXT.value: DataTypeChoices.TEXT.value,
            AnnotationTypeChoices.CATEGORICAL.value: DataTypeChoices.ARRAY.value,
            # Add more mappings as needed
        }
        return type_mapping.get(
            label_type, "text"
        )  # Default to string if type not found

    @validated_request(
        request_serializer=UpdateAnnotationCellsRequestSerializer,
        responses={200: AnnotationActionMessageResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"])
    def update_cells(self, request, pk=None):
        try:
            annotation = self.get_object()
            label_updates = request.validated_data.get("label_values", [])
            response_fields_updates = request.validated_data.get(
                "response_field_values", []
            )

            if not annotation.assigned_users.filter(id=request.user.id).exists():
                return self._gm.forbidden_response(
                    get_error_message("NOT_AUTHORIZED_TO_UPDATE")
                )

            if not self._scoped_datasets().filter(id=annotation.dataset_id).exists():
                return self._gm.not_found("Dataset not found")

            # Validate the complete batch before the first feedback write or RAG
            # request. Cell FKs alone do not enforce a common dataset.
            labels_by_id = {
                str(label.id): label
                for label in self._scoped_labels().filter(annotation_label=annotation)
            }
            for update in [*label_updates, *response_fields_updates]:
                if not Row.objects.filter(
                    id=update["row_id"],
                    dataset=annotation.dataset,
                ).exists():
                    return self._gm.not_found("Row not found")
                columns = Column.objects.filter(dataset=annotation.dataset)
                if "label_id" in update:
                    if str(update["label_id"]) not in labels_by_id:
                        return self._gm.not_found("Annotation label not found")
                    columns = columns.filter(
                        source_id=f"{annotation.id}-sourceid-{update['label_id']}",
                    )
                if not columns.filter(id=update["column_id"]).exists():
                    return self._gm.not_found("Column not found")

            # Handle label updates
            for update in label_updates:
                row_id = update.get("row_id")
                label_id = update.get("label_id")
                value = update.get("value")
                description = update.get("description", "")
                column_id = update.get("column_id")
                time_taken = update.get("time_taken")

                label = labels_by_id[str(label_id)]
                auto_annotate = label.settings.get("auto_annotate", False)

                if label.type == AnnotationTypeChoices.CATEGORICAL.value:
                    if isinstance(value, str):
                        try:
                            value = json.loads(value.replace("'", '"'))
                        except json.JSONDecodeError:
                            value = [value]

                self.validate_label_value(label, value)

                can_annotate, column_id = self.can_user_annotate(
                    annotation.id, row_id, label.id, request.user.id
                )
                if not can_annotate:
                    return self._gm.forbidden_response(
                        f"{get_error_message('CANNOT_ANNOTATE_LABEL')} {row_id} "
                    )

                try:
                    column = Column.objects.get(
                        id=column_id, dataset=annotation.dataset
                    )
                except Column.DoesNotExist:
                    return self._gm.not_found("Column not found")

                # Update cell value
                cell, created = Cell.objects.get_or_create(
                    dataset=annotation.dataset, row_id=row_id, column=column
                )

                # Initialize cell_value for comparison (used by auto_annotate for categorical)
                cell_value = []
                if label.type == AnnotationTypeChoices.CATEGORICAL.value:
                    try:
                        cell_value = cell.value if cell.value else []
                        if isinstance(cell_value, str):
                            if cell_value.startswith("[") and cell_value.endswith("]"):
                                cell_value = json.loads(cell_value.replace("'", '"'))
                            else:
                                cell_value = [cell_value]
                    except json.JSONDecodeError:
                        cell_value = [cell_value]

                if label.type == AnnotationTypeChoices.TEXT.value:
                    existing_metadata = label.metadata.get(str(annotation.dataset_id))
                    if existing_metadata:
                        sentences = [
                            (
                                " ".join(existing_metadata.get("vocab"))
                                if existing_metadata.get("vocab")
                                else ""
                            ),
                            value,
                        ]
                        min_len = existing_metadata.get("min_len")
                        max_len = existing_metadata.get("max_len")
                        avg_len = existing_metadata.get("avg_len")

                        vocab, top_20, min_len, max_len, avg_len = (
                            corpus_builder.build_annotation_corpus(sentences)
                        )

                        label.metadata[str(annotation.dataset_id)] = {
                            "vocab": vocab,
                            "top_20": top_20,
                            "min_len": min_len,
                            "max_len": max_len,
                            "avg_len": avg_len,
                        }
                        label.save()

                if (
                    auto_annotate
                    and set(cell_value) == set(value)
                    and not cell.feedback_info.get("annotation", {}).get("user_id")
                ):
                    cell.status = CellStatus.PASS.value
                    cell.feedback_info = {
                        "description": description if description else "",
                        "annotation": {
                            "user_id": str(request.user.id),
                            "auto_annotate": auto_annotate,
                            "verified": True,
                            "label_id": str(label.id),
                            "annotation_id": str(annotation.id),
                            "time_taken": time_taken,
                        },
                    }
                    cell.save()
                else:
                    if (
                        label.type == AnnotationTypeChoices.CATEGORICAL.value
                        and isinstance(value, str)
                    ):
                        value = [value]

                    cell.value = value
                    cell.status = CellStatus.PASS.value
                    cell.feedback_info = {
                        "description": description if description else "",
                        "annotation": {
                            "user_id": str(request.user.id),
                            "auto_annotate": auto_annotate,
                            "verified": False,
                            "label_id": str(label.id),
                            "annotation_id": str(annotation.id),
                            "time_taken": time_taken,
                        },
                    }
                    cell.save()
                    if auto_annotate:
                        # Initialize row data for RAG
                        row_dict = {}
                        inputs = []
                        row_dict["feedback_comment"] = description
                        row_dict["feedback_value"] = value

                        # Get all cells for the current row
                        if label_updates:
                            row_cells = Cell.objects.filter(
                                dataset=annotation.dataset,
                                row_id=row_id,
                                deleted=False,
                                column__dataset=annotation.dataset,
                                column__deleted=False,
                            ).select_related("column")

                            # Add cell values to row_dict
                            for cell in row_cells:
                                column_id = str(cell.column.id)
                                row_dict[column_id] = cell.value

                            # Get input fields from label settings
                            for existing_label in labels_by_id.values():
                                if (
                                    existing_label.type
                                    == AnnotationTypeChoices.CATEGORICAL.value
                                ):
                                    input_columns = existing_label.settings.get(
                                        "inputs", []
                                    )
                                    inputs.extend(input_columns)

                        # Call RAG data formatter with the collected data
                        embedding_manager = EmbeddingManager()
                        # get_fewshots = RAG()
                        embedding_manager.data_formatter(
                            eval_id=annotation.id,
                            row_dict=row_dict,
                            inputs_formater=inputs,
                            organization_id=annotation.dataset.organization.id,
                            workspace_id=(
                                annotation.dataset.workspace.id
                                if annotation.dataset.workspace
                                else None
                            ),
                        )
                        embedding_manager.close()
                        generate_annotations_task.apply_async(
                            args=(
                                label.id,
                                annotation.id,
                                self._request_organization().id,
                            ),
                            kwargs={"row_id": str(row_id)},
                        )

            # Handle response fields updates
            for update in response_fields_updates:
                row_id = str(update.get("row_id"))
                column_id = str(update.get("column_id"))
                value = update.get("value")

                try:
                    column = Column.objects.get(
                        id=column_id, dataset=annotation.dataset
                    )
                except Column.DoesNotExist:
                    return self._gm.not_found(
                        f"{get_error_message('COLUMN_NOT_FOUND')} {column_id}"
                    )

                # Update cell value for response fields
                cell, created = Cell.objects.get_or_create(
                    dataset=annotation.dataset, row_id=row_id, column_id=column_id
                )
                cell.value = value
                if not created and column.source == SourceChoices.RUN_PROMPT.value:
                    # A run-prompt cell is priced at the rates in force at its
                    # updated_at, the time of its last run: an edit of its
                    # text is not a run, so it keeps that time.
                    cell.save(update_fields=["value"])
                else:
                    cell.save()

            return self._gm.success_response({"message": "Cells updated successfully"})

        except Http404:
            return self._gm.not_found(get_error_message("ANNOTATION_NOT_FOUND"))
        except Exception as e:
            logger.exception(f"Error in cell updation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("CELLS_UPDATION_FAILED")
            )

    def validate_label_value(self, label, value):
        """
        Validates if the provided value matches the label type constraints.
        """
        try:
            if label.type == AnnotationTypeChoices.TEXT.value and not isinstance(
                value, str
            ):
                raise ValidationError(
                    f"Value for text annotation must be a string, got {type(value).__name__}"
                )

            if label.type == AnnotationTypeChoices.NUMERIC.value and not isinstance(
                value, int | float
            ):
                raise ValidationError(
                    f"Value for numeric annotation must be a int/float, got {type(value).__name__}"
                )

            if label.type == AnnotationTypeChoices.CATEGORICAL.value:
                if isinstance(value, str):
                    try:
                        value = json.loads(value.replace("'", '"'))
                    except json.JSONDecodeError:
                        value = [value]

                values_to_check = value if isinstance(value, list) else [value]
                options = label.settings.get("options", [])
                valid_labels = [
                    opt["label"]
                    for opt in options
                    if isinstance(opt, dict) and "label" in opt
                ]

                invalid_values = [
                    val for val in values_to_check if val not in valid_labels
                ]
                if invalid_values:
                    raise ValidationError(
                        f"Values {invalid_values} are not in allowed options for {label.name}: {valid_labels}"
                    )

        except ValidationError as e:
            raise e
        except Exception as e:
            raise ValidationError(f"Validation error: {str(e)}")  # noqa: B904

    @validated_request(
        request_serializer=ResetAnnotationsRequestSerializer,
        responses={200: AnnotationActionMessageResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"])
    def reset_annotations(self, request, pk=None):
        try:
            annotation = self.get_object()
            row_id = str(request.validated_data["row_id"])
            user_id = str(request.user.id)

            if request.user not in annotation.assigned_users.all():
                return self._gm.forbidden_response(
                    get_error_message("ONLY_OWNER_CAN_VIEW_TEAMS")
                )

            if (
                annotation.dataset_id is None
                or not self._scoped_datasets().filter(id=annotation.dataset_id).exists()
            ):
                return self._gm.bad_request(get_error_message("ROW_NOT_EXIST"))

            try:
                row = Row.objects.get(
                    id=row_id,
                    dataset=annotation.dataset,
                    deleted=False,
                )
            except Row.DoesNotExist:
                return self._gm.bad_request(get_error_message("ROW_NOT_EXIST"))

            cells = list(
                Cell.objects.filter(
                    dataset=annotation.dataset,
                    row_id=row_id,
                    column__in=annotation.columns.all(),
                    deleted=False,
                    feedback_info__annotation__user_id=user_id,
                )
            )

            cells_to_update = []
            for cell in cells:
                feedback_info = cell.feedback_info or {}
                if "annotation" in feedback_info:
                    feedback_info["annotation"]["user_id"] = None
                    cell.value = None
                    cell.feedback_info = feedback_info
                    cells_to_update.append(cell)

            if cells_to_update:
                Cell.objects.bulk_update(cells_to_update, ["value", "feedback_info"])

            if row.order < annotation.lowest_unfinished_row:
                annotation.lowest_unfinished_row = row.order
                annotation.save()

            return self._gm.success_response(
                {"message": "Annotations reset successfully"}
            )

        except (Http404, Annotations.DoesNotExist):
            return self._gm.not_found(get_error_message("ANNOTATION_ID_NOT_EXIST"))
        except Exception as e:
            logger.exception(f"Error in reseting the annotation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RESET_ANNOTATION")
            )

    @validated_request(query_serializer=AnnotateRowQuerySerializer)
    @action(detail=True, methods=["get"])
    def annotate_row(self, request, pk=None):
        """
        Annotate a specific row with the provided values.
        """
        try:
            # Retrieve the annotation object
            annotation = self.get_object()
            Dataset.objects.get(
                self._workspace_filter(),
                id=annotation.dataset.id,
                organization=self._request_organization(),
                deleted=False,
            )

            # A support session only looks: nothing below may save a row for it.
            support_session = is_support_session(request)
            if support_session:
                _keep_progress_unsaved(annotation)

            row_order = request.validated_query_data["row_order"]

            row = Row.objects.get(dataset=annotation.dataset, order=row_order)

            try:
                next_row = (
                    Row.objects.filter(
                        dataset=annotation.dataset,
                        order__gt=row_order,
                        deleted=False,
                    )
                    .order_by("order")
                    .first()
                )
            except Row.DoesNotExist:
                next_row = None

            total_rows = Row.objects.filter(
                dataset=annotation.dataset, deleted=False
            ).order_by("order")
            row_id_to_number = {
                str(r.id): index + 1 for index, r in enumerate(list(total_rows))
            }

            try:
                previous_row = (
                    Row.objects.filter(
                        dataset=annotation.dataset,
                        order__lt=row_order,
                        deleted=False,
                    )
                    .order_by("-order")
                    .first()
                )
            except Row.DoesNotExist:
                previous_row = None

            first_row = total_rows.first()
            last_row = total_rows.last()

            # Prepare the data to return
            result = {
                "label": [],
                "static_fields": [],
                "response_fields": [],
                "next_row_order": next_row.order if next_row else None,
                "next_row_number": (
                    row_id_to_number.get(str(next_row.id)) if next_row else None
                ),
                "previous_row_order": previous_row.order if previous_row else None,
                "previous_row_number": (
                    row_id_to_number.get(str(previous_row.id)) if previous_row else None
                ),
                "first_row_order": first_row.order if first_row else None,
                "last_row_order": last_row.order if last_row else None,
                "current_row_number": row_id_to_number.get(str(row.id)),
                "total_rows": total_rows.count(),
                "label_requirements": (annotation.summary or {}).get(
                    "label_requirements", {}
                ),
            }

            # Process labels and corresponding cells
            for label in annotation.labels.all():
                can_annotate, column_id = self.can_user_annotate(
                    annotation.id, row.id, label.id, request.user.id
                )
                cell_value = None
                cell = None
                if can_annotate:
                    column = Column.objects.get(
                        id=column_id, dataset=annotation.dataset
                    )
                    if support_session:
                        cell = Cell.objects.filter(
                            dataset=annotation.dataset, column=column, row=row
                        ).first()
                    else:
                        cell, created = Cell.objects.get_or_create(
                            dataset=annotation.dataset, column=column, row=row
                        )
                    cell_value = cell.value if cell else None
                    if cell_value:
                        if label.type == AnnotationTypeChoices.CATEGORICAL.value:
                            try:
                                if isinstance(cell_value, str):
                                    if cell_value.startswith(
                                        "["
                                    ) and cell_value.endswith("]"):
                                        cell_value = json.loads(
                                            cell_value.replace("'", '"')
                                        )
                                    else:
                                        cell_value = [cell_value]
                            except json.JSONDecodeError:
                                cell_value = [cell_value]
                        elif label.type == AnnotationTypeChoices.NUMERIC.value:
                            try:
                                cell_value = float(cell_value)
                            except (ValueError, TypeError):
                                cell_value = None

                result["label"].append(
                    {
                        "label_id": str(label.id),  # Convert UUID to string
                        "label_name": label.name,
                        "label_type": label.type,
                        "label_settings": label.settings,
                        "can_annotate": can_annotate,
                        "row_id": str(row.id) if can_annotate else None,
                        "column_id": (
                            str(column_id) if column_id else None
                        ),  # Convert UUID to string
                        "cell_value": cell_value,
                        "cell_description": (
                            cell.feedback_info.get("description", "")
                            if cell and isinstance(cell.feedback_info, dict)
                            else ""
                        ),
                    }
                )

            # Process static and response fields
            for field_type in ["static_fields", "response_fields"]:
                fields = getattr(annotation, field_type, []) or []
                for field in fields:
                    try:
                        column = Column.objects.get(
                            id=field["column_id"],
                            dataset=annotation.dataset,
                            deleted=False,
                        )
                        cell = Cell.objects.get(
                            dataset=annotation.dataset,
                            column=column,
                            row=row,
                            deleted=False,
                        )
                        value = cell.value
                        if value and column.data_type == DataTypeChoices.ARRAY.value:
                            try:
                                if isinstance(value, str):
                                    if value.startswith("[") and value.endswith("]"):
                                        value = json.loads(value.replace("'", '"'))
                                    else:
                                        value = [value]
                            except json.JSONDecodeError:
                                value = [value]
                        field_data = {
                            "field_type": field_type,
                            "column_name": column.name,
                            "column_id": str(column.id),  # Convert UUID to string
                            "value": cell.value,
                            "row_id": str(row.id),  # Convert UUID to string
                        }
                        field_data.update(field)
                        result[field_type].append(field_data)
                    except (Column.DoesNotExist, Cell.DoesNotExist):
                        continue  # Skip if column or cell not found

            serializer = AnnotationsSerializer(annotation, context={"request": request})
            result["summary"] = serializer.data.get("summary", {})

            return self._gm.success_response(
                {"message": "Row annotated successfully.", "data": result}
            )

        except Dataset.DoesNotExist:
            return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
        except Row.DoesNotExist:
            return self._gm.not_found(get_error_message("ROW_NOT_FOUND"))
        except (Http404, Annotations.DoesNotExist):
            return self._gm.not_found(get_error_message("ANNOTATION_NOT_FOUND"))
        except Exception as e:
            logger.exception(f"Error in annotation of row: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_ANNOTATION_ROW")
            )

    def can_user_annotate(self, annotation_id, row_id, label_id, user_id):
        """
        Check if a user can annotate a specific label in a row and return appropriate column_id

        Returns:
            tuple: (can_annotate: bool, column_id: UUID | None)
            - If user has already annotated: (True, existing_column_id)
            - If empty column available: (True, available_column_id)
            - If no columns available: (False, None)
        """

        annotation = self.get_queryset().get(id=annotation_id)
        if (
            annotation.dataset_id is None
            or not self._scoped_datasets().filter(id=annotation.dataset_id).exists()
        ):
            return False, None
        row = Row.objects.get(id=row_id, dataset=annotation.dataset)
        label = self._scoped_labels().get(id=label_id, annotation_label=annotation)

        if not annotation.assigned_users.filter(id=user_id).exists():
            return False, None

        # Get all cells for this annotation-label
        source_id = f"{annotation.id}-sourceid-{label.id}"
        cells = list(
            Cell.objects.filter(
                dataset=annotation.dataset,
                row=row,
                column__dataset=annotation.dataset,
                column__source_id=source_id,
                deleted=False,
            )
            .select_related("column")
            .order_by("column__created_at")
        )
        cols = list(
            Column.objects.filter(
                source_id=source_id, dataset=annotation.dataset
            ).order_by("created_at")
        )
        cell_by_col = {c.column_id: c for c in cells}

        def owner(cell: Cell) -> str | None:
            uid = (cell.feedback_info or {}).get("annotation", {}).get("user_id")
            return str(uid) if uid is not None else None

        for cell in cells:  # own answer wins, whatever the slot count
            if owner(cell) == str(user_id):
                return True, cell.column_id
        for col in cols:  # first free slot in column order
            existing_cell = cell_by_col.get(col.id)
            if existing_cell is None or not owner(existing_cell):
                return True, col.id
        return False, None

    @validated_request(
        request_serializer=PreviewAnnotationsRequestSerializer,
        responses={200: PreviewAnnotationsResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=False, methods=["post"])
    def preview_annotations(self, request):
        """
        Preview the first row of data for specified columns in a dataset.
        """
        request_data = request.validated_data
        dataset_id = request_data["dataset_id"]
        static_columns = request_data.get("static_column", [])
        response_columns = request_data.get("response_column", [])

        try:
            self._scoped_datasets().get(
                id=dataset_id,
            )
        except Dataset.DoesNotExist:
            return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

        first_row = Row.objects.filter(dataset_id=dataset_id, deleted=False).first()

        if not first_row:
            return self._gm.not_found(get_error_message("EMPTY_DATASET"))

        preview_data = {"static_fields": [], "response_fields": []}

        for column_id in static_columns:
            try:
                column = Column.objects.get(
                    id=column_id, dataset_id=dataset_id, deleted=False
                )
                cell = Cell.objects.get(
                    dataset_id=dataset_id, row=first_row, column=column, deleted=False
                )

                preview_data["static_fields"].append(
                    {
                        "column_id": str(column.id),
                        "column_name": column.name,
                        "data_type": column.data_type,
                        "value": cell.value,
                    }
                )
            except (Column.DoesNotExist, Cell.DoesNotExist):
                return self._gm.not_found(get_error_message("COLUMN_OR_CELL_NOT_FOUND"))
            except ValueError as e:
                return self._gm.bad_request(
                    {"error": f"Something went wrong: {str(e)}"}
                )

        for column_id in response_columns:
            try:
                column = Column.objects.get(
                    id=column_id, dataset_id=dataset_id, deleted=False
                )
                cell = Cell.objects.get(
                    dataset_id=dataset_id, row=first_row, column=column, deleted=False
                )

                preview_data["response_fields"].append(
                    {
                        "column_id": str(column.id),
                        "column_name": column.name,
                        "data_type": column.data_type,
                        "value": cell.value,
                    }
                )
            except (Column.DoesNotExist, Cell.DoesNotExist):
                return self._gm.not_found(get_error_message("COLUMN_OR_CELL_NOT_FOUND"))
            except ValueError as e:
                return self._gm.bad_request(
                    {"error": f"Something went wrong: {str(e)}"}
                )

        return self._gm.success_response(
            {
                "row_id": str(first_row.id),
                "row_number": first_row.order,
                "preview_data": preview_data,
            }
        )

    def process_new_annotaion(self, annotation, labels, label_requirements):
        for label in labels:
            if label.type == AnnotationTypeChoices.CATEGORICAL.value:
                input_columns = label.settings.get("inputs", [])
                if input_columns:
                    for col_id in input_columns:
                        if not Column.objects.filter(
                            id=col_id,
                            dataset=annotation.dataset,
                            deleted=False,
                        ).exists():
                            raise ValidationError(
                                "Input column does not belong to the annotation dataset"
                            )

            auto_annotate = label.settings.get("auto_annotate", False)
            responses = annotation.responses
            for response in range(responses):
                column_name = f"{annotation.name}:{label.name}:{response}"
                column = Column.objects.create(
                    id=uuid.uuid4(),
                    name=column_name,
                    data_type=self.get_data_type_for_label(label.type),
                    source=SourceChoices.ANNOTATION_LABEL.value,
                    dataset=annotation.dataset,
                    source_id=f"{annotation.id}-sourceid-{label.id}",
                )
                annotation.columns.add(column)
                annotation.dataset.column_order.append(str(column.id))
                annotation.dataset.column_config[str(column.id)] = {
                    "is_frozen": False,
                    "is_visible": True,
                }
                annotation.dataset.save()

            if auto_annotate:
                generate_annotations_task.apply_async(
                    args=(label.id, annotation.id, self._request_organization().id)
                )

        if not isinstance(annotation.summary, dict):
            annotation.summary = {}
        annotation.summary["label_requirements"] = label_requirements
        annotation.lowest_unfinished_row = 0  # when a new label added, we will always have an un-finished in the first row
        annotation.save()


class UserPagination(ExtendedPageNumberPagination):
    page_size = 30


class UserViewSet(viewsets.ModelViewSet):
    serializer_class = UserSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = UserPagination
    _gm = GeneralMethods()

    @swagger_auto_schema(
        manual_parameters=[
            openapi.Parameter(
                "search",
                openapi.IN_QUERY,
                description="Filter organization users by name or email.",
                type=openapi.TYPE_STRING,
                required=False,
            ),
            openapi.Parameter(
                "is_active",
                openapi.IN_QUERY,
                description="Filter users by active status.",
                type=openapi.TYPE_BOOLEAN,
                required=False,
            ),
        ]
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @swagger_auto_schema(auto_schema=None)
    def create(self, request, *args, **kwargs):
        raise MethodNotAllowed(
            "POST",
            detail="Organization user mutations are not supported on this route.",
        )

    @swagger_auto_schema(auto_schema=None)
    def update(self, request, *args, **kwargs):
        raise MethodNotAllowed(
            "PUT",
            detail="Organization user mutations are not supported on this route.",
        )

    @swagger_auto_schema(auto_schema=None)
    def partial_update(self, request, *args, **kwargs):
        raise MethodNotAllowed(
            "PATCH",
            detail="Organization user mutations are not supported on this route.",
        )

    @swagger_auto_schema(auto_schema=None)
    def destroy(self, request, *args, **kwargs):
        raise MethodNotAllowed(
            "DELETE",
            detail="Organization user mutations are not supported on this route.",
        )

    def _resolve_org_access(self, organization_id):
        """Authorize the requester for the organization's member list.

        Only an active, non-deleted ``OrganizationMembership`` in the
        organization grants access; a ``WorkspaceMembership`` on its own never
        does. Raises ``NotFound`` (fail-closed) when the user has no access.

        We intentionally do NOT require the URL org to equal the request's
        *currently-active* org/workspace. That coupling 404s legitimate lookups
        for another org the user also belongs to (e.g. the annotation annotator
        picker passing the queue's org while a different org is active) without
        adding any access control — the membership check below already blocks
        foreign orgs, so the coupling was pure breakage (TH-6156).
        """
        from accounts.models.organization_membership import OrganizationMembership

        # Same rule as User.get_membership and the central RBAC helpers: only an
        # active, non-deleted org membership grants access. A workspace row on
        # its own never does, whether the org row is inactive, soft-deleted or
        # missing.
        has_active_org_membership = OrganizationMembership.no_workspace_objects.filter(
            user=self.request.user,
            organization_id=organization_id,
            is_active=True,
        ).exists()
        if not has_active_org_membership:
            raise NotFound(detail="No users found for the specified organization.")

    def get_queryset(self):
        try:
            from accounts.models.organization_membership import (
                OrganizationMembership,
                org_admin_q,
            )
            from accounts.models.workspace import WorkspaceMembership

            organization_id = self.kwargs["organization_id"]
            # Organization ids are UUIDs: any other value names no
            # organization, so it is answered like an unknown one.
            if not _is_uuid(organization_id):
                raise NotFound(detail="No users found for the specified organization.")
            self._resolve_org_access(organization_id)
            is_active_param = self.request.query_params.get("is_active")
            active_org_member_ids = OrganizationMembership.no_workspace_objects.filter(
                organization_id=organization_id,
                is_active=True,
            ).values("user_id")

            # Prefer workspace-level filtering only when the active workspace
            # actually belongs to the requested org. When a different org is
            # active, request.workspace is from that other org — using it would
            # return an empty/admin-only slice of the requested org, so fall back
            # to the org-wide member list instead (TH-6156).
            workspace = getattr(self.request, "workspace", None)
            if workspace and str(workspace.organization_id) == str(organization_id):
                # List only workspace members that queue create and update
                # accept: a workspace row counts only alongside an active
                # membership of this organization.
                explicit_workspace_user_ids = WorkspaceMembership.objects.filter(
                    workspace=workspace,
                    workspace__organization_id=organization_id,
                    is_active=True,
                    user_id__in=active_org_member_ids,
                ).values_list("user_id", flat=True)
                auto_access_user_ids = (
                    OrganizationMembership.no_workspace_objects.filter(
                        organization_id=organization_id,
                        is_active=True,
                    )
                    .filter(org_admin_q())
                    .values_list("user_id", flat=True)
                )
                user_ids = list(explicit_workspace_user_ids) + list(
                    auto_access_user_ids
                )
            else:
                # The request workspace is not in this org → the full list of
                # active org members.
                user_ids = OrganizationMembership.no_workspace_objects.filter(
                    organization_id=organization_id, is_active=True
                ).values_list("user_id", flat=True)

            user_ids = list(dict.fromkeys(user_ids))
            # The requesting user passed the access gate above, so they are a
            # valid annotator for their own queue — always keep them selectable.
            # This also guarantees a non-empty list for brand-new/empty
            # workspaces, where the old empty-list 404 surfaced as the misleading
            # "No users found for the specified organization." error (TH-6156).
            if self.request.user.id not in user_ids:
                user_ids.append(self.request.user.id)

            queryset = User.objects.filter(id__in=user_ids)
            if is_active_param is not None:
                is_active = str(is_active_param).lower() in ["true", "1", "t", "yes"]
                queryset = queryset.filter(is_active=is_active)

            # Search by name or email (applied after existence check so empty
            # search results don't trigger 404 for the entire org)
            search = self.request.query_params.get("search", "").strip()
            if search:
                queryset = queryset.filter(
                    Q(name__icontains=search) | Q(email__icontains=search)
                )

            return queryset.distinct().order_by("email")
        except KeyError:
            self._gm.bad_request(get_error_message("ORGANIZATION_ID_MISSING"))
            raise NotFound(detail="Organization ID is required.")  # noqa: B904
        except NotFound:
            raise
        except Exception as e:
            logger.exception(f"Error in fetching the user of an organization: {str(e)}")
            self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_LOAD_USER_OF_ORG")
            )
            raise Exception(  # noqa: B904
                f"An error occurred while processing your request: {str(e)}"
            )


class AnnotationSummaryView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def fleiss_kappa(self, table, method="fleiss"):
        """Fleiss' and Randolph's kappa multi-rater agreement measure

        Parameters
        ----------
        table : array_like, 2-D
            assumes subjects in rows, and categories in columns. Convert raw data
            into this format by using
            :func:`statsmodels.stats.inter_rater.aggregate_raters`
        method : str
            Method 'fleiss' returns Fleiss' kappa which uses the sample margin
            to define the chance outcome.
            Method 'randolph' or 'uniform' (only first 4 letters are needed)
            returns Randolph's (2005) multirater kappa which assumes a uniform
            distribution of the categories to define the chance outcome.

        Returns
        -------
        kappa : float
            Fleiss's or Randolph's kappa statistic for inter rater agreement

        Notes
        -----
        no variance or hypothesis tests yet

        Interrater agreement measures like Fleiss's kappa measure agreement relative
        to chance agreement. Different authors have proposed ways of defining
        these chance agreements. Fleiss' is based on the marginal sample distribution
        of categories, while Randolph uses a uniform distribution of categories as
        benchmark. Warrens (2010) showed that Randolph's kappa is always larger or
        equal to Fleiss' kappa. Under some commonly observed condition, Fleiss' and
        Randolph's kappa provide lower and upper bounds for two similar kappa_like
        measures by Light (1971) and Hubert (1977).

        References
        ----------
        Wikipedia https://en.wikipedia.org/wiki/Fleiss%27_kappa

        Fleiss, Joseph L. 1971. "Measuring Nominal Scale Agreement among Many
        Raters." Psychological Bulletin 76 (5): 378-82.
        https://doi.org/10.1037/h0031619.

        Randolph, Justus J. 2005 "Free-Marginal Multirater Kappa (multirater
        K [free]): An Alternative to Fleiss' Fixed-Marginal Multirater Kappa."
        Presented at the Joensuu Learning and Instruction Symposium, vol. 2005
        https://eric.ed.gov/?id=ED490661

        Warrens, Matthijs J. 2010. "Inequalities between Multi-Rater Kappas."
        Advances in Data Analysis and Classification 4 (4): 271-86.
        https://doi.org/10.1007/s11634-010-0073-4.
        """

        table = 1.0 * np.asarray(table)  # avoid integer division
        n_sub, n_cat = table.shape
        n_total = table.sum()
        n_rater = table.sum(1)
        n_rat = n_rater.max()
        # assume fully ranked
        assert n_total == n_sub * n_rat

        # marginal frequency  of categories
        p_cat = table.sum(0) / n_total

        table2 = table * table
        p_rat = (table2.sum(1) - n_rat) / (n_rat * (n_rat - 1.0))
        p_mean = p_rat.mean()

        p_mean_exp = (p_cat * p_cat).sum()

        kappa = (p_mean - p_mean_exp) / (1 - p_mean_exp)
        return kappa

    def calculate_similarity(self, set1, set2):
        if not hasattr(self, "_str2emb"):
            self._str2emb = {}

        def _embed(texts):
            embedding_manager = EmbeddingManager()
            model = embedding_manager.get_syn_embedding()
            new_txts = [t for t in texts if t not in self._str2emb]
            if new_txts:  # batch-encode only the unknown ones
                try:
                    batch_size = 10
                    for i in range(0, len(new_txts), batch_size):
                        batch = new_txts[i : i + batch_size]
                        vecs = model(batch)  # encode this batch
                        for t, v in zip(batch, vecs, strict=False):
                            self._str2emb[t] = np.array(v)
                except Exception as e:
                    traceback.print_exc()
                    raise e

            # Always return the embeddings for all texts in order
            return np.vstack([self._str2emb[t] for t in texts])

        E1 = _embed(set1)
        E2 = _embed(set2)

        def _avg_upper(sim_mat: np.ndarray) -> float:
            n = sim_mat.shape[0]
            if n < 2:
                return 0.0
            # take upper triangle without diag
            return sim_mat[np.triu_indices(n, k=1)].mean()

        # --- 3. Fast inter-set average similarity -----------------------
        inter_set_avg_similarity = (E1 @ E2.T).mean()  # single matrix multiply

        # --- 4. Return exactly the same schema you used before ----------
        return inter_set_avg_similarity

    def avg_semantic_similarity(self, df):
        """
        Computes the average pairwise semantic similarity for each row_id group in df,
        then averages across groups.
        """
        row_sims = []

        for _row_id, group in df.groupby("row_id"):
            texts = group["value"].tolist()
            if len(texts) < 2:
                continue  # need at least 2 texts for similarity

            # Cached probe: fails fast instead of timing out per row.
            require_serving()

            # ✅ Use SimilarityCalculator
            sim_result = self.calculate_similarity(texts, texts)

            row_sims.append(sim_result)

        return round(np.mean(row_sims), 2) if row_sims else None

    def text_agreement(self, df):
        """``(cosine_similarity, note)`` for a text label.

        The similarity needs embeddings from model serving, which the default
        install runs only with the ``ml`` profile. Without it the metric is
        left out with a note, and the rest of the summary is still returned.
        """
        try:
            return self.avg_semantic_similarity(df), None
        except (ConnectionError, requests.exceptions.ConnectionError) as e:
            logger.info("annotation_similarity_skipped", error=str(e))
            return None, SERVING_UNAVAILABLE_MESSAGE

    def build_counts_matrix(self, df, categories):
        """
        Convert annotations into counts matrix for Fleiss' Kappa.

        df has columns: row_id, user_id, value (list of labels)
        categories is list of all possible categories
        """
        cat_index = {c: i for i, c in enumerate(categories)}

        # keep only rows where at least 2 annotators contributed
        row_counts = df.groupby("row_id")["user_id"].nunique()
        valid_rows = row_counts[row_counts >= 2].index
        df_filtered = df[df["row_id"].isin(valid_rows)]
        if df_filtered.empty:
            return None

        n_items = len(valid_rows)
        k = len(categories)
        counts = np.zeros((n_items, k), dtype=int)

        for row_idx, (_row_id, group) in enumerate(df_filtered.groupby("row_id")):
            for labels in group["value"]:
                for label in labels:
                    if label in cat_index:
                        counts[row_idx, cat_index[label]] += 1
        return counts

    def build_corpus(self, dataset_id, label, texts, persist=True):
        sentences = texts["value"].tolist()
        vocab, top_20, min_len, max_len, avg_len = (
            corpus_builder.build_annotation_corpus(sentences)
        )
        if not persist:
            # A scoped read (e.g. one split) must not overwrite the
            # dataset-wide cache kept on the label.
            return vocab, top_20, min_len, max_len, avg_len
        existing_metadata = label.metadata or {}
        existing_metadata[str(dataset_id)] = {
            "vocab": vocab,
            "top_20": top_20,
            "min_len": min_len,
            "max_len": max_len,
            "avg_len": avg_len,
        }

        label.metadata = existing_metadata
        label.save(update_fields=["metadata"])

        return vocab, top_20, min_len, max_len, avg_len

    def nan_to_none(self, obj):
        if isinstance(obj, float) and np.isnan(obj):
            return None
        if isinstance(obj, dict):
            return {k: self.nan_to_none(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.nan_to_none(x) for x in obj]
        return obj

    @validated_request(
        query_serializer=DatasetSummaryQuerySerializer,
        responses={
            200: AnnotationSummaryResponseSerializer,
            **ERROR_RESPONSES,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
        },
    )
    def get(self, request, dataset_id):
        try:
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            try:
                try:
                    from ee.usage.services.entitlements import Entitlements
                except ImportError:
                    Entitlements = None

                if Entitlements is not None:
                    feat_check = Entitlements.check_feature(
                        str(organization.id), "has_agreement_metrics"
                    )
                    if not feat_check.allowed:
                        return self._gm.forbidden_response(feat_check.reason)
            except ImportError:
                pass

            dataset = get_object_or_404(
                Dataset, id=dataset_id, organization=organization
            )
            # None summarizes every live row; a list (possibly empty) is the
            # union of the selected splits' live rows.
            row_ids = resolve_summary_row_ids(dataset, request.validated_query_data)

            # Score-only data path. Reads the unified Score model
            # (`source_type='dataset_row'`) instead of the legacy
            # ``model_hub_annotations`` + ``Cell.feedback_info['annotation']``
            # CTEs. Returns DataFrames in the same shape so the pandas
            # aggregation logic below is unchanged.
            from model_hub.services.annotation_summary_service import (
                get_annotation_summary_data,
            )

            summary_data = get_annotation_summary_data(
                dataset_id, organization_id=organization.id, row_ids=row_ids
            )
            header_df = summary_data["header_data"]
            metric_df = summary_data["metric_calc"]
            graph_df = summary_data["graph"]
            heatmap_df = summary_data["heatmap"]
            annotator_performance_df = summary_data["annotator_performance"]
            dataset_coverage_df = summary_data["dataset_annot_summary"]
            total_rows = int(dataset_coverage_df["not_deleted_rows"].iloc[0])
            fully_annotated_rows = int(
                dataset_coverage_df["fully_annotated_rows"].iloc[0]
            )
            # An empty population (empty dataset or split) has no coverage.
            dataset_coverage = (
                round(fully_annotated_rows / total_rows * 100, 2)
                if total_rows
                else None
            )

            dataset_coverage_df = dataset_coverage_df.map(
                lambda x: None if pd.isna(x) else x
            )
            remaining_rows = total_rows - fully_annotated_rows
            valid_times = (
                annotator_performance_df["avg_time"]
                .replace(0, np.nan)
                .dropna()
                .astype(float)
            )
            if valid_times.empty:
                completion_eta_seconds = None
            else:
                throughput_per_annotator = 1 / valid_times
                total_throughput = throughput_per_annotator.sum()
                completion_eta_seconds = remaining_rows / total_throughput

            records = header_df.to_dict(orient="records")
            result: dict[str, Any] = {"labels": []}

            agreements = []
            for r in records:
                # Parse nested JSON in catLabelCounts if it’s a string
                try:
                    if r["type"] == "numeric":
                        metrics = metric_df[metric_df["label_id"] == r["label_id"]]
                        # pivot to row_id × user_id
                        wide = metrics.pivot(
                            index="row_id", columns="user_id", values="value"
                        )
                        # ensure numeric
                        wide = wide.apply(pd.to_numeric, errors="coerce")
                        # compute user-user correlations (pairwise, ignoring NaN)
                        user_corr = wide.corr(method="pearson")
                        mask = np.triu(np.ones_like(user_corr), k=1).astype(bool)
                        correlations = user_corr.where(mask).stack().dropna()
                        average_correlation = correlations.mean()
                        if pd.notna(average_correlation):
                            agreements.append(average_correlation)
                        r["correlation"] = (
                            round(average_correlation, 2)
                            if pd.notna(average_correlation)
                            else None
                        )
                        r["range"] = f"{r['min_value']}-{r['max_value']}"
                        r.pop("min_value")
                        r.pop("max_value")
                        graph_data = graph_df[graph_df["label_id"] == r["label_id"]]
                        heatmap_data = heatmap_df[
                            heatmap_df["label_id"] == r["label_id"]
                        ]

                        r["graph_data"] = {
                            f"{row.bucket_min}-{row.bucket_max}": row.count
                            for row in graph_data.itertuples(index=False)
                        }

                        r["heatmap_data"] = {
                            user_id: {
                                f"{row.bucket_min}-{row.bucket_max}": row.count
                                for row in user_data.itertuples(index=False)
                            }
                            for user_id, user_data in heatmap_data.groupby("user_id")
                        }

                    elif r["type"] == "categorical":
                        # self.calculate_multilabel_agreement(categorical_metrics, )

                        counts = json.loads(r["cat_label_counts"])

                        categorical_metrics = metric_df[
                            metric_df["label_id"] == r["label_id"]
                        ]
                        categorical_metrics = categorical_metrics[
                            ["row_id", "user_id", "value"]
                        ]
                        categorical_metrics["value"] = categorical_metrics[
                            "value"
                        ].apply(ast.literal_eval)

                        counts_matrix = self.build_counts_matrix(
                            categorical_metrics, counts
                        )
                        if counts_matrix is None:
                            kappa = None
                        else:
                            kappa = round(self.fleiss_kappa(counts_matrix), 2)
                            if pd.notna(kappa):
                                agreements.append(kappa)
                        r["mode_value"] = counts = {
                            k: v for k, v in counts.items() if k is not None
                        }
                        r["mode_value"] = max(counts, key=counts.get)
                        total = sum(counts.values())
                        r["kappa"] = kappa
                        if total > 0:
                            r["graph_data"] = {k: v / total for k, v in counts.items()}
                            r["num_unique"] = len(counts)
                        else:
                            r["graph_data"] = {}

                        r.pop("cat_label_counts")

                    elif r["type"] == "text":
                        try:
                            label = AnnotationsLabels.objects.get(id=r["label_id"])
                        except AnnotationsLabels.DoesNotExist:
                            logger.warning("label_not_found", label_id=r["label_id"])
                            continue

                        text_metrics = metric_df[metric_df["label_id"] == r["label_id"]]
                        # The cached corpus is dataset-wide; a scoped read
                        # computes its own and leaves the cache alone. A
                        # support session may read the cache, not fill it.
                        scoped = row_ids is not None
                        corpus = (
                            None
                            if scoped
                            else (label.metadata or {}).get(str(dataset_id))
                        )
                        if not corpus:
                            vocab, top_20, min_len, max_len, avg_len = (
                                self.build_corpus(
                                    dataset_id,
                                    label,
                                    text_metrics,
                                    persist=not scoped
                                    and not is_support_session(request),
                                )
                            )
                        else:
                            vocab = corpus.get("vocab")
                            top_20 = corpus.get("top_20")
                            min_len = corpus.get("min_len")
                            max_len = corpus.get("max_len")
                            avg_len = corpus.get("avg_len")

                        cosine_similarity, similarity_note = self.text_agreement(
                            text_metrics
                        )
                        if cosine_similarity is not None and pd.notna(
                            cosine_similarity
                        ):
                            agreements.append(cosine_similarity)
                        r["cosine_similarity"] = cosine_similarity
                        if similarity_note:
                            r["cosine_similarity_note"] = similarity_note
                        r["len_range"] = f"{min_len}-{max_len}"
                        r["avg_len"] = avg_len
                        r["vocab_size"] = len(vocab)
                        r["key_terms"] = top_20

                    # label_id = r.pop("label_id")
                    result["labels"].append(r)

                except json.JSONDecodeError:
                    pass
            annotator_performance_df["avg_time"] = (
                (
                    pd.to_numeric(annotator_performance_df["avg_time"], errors="coerce")
                    / 60
                )
                .round(2)
                .astype(float)
            )
            result["annotators"] = annotator_performance_df.to_dict(orient="records")
            result["header"] = {
                "dataset_coverage": dataset_coverage,
                "completion_eta": (
                    round(completion_eta_seconds.item(), 2)
                    if completion_eta_seconds is not None
                    else None
                ),
                "overall_agreement": (
                    round(sum(agreements) / len(agreements), 2) if agreements else None
                ),
            }
            return self._gm.success_response(self.nan_to_none(result))
        except Http404:
            raise
        except APIException as e:
            # Scope refusals: unknown split or version (404), or a saved
            # version whose historical scores are not kept (409).
            return self._gm.custom_error_response(e.status_code, str(e.detail))
        except (ValidationError, ValueError) as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception(f"ERROR IN ANNOTATION SUMMARY: {e}")
            return self._gm.internal_server_error_response(
                get_error_message("UNABLE_TO_FETCH_ANNOTATION_SUMMARY")
            )
