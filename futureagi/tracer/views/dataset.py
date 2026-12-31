import dataclasses
import uuid
from collections.abc import Callable

import structlog
from django.conf import settings
from django.db import transaction
from django.http import Http404
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
)
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.services.dataset_schema import rejecting_schema
from model_hub.services.dataset_share import SharingRefusal, require_saved_edit
from model_hub.services.dataset_updated_time import mark_dataset_updated
from model_hub.utils.dataset_limit import DatasetLimitOutcome
from model_hub.views.utils.dataset_limit import (
    DatasetLimitCheckFailed,
    DatasetLimitReached,
    dataset_limit_check_failed_response,
    dataset_limit_reached_response,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import DatasetLimitCheckFailedErrorSerializer
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tracer.models.project import Project
from tracer.models.topics import Topic
from tracer.serializers.dataset import (
    AddToExistingDatasetObserveSerializer,
    AddToNewDatasetObserveSerializer,
    ObserveDatasetSerializer,
)
from tracer.services.bulk_export_topic import (
    TopicFilterUnavailable,
    TopicOverCap,
    resolve_topic_filter_within_cap,
    topic_too_large_message,
)
from tracer.services.clickhouse.read_budget import (
    ReadDeadline,
    ReadDeadlineExceeded,
    is_clickhouse_query_size_error,
    is_read_budget_error,
)
from tracer.services.clickhouse.v2 import get_reader, reader_with_server_cap
from tracer.services.dataset_bulk import SPANS_UNAVAILABLE, import_spans_bulk
from tracer.services.dataset_export_scope import export_scope, workspace_scope_q
from tracer.services.dataset_sources import (
    DatasetImportResponseSerializer,
    DatasetSourcePreviewSerializer,
    DatasetSourceResponseSerializer,
    preview_sources,
    validate_import_mapping,
)
from tracer.services.topics.loop import (
    TOPIC_KEY,
    open_topic,
    topic_datasets,
    topic_ids,
    topic_reference,
)
from tracer.services.topics.observe_filter import (
    TRACE_LIST_MAX_IDS,
    window_from_filters,
)
from tracer.tasks import CHUNK_SIZE, process_spans_chunk_task

logger = structlog.get_logger(__name__)

_BULK_VALIDATION_MESSAGES = frozenset(
    {
        "Select between 1 and 200 spans for a bulk import",
        "Invalid span ID",
        "Project unavailable in this workspace",
        "Dataset unavailable in this workspace",
        "Column unavailable in this dataset",
        SPANS_UNAVAILABLE,
        "Selected span IDs are ambiguous across traces",
        "A nonempty column name of at most 255 characters is required",
        "Unsupported column data type",
        "Invalid source field",
        "Column names must be unique",
    }
)

try:
    from ee.usage.utils.usage_entries import (
        check_if_dataset_creation_is_allowed,
        send_dataset_limit_alert,
    )
except ImportError:
    check_if_dataset_creation_is_allowed = None
    send_dataset_limit_alert = None  # type: ignore[assignment]

# A select-all that carries the grid's filters resolves through the same bounded
# resolvers as the annotation-queue filter mode, one page of ids at a time. The
# page ceiling keeps the synchronous request finite (10 x 10,000 ids by default);
# a larger selection is refused before any dataset is created.
_FILTERED_SELECT_ALL_PAGE_SIZE = getattr(settings, "BULK_SELECTION_MAX_CAP", 10_000)
_FILTERED_SELECT_ALL_MAX_PAGES = 10
# One wall for every resolver page of a request, the same budget the
# annotation-queue filter mode gives its resolve.
_FILTERED_SELECT_ALL_WALL_MS = getattr(
    settings, "INTERACTIVE_READ_DEFAULT_WALL_MS", 30_000
)
# Reserve a third of the select-all wall for the root-id lookup phase.
_FILTERED_SELECT_ALL_ROOT_RESERVE_MS = _FILTERED_SELECT_ALL_WALL_MS // 3
# Trace ids per ClickHouse root-span lookup.
_ROOT_SPAN_LOOKUP_CHUNK_SIZE = 1_000
# One answer for a session that is missing, deleted or outside the project.
_SESSIONS_NOT_FOUND = "Some selected sessions could not be found."
_MIXED_PROJECT_SELECTION = (
    "The selected rows belong to more than one project. "
    "Pick rows from one project and try again."
)


class DatasetView(BaseModelViewSetMixinWithUserOrg, ModelViewSet):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    serializer_class = ObserveDatasetSerializer

    def get_queryset(self):
        dataset_id = self.kwargs.get("pk")
        # Get base queryset with automatic filtering from mixin
        queryset = super().get_queryset()

        if dataset_id:
            queryset = queryset.filter(id=dataset_id)

        # Filter by name if provided
        name = self.request.query_params.get("name")
        if name:
            queryset = queryset.filter(name__icontains=name)

        return queryset

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        organization = _request_organization(request)
        workspace = _request_workspace(request)
        if workspace is None and not self._no_workspace_read_allowed(request):
            return self._gm.bad_request(get_error_message("PROJECT_NOT_FOUND"))
        try:
            dataset = create_new_dataset(
                serializer.validated_data["name"],
                organization,
                workspace,
                str(request.user.id),
            )
        except DatasetLimitCheckFailed:
            return dataset_limit_check_failed_response()
        except DatasetLimitReached as reached:
            if send_dataset_limit_alert is not None:
                send_dataset_limit_alert(organization, reached.limit)
            return dataset_limit_reached_response()
        except ValueError as e:
            return self._gm.bad_request(str(e))
        data = self.get_serializer(dataset).data
        return Response(
            data, status=status.HTTP_201_CREATED, headers=self.get_success_headers(data)
        )

    def _export_scope(self, request, organization, workspace):
        """The scope the export worker re-checks before it writes, or None when
        the request resolved no workspace and the user does not hold the Admin
        or Owner grant over every workspace: such a request reads nothing."""
        if workspace is None and not self._no_workspace_read_allowed(request):
            return None
        return export_scope(organization, workspace, request.user)

    @validated_request(
        request_serializer=DatasetSourcePreviewSerializer,
        responses={200: DatasetSourceResponseSerializer},
    )
    @action(detail=False, methods=["post"])
    def preview_sources(self, request, *args, **kwargs):
        validated_data = request.validated_data

        org = _request_organization(request)
        workspace = _request_workspace(request)
        if self._export_scope(request, org, workspace) is None:
            return self._gm.bad_request(get_error_message("PROJECT_NOT_FOUND"))

        # Rows picked elsewhere name their project, as the two add routes read it.
        trace_ids = validated_data.get("trace_ids")
        read_deadline = (
            ReadDeadline.start(_FILTERED_SELECT_ALL_WALL_MS) if trace_ids else None
        )
        try:
            project_id = validated_data.get("project") or _project_id_from_selected_ids(
                trace_ids,
                validated_data.get("span_ids"),
                org,
                workspace,
                session_ids=validated_data.get("session_ids"),
                deadline=read_deadline,
            )
        except ValueError as e:
            return self._gm.bad_request(str(e))
        project = Project.no_workspace_objects.filter(
            workspace_scope_q("workspace", workspace, org),
            id=project_id,
            organization=org,
            deleted=False,
        ).first()
        if project is None:
            return self._gm.bad_request(get_error_message("PROJECT_NOT_FOUND"))

        return self._gm.success_response(
            {
                "project_id": str(project.id),
                **preview_sources(project, validated_data, request=request),
            }
        )

    @swagger_auto_schema(responses={503: DatasetLimitCheckFailedErrorSerializer})
    @action(detail=False, methods=["post"])
    def add_to_new_dataset(self, request, *args, **kwargs):
        org = None
        try:
            serializer = AddToNewDatasetObserveSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)

            span_ids = serializer.validated_data.get("span_ids")
            trace_ids = serializer.validated_data.get("trace_ids")
            session_ids = serializer.validated_data.get("session_ids")
            mapping_config = serializer.validated_data.get("mapping_config")
            new_dataset_name = serializer.validated_data.get("new_dataset_name")
            select_all = serializer.validated_data.get("select_all", False)
            filters = serializer.validated_data.get("filters")
            list_topic = serializer.validated_data.get("list_topic")
            project = serializer.validated_data.get("project")
            bulk_sync = serializer.validated_data.get("bulk_sync", False)
            source_kind = serializer.validated_data.get("source_kind")

            if bulk_sync:
                validate_import_mapping(mapping_config, new_columns=True)
            if not select_all:
                _check_selection_size(trace_ids)
                _check_selection_size(span_ids)

            org = _request_organization(request)
            workspace = _request_workspace(request)
            scope = self._export_scope(request, org, workspace)
            if scope is None:
                return self._gm.bad_request(get_error_message("PROJECT_NOT_FOUND"))
            read_deadline = (
                ReadDeadline.start(_FILTERED_SELECT_ALL_WALL_MS)
                if trace_ids and not select_all
                else None
            )
            if not project and not select_all:
                project = _project_id_from_selected_ids(
                    trace_ids,
                    span_ids,
                    org,
                    workspace,
                    session_ids=session_ids,
                    deadline=read_deadline,
                )

            if not project:
                return self._gm.bad_request(_no_project_message(select_all))

            if not Project.no_workspace_objects.filter(
                workspace_scope_q("workspace", workspace, org),
                id=project,
                organization=org,
                deleted=False,
            ).exists():
                return self._gm.bad_request(get_error_message("PROJECT_NOT_FOUND"))

            source = serializer.validated_data.get("topic")
            topic = open_topic(project, source["topic_id"]) if source else None
            if source and topic is None:
                raise ValueError("This topic is gone. Reload its page.")

            span_id_list = _resolve_selected_span_ids(
                request,
                project,
                select_all=select_all,
                trace_ids=trace_ids,
                span_ids=span_ids,
                session_ids=session_ids,
                filters=filters,
                list_topic=list_topic,
                raw_span_ids_for_bulk=bulk_sync,
                deadline=read_deadline,
            )
            if not span_id_list:
                _assert_dataset_creation_allowed(org)
                raise ValueError(
                    SPANS_UNAVAILABLE if bulk_sync else "No rows match the selection."
                )

            with transaction.atomic():
                metadata = None
                if topic is not None:
                    made = _locked_topic_dataset(topic, workspace)
                    if made is not None:
                        return self._gm.success_response(
                            {
                                "dataset_id": str(made.id),
                                "dataset_name": made.name,
                                "status": "existing",
                                "message": "This topic already has a dataset.",
                            }
                        )
                    # Two topics may share a name, and so what their datasets
                    # are called.
                    new_dataset_name = _free_dataset_name(
                        new_dataset_name, org, workspace
                    )
                    metadata = {
                        TOPIC_KEY: topic_reference(
                            topic,
                            filters=source["filters"],
                            rows=len(span_id_list),
                        )
                    }
                dataset = create_new_dataset(
                    new_dataset_name,
                    org,
                    workspace,
                    str(request.user.id),
                    metadata=metadata,
                )
                column_span_mapping = create_new_columns(
                    dataset, mapping_config, input_field="input" if topic else None
                )

                if bulk_sync:
                    bulk_result = import_spans_bulk(
                        dataset_id=dataset.id,
                        project_id=project,
                        organization=org,
                        workspace=workspace,
                        span_ids=span_id_list,
                        column_span_mapping=_serialize_column_mapping(
                            column_span_mapping
                        ),
                        source_context=_bulk_source_context(source_kind, project),
                    )

            if not bulk_sync:
                # Submit batch tasks only after the dataset/column transaction
                # commits so workers checking scope on another connection see them.
                create_new_cells(
                    span_id_list,
                    dataset,
                    column_span_mapping,
                    project_id=project,
                    org_id=org.id,
                    scope=scope,
                )

            if bulk_sync:
                return self._gm.success_response(
                    {
                        "dataset_id": str(dataset.id),
                        "dataset_name": dataset.name,
                        "status": "completed",
                        "message": "Dataset creation completed.",
                        **bulk_result,
                    }
                )

            return self._gm.success_response(
                {
                    "dataset_id": str(dataset.id),
                    "dataset_name": dataset.name,
                    "status": "processing",
                    "message": "Dataset creation started. Data is being processed in background.",
                }
            )

        except DatasetLimitCheckFailed:
            return dataset_limit_check_failed_response()

        except DatasetLimitReached as reached:
            # The sibling routes' refusal: 429 plus the upgrade alert, which is
            # how the frontend tells the user about a 429. Unlike them this
            # route records no DATASET_ADD usage row: it never has, and the
            # limit counts Dataset rows, not usage rows.
            if send_dataset_limit_alert is not None:
                send_dataset_limit_alert(org, reached.limit)
            return dataset_limit_reached_response()

        except (ValidationError, ValueError) as e:
            logger.exception(f"Error in creating dataset observe:  {str(e)}")
            return self._gm.bad_request(f"Error creating the dataset observe {str(e)}")

        except (Http404, APIException):
            raise

        except Exception as e:
            logger.exception(f"Error in creating dataset observe:  {str(e)}")
            return self._gm.internal_server_error_response(
                f"Error creating the dataset observe {str(e)}"
            )

    @swagger_auto_schema(
        request_body=AddToExistingDatasetObserveSerializer,
        responses={200: DatasetImportResponseSerializer},
    )
    @action(detail=False, methods=["post"])
    def add_to_existing_dataset(self, request, *args, **kwargs):
        try:
            serializer = AddToExistingDatasetObserveSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)

            span_ids = serializer.validated_data.get("span_ids")
            trace_ids = serializer.validated_data.get("trace_ids")
            session_ids = serializer.validated_data.get("session_ids")
            mapping_config = serializer.validated_data.get("mapping_config") or []
            new_mapping_config = (
                serializer.validated_data.get("new_mapping_config") or []
            )
            dataset_id = serializer.validated_data.get("dataset_id")
            select_all = serializer.validated_data.get("select_all", False)
            filters = serializer.validated_data.get("filters")
            list_topic = serializer.validated_data.get("list_topic")
            project = serializer.validated_data.get("project")
            bulk_sync = serializer.validated_data.get("bulk_sync", False)
            source_kind = serializer.validated_data.get("source_kind")

            if bulk_sync:
                if not mapping_config and not new_mapping_config:
                    raise ValueError("Mapping config cannot be empty or null")
                if mapping_config:
                    validate_import_mapping(mapping_config, new_columns=False)
                if new_mapping_config:
                    validate_import_mapping(new_mapping_config, new_columns=True)
            if not select_all:
                _check_selection_size(trace_ids)
                _check_selection_size(span_ids)

            org = _request_organization(request)
            workspace = _request_workspace(request)
            scope = self._export_scope(request, org, workspace)
            if scope is None:
                return self._gm.bad_request(get_error_message("DATASET_NOT_FOUND"))
            try:
                dataset = Dataset.no_workspace_objects.get(
                    workspace_scope_q("workspace", workspace, org),
                    id=dataset_id,
                    organization=org,
                    deleted=False,
                )
            except Dataset.DoesNotExist:
                logger.exception(f"Dataset with id {dataset_id} does not exist.")
                return self._gm.bad_request(get_error_message("DATASET_NOT_FOUND"))
            require_saved_edit(request, dataset)
            _refuse_names_of_result_columns(dataset, new_mapping_config)

            if (
                project
                and not Project.no_workspace_objects.filter(
                    workspace_scope_q("workspace", workspace, org),
                    id=project,
                    organization=org,
                ).exists()
            ):
                return self._gm.bad_request(get_error_message("PROJECT_NOT_FOUND"))

            read_deadline = (
                ReadDeadline.start(_FILTERED_SELECT_ALL_WALL_MS)
                if trace_ids and not select_all
                else None
            )
            if not project and not select_all:
                project = _project_id_from_selected_ids(
                    trace_ids,
                    span_ids,
                    org,
                    workspace,
                    session_ids=session_ids,
                    deadline=read_deadline,
                )
                if not project:
                    return self._gm.bad_request(_no_project_message(select_all))

            span_id_list = _resolve_selected_span_ids(
                request,
                project,
                select_all=select_all,
                trace_ids=trace_ids,
                span_ids=span_ids,
                session_ids=session_ids,
                filters=filters,
                list_topic=list_topic,
                raw_span_ids_for_bulk=bulk_sync,
                deadline=read_deadline,
            )
            if not span_id_list:
                raise ValueError(
                    SPANS_UNAVAILABLE if bulk_sync else "No rows match the selection."
                )

            with transaction.atomic():
                columns_to_span_fields = []
                column_to_span_dict = {}

                for obj in mapping_config:
                    try:
                        column_name = obj.get("col_name")
                        span_field = obj.get("span_field") or column_name
                        column = Column.no_workspace_objects.get(
                            name=column_name, dataset=dataset, deleted=False
                        )
                        columns_to_span_fields.append(
                            {"column": column, "span_field": span_field}
                        )
                        column_to_span_dict[column_name] = span_field
                    except Column.DoesNotExist as e:
                        logger.exception(
                            "dataset_column_does_not_exist",
                            column_name=column_name,
                        )
                        raise ValueError(
                            f"Column with name {column_name} does not exist."
                        ) from e

                if new_mapping_config and len(new_mapping_config) > 0:
                    column_span_mapping = create_new_columns(
                        dataset, new_mapping_config
                    )
                    if column_span_mapping and len(column_span_mapping) > 0:
                        columns_to_span_fields.extend(column_span_mapping)
                        for item in column_span_mapping:
                            column_to_span_dict[item.get("column").name] = item.get(
                                "span_field"
                            )

                columns = Column.no_workspace_objects.filter(
                    dataset=dataset, deleted=False
                )

                for column in columns:
                    if column.name not in column_to_span_dict:
                        columns_to_span_fields.append(
                            {"column": column, "span_field": None}
                        )

                if bulk_sync:
                    bulk_result = import_spans_bulk(
                        dataset_id=dataset.id,
                        project_id=project,
                        organization=org,
                        workspace=workspace,
                        span_ids=span_id_list,
                        column_span_mapping=_serialize_column_mapping(
                            columns_to_span_fields
                        ),
                        source_context=_bulk_source_context(source_kind, project),
                    )

            if not bulk_sync:
                # Submit batch tasks only after new columns commit so workers
                # inspecting scope on another connection see the committed rows.
                create_new_cells(
                    span_id_list,
                    dataset,
                    columns_to_span_fields,
                    project_id=project,
                    org_id=org.id,
                    scope=scope,
                )

            if not bulk_sync or bulk_result["added"]:
                mark_dataset_updated(dataset.pk)
            if bulk_sync:
                return self._gm.success_response(
                    {
                        "dataset_id": str(dataset.id),
                        "dataset_name": dataset.name,
                        "status": "completed",
                        "message": "Data added to existing dataset.",
                        **bulk_result,
                    }
                )

            return self._gm.success_response(
                {
                    "dataset_id": str(dataset.id),
                    "status": "processing",
                    "message": "Data is being added to existing dataset in background.",
                    # The rows are read later, so the person is told now that
                    # the worker leaves out the ones the schema refuses.
                    **(
                        {"schema_enforced": True}
                        if rejecting_schema(dataset) is not None
                        else {}
                    ),
                }
            )

        except SharingRefusal as refused:
            return Response(refused.detail, status=refused.status_code)

        except (ValidationError, ValueError) as e:
            logger.exception(f"Error in adding to existing dataset:  {str(e)}")
            return self._gm.bad_request(f"Error adding to existing dataset {str(e)}")

        except (Http404, APIException):
            raise

        except Exception as e:
            logger.exception(f"Error in adding to existing dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Error adding to existing dataset {str(e)}"
            )


def _no_project_message(select_all):
    if select_all:
        return "Send the project whose traces should be added."
    return (
        "None of these traces, spans or sessions was found in one project of this "
        "workspace. Check the IDs."
    )


def _request_organization(request):
    return getattr(request, "organization", None) or request.user.organization


def _request_workspace(request):
    return getattr(request, "workspace", None)


def _refuse_names_of_result_columns(dataset, new_columns):
    """Refuse a new column named like a prompt or evaluation column.

    The screens list only plain columns, so they call such a name new. Rows
    written there would pass for the results of that prompt or evaluation.
    """
    name = (
        Column.no_workspace_objects.filter(
            dataset=dataset,
            deleted=False,
            name__in=[item.get("col_name") for item in new_columns],
        )
        .exclude(source=SourceChoices.OTHERS.value)
        .values_list("name", flat=True)
        .first()
    )
    if name is not None:
        raise ValueError(
            f'because "{name}" already holds the results of a prompt, an evaluation '
            "or another step. Choose another name for the new column."
        )


def _bulk_source_context(source_kind, project_id):
    if not source_kind:
        return None
    return {"kind": source_kind, "project_id": str(project_id)}


def _serialize_column_mapping(column_span_mapping):
    return [
        {
            "column_id": str(item["column"].id),
            "column_name": item["column"].name,
            "span_field": item["span_field"],
            **(
                {"created_by_export": bool(item["created_by_export"])}
                if "created_by_export" in item
                else {}
            ),
        }
        for item in column_span_mapping
    ]


def _resolve_selected_span_ids(
    request,
    project,
    *,
    select_all=False,
    trace_ids=None,
    span_ids=None,
    session_ids=None,
    filters=None,
    list_topic: str | None = None,
    raw_span_ids_for_bulk=False,
    deadline=None,
):
    if select_all:
        return _span_ids_for_select_all(
            request,
            project,
            trace_ids,
            span_ids,
            filters=filters,
            list_topic=list_topic,
        )
    if trace_ids and len(trace_ids) > 0:
        return _root_span_ids_for_trace_ids(
            request, trace_ids, project_id=project, deadline=deadline
        )
    if span_ids and len(span_ids) > 0:
        if raw_span_ids_for_bulk:
            return [str(span_id) for span_id in span_ids]
        return _span_ids_for_span_ids(request, span_ids, project_id=project)
    if session_ids and len(session_ids) > 0:
        resolved = _root_span_ids_for_session_ids(
            request, session_ids, project_id=project
        )
        if not resolved and not raw_span_ids_for_bulk:
            raise ValueError("No rows match the selection.")
        return resolved
    raise ValueError("No trace or span ids provided")


def _check_selection_size(ids):
    """Refuse an explicit id list past the row ceiling of a select-all."""
    if len(ids or ()) > _FILTERED_SELECT_ALL_PAGE_SIZE * _FILTERED_SELECT_ALL_MAX_PAGES:
        raise ValueError(
            "The selection is too large to add at once. Select fewer rows and "
            "try again."
        )


class SelectionReadTooSlow(ValueError):
    """Raised when a bounded ClickHouse root-id read exhausts its budget."""


def _bounded_root_id_rows(trace_ids, *, project_id=None, org_id=None, deadline=None):
    """Read ``(root_span_id, project_id)`` rows for ``trace_ids`` in bounded
    chunks under ``deadline``, mapping read-budget errors to
    ``SelectionReadTooSlow``."""
    ids = sorted({str(trace_id) for trace_id in trace_ids})
    if not ids:
        return []
    effective_deadline = deadline or ReadDeadline.start(_FILTERED_SELECT_ALL_WALL_MS)
    rows: list[tuple[str, str | None]] = []
    try:
        with get_reader() as reader:
            for start in range(0, len(ids), _ROOT_SPAN_LOOKUP_CHUNK_SIZE):
                chunk = ids[start : start + _ROOT_SPAN_LOOKUP_CHUNK_SIZE]
                rows.extend(
                    reader.all_root_ids_by_trace_ids(
                        chunk,
                        project_id=project_id,
                        org_id=org_id,
                        deadline=effective_deadline,
                    )
                )
    except Exception as exc:  # noqa: BLE001
        if not is_read_budget_error(exc):
            raise
        logger.warning(
            "dataset_trace_root_ids_over_budget",
            project_id=str(project_id) if project_id else None,
            trace_count=len(ids),
            error_type=type(exc).__name__,
        )
        raise SelectionReadTooSlow(
            "The selection took too long to read. Pick fewer traces and try again."
        ) from exc
    return rows


def _project_id_from_selected_ids(
    trace_ids,
    span_ids,
    organization,
    workspace,
    *,
    session_ids=None,
    deadline=None,
):
    if organization is None:
        return None
    if trace_ids:
        rows = _bounded_root_id_rows(
            trace_ids,
            org_id=str(organization.id),
            deadline=deadline,
        )
        return _single_allowed_project_id(
            [project_id for _span_id, project_id in rows],
            organization,
            workspace,
        )

    if span_ids:
        with get_reader() as reader:
            spans = reader.list_by_ids(
                [str(span_id) for span_id in span_ids],
                org_id=str(organization.id),
                include_heavy=False,
                dedup_via_limit_by=True,
                columns=["project_id"],
            )
        return _single_allowed_project_id(
            [
                span["project_id"] if isinstance(span, dict) else span.project_id
                for span in spans
            ],
            organization,
            workspace,
        )

    if session_ids:
        allowed_project_ids = list(
            Project.no_workspace_objects.filter(
                workspace_scope_q("workspace", workspace, organization),
                organization=organization,
                deleted=False,
            ).values_list("id", flat=True)
        )
        session_id_list = [str(session_id) for session_id in session_ids]
        with get_reader() as reader:
            for pid in allowed_project_ids:
                if reader.roots_by_session_ids(session_id_list, project_id=str(pid)):
                    return pid

    return None


def _single_allowed_project_id(project_ids, organization, workspace):
    allowed = _allowed_project_id_strings(project_ids, organization, workspace)
    if len(allowed) > 1:
        raise ValueError(_MIXED_PROJECT_SELECTION)
    return next(iter(allowed), None)


def _allowed_project_id_strings(project_ids, organization, workspace):
    ids = [str(project_id) for project_id in project_ids if project_id]
    if not ids:
        return set()
    return {
        str(project_id)
        for project_id in Project.no_workspace_objects.filter(
            workspace_scope_q("workspace", workspace, organization),
            id__in=ids,
            organization=organization,
        ).values_list("id", flat=True)
    }


def _root_span_ids_for_trace_ids(request, trace_ids, project_id=None, *, deadline=None):
    trace_id_list = [str(trace_id) for trace_id in trace_ids or []]
    if not trace_id_list:
        return []

    org = _request_organization(request)
    workspace = _request_workspace(request)
    roots = _bounded_root_id_rows(
        trace_id_list,
        project_id=str(project_id) if project_id else None,
        org_id=None if project_id else str(org.id),
        deadline=deadline,
    )

    if not project_id:
        allowed_project_ids = _allowed_project_id_strings(
            {root_project_id for _root_id, root_project_id in roots if root_project_id},
            org,
            workspace,
        )
        roots = [root for root in roots if root[1] and root[1] in allowed_project_ids]

    return [root_id for root_id, _root_project_id in roots]


def _span_ids_for_span_ids(request, span_ids, project_id=None):
    span_id_list = [str(span_id) for span_id in span_ids or []]
    if not span_id_list:
        return []

    org = _request_organization(request)
    workspace = _request_workspace(request)
    with get_reader() as reader:
        ch_spans = reader.list_by_ids(
            span_id_list,
            project_id=str(project_id) if project_id else None,
            org_id=None if project_id else str(org.id),
            include_heavy=False,
            dedup_via_limit_by=True,
            columns=["id", "project_id"],
        )

    if not project_id:
        allowed_project_ids = _allowed_project_id_strings(
            [
                span["project_id"] if isinstance(span, dict) else span.project_id
                for span in ch_spans
            ],
            org,
            workspace,
        )
        ch_spans = [
            span
            for span in ch_spans
            if str(span["project_id"] if isinstance(span, dict) else span.project_id)
            in allowed_project_ids
        ]

    ch_span_ids = {
        str(span["id"] if isinstance(span, dict) else span.id) for span in ch_spans
    }
    if ch_span_ids:
        return [span_id for span_id in span_id_list if span_id in ch_span_ids]

    return []


def _root_span_ids_for_session_ids(request, session_ids, project_id=None):
    """Return one root span id per trace in the given sessions.

    Sessions come in the order asked, each session's traces oldest first.
    When ``project_id`` is omitted, derives it from the request's workspace
    projects. Reads ids only, at most the row ceiling plus one trace, under
    one request wall, so a larger selection is refused before any span
    content is read.

    Every session asked for must hold a retained trace of the project, and
    every root id must name a single trace there; otherwise the request is
    refused before a dataset exists. A trace with several parentless spans
    gives a single row (the earliest root), and a trace that comes back under
    two asked ids of one merged session is added once.
    """
    from tracer.services.analysis_retention import retained_spans

    wanted = list(dict.fromkeys(str(session_id) for session_id in (session_ids or [])))
    if not wanted:
        return []

    if not project_id and request is not None:
        org = _request_organization(request)
        if org is None:
            return []
        workspace = _request_workspace(request)
        project_id = _project_id_from_selected_ids(
            None, None, org, workspace, session_ids=wanted
        )
    if not project_id:
        return []

    # The same row ceiling as a filtered select-all.
    row_ceiling = _FILTERED_SELECT_ALL_PAGE_SIZE * _FILTERED_SELECT_ALL_MAX_PAGES
    deadline = ReadDeadline.start(_FILTERED_SELECT_ALL_WALL_MS)
    try:
        with get_reader() as reader:
            roots = reader.root_ids_by_session_ids(
                wanted,
                project_id=str(project_id),
                limit=row_ceiling + 1,
                deadline=deadline,
            )
            if len({str(root.trace_id) for root in roots}) > row_ceiling:
                raise ValueError(
                    "The selection is too large to add at once. Pick fewer "
                    "sessions and try again."
                )
            roots = retained_spans(project_id, roots)

            roots_by_session: dict[str, list] = {}
            for root in roots:
                roots_by_session.setdefault(str(root.trace_session_id), []).append(root)
            if any(session_id not in roots_by_session for session_id in wanted):
                raise ValueError(_SESSIONS_NOT_FOUND)

            span_id_list: list[str] = []
            seen_traces: set[str] = set()
            for session_id in wanted:
                for root in roots_by_session[session_id]:
                    trace_id = str(root.trace_id)
                    if trace_id in seen_traces:
                        continue
                    seen_traces.add(trace_id)
                    span_id_list.append(str(root.id))

            # The copy reads each row by its span id, so that id must name
            # one trace of the project.
            if reader.span_ids_in_several_traces(
                span_id_list, project_id=str(project_id), deadline=deadline
            ):
                raise ValueError("Some selected sessions could not be added.")
    except ReadDeadlineExceeded as exc:
        raise ValueError(
            "The selection took too long to read. Pick fewer sessions and try again."
        ) from exc
    except ValueError:
        raise
    except Exception as exc:
        if not is_read_budget_error(exc):
            raise
        logger.warning(
            "dataset_session_resolve_over_budget",
            project_id=str(project_id),
            error_type=type(exc).__name__,
        )
        raise ValueError(
            "The selection took too long to read. Pick fewer sessions and try again."
        ) from exc
    return span_id_list


def _span_ids_for_select_all(
    request,
    project_id,
    trace_ids,
    span_ids,
    filters=None,
    list_topic: str | None = None,
):
    if not project_id:
        return []

    if filters is not None:
        return _span_ids_for_filtered_select_all(
            request, project_id, filters, trace_ids, span_ids, list_topic=list_topic
        )

    # Legacy payload without ``filters``: every live row in the project minus
    # the exclusions. The grid always sends its filters now, because this path
    # ignores the time window and filters the user's count was taken under.
    # It keeps the row ceiling and the wall of a filtered select-all. The LIMIT
    # bounds the ids held here, not the scan, so the server stops that itself.
    org = _request_organization(request)
    row_ceiling = _FILTERED_SELECT_ALL_PAGE_SIZE * _FILTERED_SELECT_ALL_MAX_PAGES
    try:
        with reader_with_server_cap(_FILTERED_SELECT_ALL_WALL_MS, get_reader) as reader:
            if trace_ids is not None:
                ch_span_ids = reader.root_ids_by_project(
                    str(project_id),
                    org_id=str(org.id),
                    exclude_trace_ids=[str(trace_id) for trace_id in trace_ids],
                    limit=row_ceiling + 1,
                )
            elif span_ids is not None:
                ch_span_ids = reader.ids_by_project(
                    str(project_id),
                    org_id=str(org.id),
                    exclude_ids=[str(span_id) for span_id in span_ids],
                    limit=row_ceiling + 1,
                )
            else:
                ch_span_ids = []
    except Exception as exc:
        if is_clickhouse_query_size_error(exc):
            raise ValueError(
                "Too many rows are excluded from the selection. Send filters "
                "that leave them out and try again."
            ) from exc
        if not is_read_budget_error(exc):
            raise
        logger.warning(
            "dataset_select_all_read_over_budget",
            project_id=str(project_id),
            error_type=type(exc).__name__,
        )
        raise ValueError(
            "The selection took too long to read. Send filters with a time "
            "range and try again."
        ) from exc
    if len(ch_span_ids) > row_ceiling:
        raise ValueError(
            "The selection is too large to add at once. Send filters with a "
            "time range and try again."
        )

    return ch_span_ids


def _list_topic_entries(
    request, project_id, list_topic: str, filters: list[dict]
) -> list[dict]:
    """The id-list filter the Trace list appends for its ``topic``: the same
    window and cap, so the selection holds the traces the grid counted.
    With Topics off the list ignores its topic, so the selection does too."""
    from tracer.services.topics.gate import topics_enabled

    if not topics_enabled(request):
        return []
    try:
        return resolve_topic_filter_within_cap(
            request,
            str(project_id),
            list_topic,
            window_from_filters(filters),
            TRACE_LIST_MAX_IDS,
        )
    except TopicOverCap as exc:
        raise ValueError(
            topic_too_large_message(exc.cap, where="list's window", retry="try again")
        ) from exc
    except TopicFilterUnavailable as exc:
        raise ValueError("This topic is not available for this selection.") from exc


def _span_ids_for_filtered_select_all(
    request, project_id, filters, trace_ids, span_ids, list_topic: str | None = None
):
    """Resolve a grid select-all to exactly the rows the grid counted.

    ``filters`` is the grid's own list filter payload (time window included);
    ``list_topic`` is the Trace list's topic, resolved once so every page
    reads the same ids. ``trace_ids`` / ``span_ids`` carry the rows
    deselected under select-all. Trace selections resolve to one root span
    per trace, so a trace becomes one dataset row. Every page shares one
    request wall; an empty result is refused here, before the caller creates
    a dataset.
    """
    from model_hub.services.bulk_selection import (
        BulkSelectionAmbiguousIdentity,
        BulkSelectionReadIncomplete,
        ResolveResult,
        resolve_filtered_span_ids,
        resolve_filtered_trace_ids,
    )

    resolver: Callable[..., ResolveResult]
    if trace_ids is not None:
        resolver = resolve_filtered_trace_ids
        exclude_ids = {str(trace_id) for trace_id in trace_ids}
    elif span_ids is not None:
        resolver = resolve_filtered_span_ids
        exclude_ids = {str(span_id) for span_id in span_ids}
    else:
        raise ValueError("No trace or span ids provided")
    if list_topic:
        filters = [
            *filters,
            *_list_topic_entries(request, project_id, list_topic, filters),
        ]

    selected_ids: list[str] = []
    seen: set[str] = set()
    cursor = None
    # A page that ends on a read-budget checkpoint returns fewer ids than the
    # page size. Running out of pages is only "too large" when none did.
    every_page_full = True
    deadline = ReadDeadline.start(_FILTERED_SELECT_ALL_WALL_MS)
    resolve_wall_ms = (
        _FILTERED_SELECT_ALL_WALL_MS - _FILTERED_SELECT_ALL_ROOT_RESERVE_MS
    )
    resolve_deadline = (
        dataclasses.replace(deadline, total_ms=resolve_wall_ms)
        if trace_ids is not None
        else deadline
    )
    try:
        for _page in range(_FILTERED_SELECT_ALL_MAX_PAGES):
            result = resolver(
                project_id=project_id,
                filters=filters,
                exclude_ids=exclude_ids,
                organization=_request_organization(request),
                workspace=_request_workspace(request),
                cap=_FILTERED_SELECT_ALL_PAGE_SIZE,
                user=request.user,
                cursor=cursor,
                resumable=True,
                deadline=resolve_deadline,
            )
            for raw_id in result.ids:
                selected_id = str(raw_id)
                if selected_id not in seen:
                    seen.add(selected_id)
                    selected_ids.append(selected_id)
            if result.continuation is None:
                break
            if result.continuation == cursor:
                raise ValueError("The selection could not be read completely.")
            if len(result.ids) < _FILTERED_SELECT_ALL_PAGE_SIZE:
                every_page_full = False
            cursor = result.continuation
        else:
            if every_page_full:
                raise ValueError(
                    "The selection is too large to add at once. Narrow the "
                    "filters or the time range and try again."
                )
            raise ValueError(
                "The selection could not be read completely. Narrow the filters "
                "or the time range and try again."
            )
    except Project.DoesNotExist as exc:
        raise ValueError(get_error_message("PROJECT_NOT_FOUND")) from exc
    except ReadDeadlineExceeded as exc:
        logger.warning(
            "dataset_select_all_resolve_timed_out",
            project_id=str(project_id),
            wall_ms=_FILTERED_SELECT_ALL_WALL_MS,
        )
        raise ValueError(
            "The selection took too long to read. Narrow the filters or the "
            "time range and try again."
        ) from exc
    except (BulkSelectionReadIncomplete, BulkSelectionAmbiguousIdentity) as exc:
        logger.warning(
            "dataset_select_all_resolve_incomplete",
            project_id=str(project_id),
            error_code=str(exc),
        )
        raise ValueError(
            "The selection could not be read completely. Narrow the filters or "
            "the time range and try again."
        ) from exc

    if trace_ids is not None:
        try:
            span_id_list = _first_root_span_id_per_trace(
                selected_ids, project_id, deadline=deadline
            )
        except Exception as exc:  # noqa: BLE001
            if not is_read_budget_error(exc):
                raise
            logger.warning(
                "dataset_select_all_root_ids_over_budget",
                project_id=str(project_id),
                trace_count=len(selected_ids),
                wall_ms=_FILTERED_SELECT_ALL_WALL_MS,
                error_type=type(exc).__name__,
            )
            raise ValueError(
                "The selection took too long to read. Narrow the filters or the "
                "time range and try again."
            ) from exc
    else:
        span_id_list = selected_ids
    if not span_id_list:
        raise ValueError("No rows match the selection.")
    return span_id_list


def _first_root_span_id_per_trace(trace_ids, project_id, deadline=None):
    """Return one root span id per trace, in ``trace_ids`` order.

    A trace with several parentless spans still yields a single row; the
    earliest root wins (``root_ids_by_trace_ids`` orders by start_time, id).
    """
    root_by_trace: dict[str, str] = {}
    with get_reader() as reader:
        for start in range(0, len(trace_ids), _ROOT_SPAN_LOOKUP_CHUNK_SIZE):
            chunk = trace_ids[start : start + _ROOT_SPAN_LOOKUP_CHUNK_SIZE]
            roots = reader.root_ids_by_trace_ids(
                chunk, project_ids=[str(project_id)], deadline=deadline
            )
            for trace_id, (span_id, _pid) in roots.items():
                root_by_trace.setdefault(trace_id, span_id)
    return [
        root_by_trace[trace_id] for trace_id in trace_ids if trace_id in root_by_trace
    ]


def _assert_dataset_creation_allowed(organization):
    if check_if_dataset_creation_is_allowed is not None:
        # Observe creations are never SDK uploads, so the limit binds them.
        check = check_if_dataset_creation_is_allowed(organization)
        if check.outcome == DatasetLimitOutcome.UNVERIFIED:
            raise DatasetLimitCheckFailed
        if check.outcome == DatasetLimitOutcome.LIMIT_REACHED:
            raise DatasetLimitReached(check.limit)


def _locked_topic_dataset(topic, workspace):
    """The dataset the topic already has, or None. Called inside the create
    transaction, with the topic's row locked first, so two requests at once
    take turns and the second finds what the first made."""
    Topic._base_manager.select_for_update(no_key=True, of=("self",)).filter(
        id=topic.id
    ).first()
    ids = topic_ids(topic.project, topic.id)
    return topic_datasets(topic.project, ids, workspace=workspace).first()


def _free_dataset_name(name, organization, workspace):
    """``name``, or the first of "name (2)", "name (3)"… no dataset here has."""
    taken = set(
        Dataset.no_workspace_objects.filter(
            workspace_scope_q("workspace", workspace, organization),
            organization=organization,
            name__startswith=name,
        ).values_list("name", flat=True)
    )
    free, n = name, 2
    while free in taken:
        free, n = f"{name} ({n})", n + 1
    return free


def create_new_dataset(
    new_dataset_name, organization, workspace, user_id, *, metadata=None
):
    if Dataset.no_workspace_objects.filter(
        workspace_scope_q("workspace", workspace, organization),
        name=new_dataset_name,
        organization=organization,
        deleted=False,
    ).exists():
        raise ValueError(get_error_message("DATASET_EXIST_IN_ORG"))

    _assert_dataset_creation_allowed(organization)

    return Dataset.no_workspace_objects.create(
        id=uuid.uuid4(),
        name=new_dataset_name,
        organization=organization,
        workspace=workspace,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        source=DatasetSourceChoices.OBSERVE.value,
        user_id=user_id,
        metadata=metadata or {},
    )


def create_new_columns(dataset, mapping_config, *, input_field=None):
    """The mapped columns, made where the dataset has none of the name. One that
    is read from ``input_field`` is marked as the dataset's input."""
    if not isinstance(mapping_config, list):
        raise ValueError("Mapping config must be a list")

    columns_to_create = []
    column_order = []
    column_config: dict[str, dict[str, bool | str | None]] = {}
    new_columns = []
    column_span_mapping = []
    column_span_mapping_dict = {}

    for obj in mapping_config:
        new_col_name = obj.get("col_name")
        span_col_name = obj.get("span_field") or new_col_name
        new_col_data_type = obj.get("data_type")

        new_col_data_type = new_col_data_type or DataTypeChoices.TEXT.value

        try:
            column = Column.objects.get(
                name=new_col_name, dataset=dataset, deleted=False
            )
            column_span_mapping.append(
                {
                    "column": column,
                    "span_field": span_col_name,
                    "created_by_export": False,
                }
            )
        except Column.DoesNotExist:
            column = Column(
                id=uuid.uuid4(),
                name=new_col_name,
                data_type=new_col_data_type,
                source=SourceChoices.OTHERS.value,
                dataset=dataset,
            )
            columns_to_create.append(column)
            column_order.append(str(column.id))
            column_config[str(column.id)] = {"is_visible": True, "is_frozen": None}
            if input_field and span_col_name == input_field:
                column_config[str(column.id)]["role"] = "input"
            column_span_mapping_dict[new_col_name] = span_col_name

    if len(columns_to_create) > 0:
        new_columns = Column.objects.bulk_create(columns_to_create)

    for column in new_columns:
        column_span_mapping.append(
            {
                "column": column,
                "span_field": column_span_mapping_dict.get(column.name, None),
                "created_by_export": True,
            }
        )

    existing_column_order = dataset.column_order or []
    existing_column_config = dataset.column_config or {}

    if len(column_order) > 0:
        existing_column_order.extend(column_order)

    if len(column_config) > 0:
        existing_column_config.update(column_config)

    dataset.column_order = existing_column_order
    dataset.column_config = existing_column_config
    dataset.save(update_fields=["column_order", "column_config"])

    return column_span_mapping


def _submit_or_run_sync(
    batch,
    dataset_id,
    column_span_mapping_data,
    *,
    project_id=None,
    org_id=None,
    scope=None,
):
    """Submit task via Temporal, fall back to synchronous execution."""
    try:
        process_spans_chunk_task.delay(
            batch,
            dataset_id,
            column_span_mapping_data,
            project_id,
            org_id,
            scope=scope,
        )
    except Exception:
        logger.warning(
            "temporal_submit_failed_running_sync",
            dataset_id=dataset_id,
            batch_size=len(batch),
        )
        # Fall back to synchronous execution
        process_spans_chunk_task(
            batch,
            dataset_id,
            column_span_mapping_data,
            project_id,
            org_id,
            scope=scope,
        )


def create_new_cells(
    span_ids,
    dataset,
    column_span_mapping,
    *,
    project_id=None,
    org_id=None,
    scope=None,
):
    """Submit Celery/Temporal batches of span ids for cell processing.

    CH25 migration (D-027): callers used to pass an
    ``ObservationSpan.objects.filter(...)`` queryset; the body relied on
    ``.count()`` + ``.values_list("id", flat=True).iterator()``. Spans
    now live in ClickHouse — the caller materializes ids via the CH
    reader (or via a PG pre-validation step for the select_all + exclude
    paths that need exclusion semantics) and hands a plain
    ``list[str]`` to this function.

    Args:
        span_ids: iterable of span id strings (uuid). The caller is
            responsible for tenant scoping (we no longer apply
            ``project__organization=org`` here — the function trusts the
            list it received).
        dataset: ``Dataset`` model instance.
        column_span_mapping: list of ``{column, span_field}`` dicts.
        scope: the request's authorized scope, which the worker re-checks
            before it reads and again before it writes.
    """
    span_ids_list = [str(sid) for sid in span_ids or []]
    if len(span_ids_list) == 0:
        raise ValueError("No observation spans provided")

    if len(column_span_mapping) == 0:
        raise ValueError("No column span mapping provided")

    # Prepare serializable column mapping
    # Send both column_id and column_name for fallback
    column_span_mapping_data = _serialize_column_mapping(column_span_mapping)

    # Split into batches
    batch_size = CHUNK_SIZE
    total_batches = (len(span_ids_list) + batch_size - 1) // batch_size
    batch: list[str] = []

    for span_id in span_ids_list:
        batch.append(span_id)

        if len(batch) >= CHUNK_SIZE:
            _submit_or_run_sync(
                batch,
                str(dataset.id),
                column_span_mapping_data,
                project_id=project_id,
                org_id=org_id,
                scope=scope,
            )
            batch = []

    # Process remaining
    if batch:
        _submit_or_run_sync(
            batch,
            str(dataset.id),
            column_span_mapping_data,
            project_id=project_id,
            org_id=org_id,
            scope=scope,
        )

    logger.info(
        f"dataset_creation_tasks_submitted: dataset_id={dataset.id}, "
        f"total_spans={len(span_ids_list)}, total_batches={total_batches}, "
        f"batch_size={batch_size}"
    )

    # Returns nothing - tasks run independently in background
