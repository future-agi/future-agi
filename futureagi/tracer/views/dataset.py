import hashlib
import json
import uuid
from copy import copy

import structlog
from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.db.models import Max, Q
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from model_hub.models.choices import DatasetSourceChoices, ModelTypes, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.row_source_gate import row_source_enabled
from model_hub.services.row_sources import SOURCE_CONTEXT_VERSION
from model_hub.views.utils.dataset_limit import (
    DatasetLimitCheckFailed,
    DatasetLimitReached,
    dataset_limit_check_failed_response,
    dataset_limit_reached_response,
)
from tfc.routers import force_primary
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.api_serializers import DatasetLimitCheckFailedErrorSerializer
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tracer.models.dataset_import_request import DatasetImportRequest
from tracer.models.project import Project
from tracer.serializers.dataset import (
    AddToExistingDatasetObserveSerializer,
    AddToNewDatasetObserveSerializer,
    ObserveDatasetSerializer,
)
from tracer.services.clickhouse.read_budget import ReadDeadline, ReadDeadlineExceeded
from tracer.services.clickhouse.v2 import get_reader
from tracer.services.dataset_sources import (
    DatasetImportResponseSerializer,
    DatasetSourcePreviewSerializer,
    DatasetSourceResponseSerializer,
    preview_sources,
    validate_import_mapping,
)
from tracer.tasks import CHUNK_SIZE, process_spans_chunk_task
from tracer.tasks.dataset import (
    CH_EXPORT_READ_BATCH_SIZE,
    _export_span_field_value,
    _export_span_rows,
    _serialize_cell_value,
)
from tracer.utils.media_offload import resolve_media
from collections.abc import Callable
from model_hub.utils.dataset_limit import DatasetLimitOutcome

logger = structlog.get_logger(__name__)

# Synchronous whole-session exports must fit within one bounded request.
SESSION_EXPORT_MAX_SESSIONS = 100
SESSION_EXPORT_MAX_TURNS = 1000
SESSION_EXPORT_MAX_BYTES = 10 * 1024 * 1024
SESSION_EXPORT_MAX_PAGES = 10


def _check_session_export_limit(value, maximum, unit):
    if value > maximum:
        raise ValueError(
            f"Session export limit: {maximum} {unit}; use narrower filters."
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
# Trace ids per ClickHouse root-span lookup.
_ROOT_SPAN_LOOKUP_CHUNK_SIZE = 1_000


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

    @validated_request(
        request_serializer=DatasetSourcePreviewSerializer,
        responses={200: DatasetSourceResponseSerializer},
    )
    @action(detail=False, methods=["post"])
    def preview_sources(self, request, *args, **kwargs):
        serializer = request.validated_serializer
        org = _request_organization(request)
        project = Project.no_workspace_objects.filter(
            _workspace_scope_q("workspace", _request_workspace(request), org),
            id=serializer.validated_data["project"],
            organization=org,
        ).first()
        if project is None:
            return self._gm.bad_request(get_error_message("PROJECT_NOT_FOUND"))
        return self._gm.success_response(
            preview_sources(project, serializer.validated_data, request=request)
        )

    @validated_request(
        request_serializer=AddToNewDatasetObserveSerializer,
        responses={
            200: DatasetImportResponseSerializer,
            503: DatasetLimitCheckFailedErrorSerializer,
        },
    )
    @action(detail=False, methods=["post"])
    def add_to_new_dataset(self, request, *args, **kwargs):
        """Start an Observe import; use Idempotency-Key for retries of span imports."""
        try:
            serializer = request.validated_serializer
            if serializer.validated_data.get("bulk_sync"):
                return _bulk_dataset_response(self._gm, request, serializer)
            return _run_observe_import(self._gm, request, serializer, "new")

        except _ImportKeyConflict as exc:
            return self._gm.custom_error_response(422, str(exc))

        except _ObserveImportBadRequest as exc:
            return self._gm.bad_request(str(exc))

        except DatasetLimitCheckFailed:
            return dataset_limit_check_failed_response()

        except DatasetLimitReached as reached:
            # The sibling routes' refusal: 429 plus the upgrade alert, which is
            # how the frontend tells the user about a 429. Unlike them this
            # route records no DATASET_ADD usage row: it never has, and the
            # limit counts Dataset rows, not usage rows.
            if send_dataset_limit_alert is not None:
                send_dataset_limit_alert(_request_organization(request), reached.limit)
            return dataset_limit_reached_response()

        except (ValidationError, ValueError) as e:
            logger.exception(f"Error in creating dataset observe:  {str(e)}")
            return self._gm.bad_request(f"Error creating the dataset observe {str(e)}")

        except Exception as e:
            logger.exception(f"Error in creating dataset observe:  {str(e)}")
            return self._gm.internal_server_error_response(
                f"Error creating the dataset observe {str(e)}"
            )

    @validated_request(
        request_serializer=AddToExistingDatasetObserveSerializer,
        responses={200: DatasetImportResponseSerializer},
    )
    @action(detail=False, methods=["post"])
    def add_to_existing_dataset(self, request, *args, **kwargs):
        """Append an Observe import; use Idempotency-Key for retries of span imports."""
        try:
            serializer = request.validated_serializer
            if serializer.validated_data.get("bulk_sync"):
                return _bulk_dataset_response(self._gm, request, serializer)
            return _run_observe_import(self._gm, request, serializer, "existing")

        except _ImportKeyConflict as exc:
            return self._gm.custom_error_response(422, str(exc))

        except _ObserveImportBadRequest as exc:
            return self._gm.bad_request(str(exc))

        except (ValidationError, ValueError) as e:
            logger.exception(f"Error in adding to existing dataset:  {str(e)}")
            return self._gm.bad_request(f"Error adding to existing dataset {str(e)}")

        except Exception as e:
            logger.exception(f"Error in adding to existing dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Error adding to existing dataset {str(e)}"
            )


class _ImportKeyConflict(Exception):
    pass


class _ObserveImportBadRequest(Exception):
    pass


def _idempotency_key(request):
    raw = request.headers.get("Idempotency-Key")
    if raw is None:
        return None
    try:
        key = uuid.UUID(raw)
    except ValueError:
        key = None
    if key is None or str(key) != raw:
        raise _ObserveImportBadRequest("Idempotency-Key must be a canonical UUID")
    return key


def _run_observe_import(gm, request, serializer, kind):
    data = serializer.validated_data
    session_import = "session_ids" in data and "span_ids" not in data and "trace_ids" not in data
    key = None if session_import else _idempotency_key(request)
    org = _request_organization(request)
    workspace = _request_workspace(request)

    if key is not None:
        # Neither admission nor a synchronous fallback can depend on replica lag.
        with force_primary():
            receipt, dataset = _admit_span_import(request, data, kind, key, org, workspace)
            # Admission must be committed before any chunk is submitted or run inline.
            _dispatch_span_chunks(
                receipt.span_ids,
                dataset,
                receipt.column_mapping,
                operation_id=str(receipt.id),
                batch_size=receipt.chunk_size,
                project_id=receipt.project_id,
                org_id=org.id,
                source_context=_row_source_context(serializer, receipt.project_id),
            )
    else:
        dataset, project, span_ids, columns, session_rows = _prepare_observe_import(
            request, data, kind, org, workspace, session_import=session_import
        )
        if session_rows is not None:
            return gm.success_response({
                "dataset_id": str(dataset.id),
                **({"dataset_name": dataset.name} if kind == "new" else {}),
                "status": "completed",
                "rows_created": len(session_rows),
            })
        create_new_cells(
            span_ids,
            dataset,
            columns,
            project_id=project,
            org_id=org.id,
            source_context=_row_source_context(serializer, project),
        )

    if kind == "new":
        return gm.success_response({
            "dataset_id": str(dataset.id),
            "dataset_name": dataset.name,
            "status": "processing",
            "message": "Dataset creation started. Data is being processed in background.",
        })
    return gm.success_response({
        "dataset_id": str(dataset.id),
        "status": "processing",
        "message": "Data is being added to existing dataset in background.",
    })


@transaction.atomic(durable=True)
def _admit_span_import(request, data, kind, key, org, workspace):
    """Serialize first acceptance and replay for one organization, user and key."""
    user = request.user
    lock_scope = f"observe-span-import:{org.pk}:{user.pk}:{key}".encode()
    lock_id = int.from_bytes(hashlib.sha256(lock_scope).digest()[:8], "big", signed=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])

    target = data["new_dataset_name"] if kind == "new" else data["dataset_id"]
    canonical = json.dumps(
        [kind, str(user.pk), str(target), data],
        cls=DjangoJSONEncoder,
        sort_keys=True,
        separators=(",", ":"),
    )
    fingerprint = hashlib.sha256(canonical.encode()).hexdigest()
    scope = {"organization": org, "user": user, "idempotency_key": key}
    receipt = DatasetImportRequest.objects.filter(**scope).first()
    if receipt is not None:
        if fingerprint != receipt.fingerprint:
            raise _ImportKeyConflict("Idempotency-Key was already used for a different request")
        # The key is organization-wide for this user, not a grant to use a
        # dataset or a project from a workspace they cannot access here.
        dataset = _require_import_dataset(receipt.dataset_id, org, workspace)
        _require_import_project(receipt.project_id, org, workspace)
        return receipt, dataset

    dataset, project, span_ids, columns, _ = _prepare_observe_import(
        request, data, kind, org, workspace
    )
    receipt = DatasetImportRequest.objects.create(
        **scope,
        workspace=workspace,
        dataset=dataset,
        kind=kind,
        fingerprint=fingerprint,
        span_ids=[str(span_id) for span_id in span_ids],
        chunk_size=CHUNK_SIZE,
        project_id=project,
        column_mapping=_serialize_import_column_mapping(columns),
    )
    return receipt, dataset


def _require_import_dataset(dataset_id, org, workspace):
    dataset = Dataset.no_workspace_objects.filter(
        _workspace_scope_q("workspace", workspace, org),
        id=dataset_id,
        organization=org,
        deleted=False,
    ).first()
    if dataset is None:
        raise _ObserveImportBadRequest(get_error_message("DATASET_NOT_FOUND"))
    return dataset


def _require_import_project(project, org, workspace):
    if not Project.no_workspace_objects.filter(
        _workspace_scope_q("workspace", workspace, org),
        id=project,
        organization=org,
    ).exists():
        raise _ObserveImportBadRequest(get_error_message("PROJECT_NOT_FOUND"))


def _prepare_observe_import(request, data, kind, org, workspace, *, session_import=False):
    is_new = kind == "new"
    dataset = None if is_new else _require_import_dataset(data["dataset_id"], org, workspace)
    span_ids, trace_ids = data.get("span_ids"), data.get("trace_ids")
    project = data.get("project")
    select_all = data.get("select_all", False)
    if not project and not select_all:
        project = _project_id_from_selected_ids(trace_ids, span_ids, org, workspace)
    if not project and (is_new or not select_all):
        raise ValueError("Project id cannot be null")
    if is_new or data.get("project"):
        _require_import_project(project, org, workspace)

    session_rows = None
    selected = []
    if session_import:
        session_rows = _session_rows_for_request(request, data)
    elif select_all:
        selected = _span_ids_for_select_all(request, project, trace_ids, span_ids)
    elif trace_ids:
        selected = _root_span_ids_for_trace_ids(request, trace_ids, project_id=project)
    elif span_ids:
        selected = _span_ids_for_span_ids(request, span_ids, project_id=project)
    else:
        raise ValueError("No trace or span ids provided")

    if session_rows is None and not selected:
        raise ValueError("No accessible observation spans selected")
    if is_new:
        mapping = data["mapping_config"]
        validate_import_mapping(mapping, session_fields=session_import)
        if session_rows is not None:
            with transaction.atomic():
                dataset = create_new_dataset(data["new_dataset_name"], org, workspace, str(request.user.id))
                columns = create_new_columns(dataset, mapping)
                create_new_session_cells(session_rows, dataset, columns)
        else:
            dataset = create_new_dataset(data["new_dataset_name"], org, workspace, str(request.user.id))
            columns = create_new_columns(dataset, mapping)
    else:
        columns = _existing_import_columns(dataset, data, session_fields=session_import)
        if session_rows is not None:
            create_new_session_cells(session_rows, dataset, columns)
    return dataset, project, selected, columns, session_rows


def _existing_import_columns(dataset, data, *, session_fields):
    mapping = data.get("mapping_config") or []
    new_mapping = data.get("new_mapping_config") or []
    if not mapping and not new_mapping:
        raise ValueError("No column mapping provided")
    validate_import_mapping(mapping, new_columns=False, session_fields=session_fields)
    validate_import_mapping(new_mapping, session_fields=session_fields)
    names = [item.get("col_name") for item in mapping + new_mapping]
    if len(names) != len(set(names)):
        raise ValueError("Column names must be unique")

    columns_to_fields = []
    for item in mapping:
        name = item.get("col_name")
        try:
            column = Column.objects.get(name=name, dataset=dataset, deleted=False)
        except Column.DoesNotExist as exc:
            raise ValueError(f"Column with name {name} does not exist.") from exc
        columns_to_fields.append({"column": column, "span_field": item.get("span_field") or name})
    if new_mapping:
        columns_to_fields.extend(create_new_columns(dataset, new_mapping))

    mapped = {item["column"].name for item in columns_to_fields}
    columns_to_fields.extend(
        {"column": column, "span_field": None}
        for column in Column.no_workspace_objects.filter(dataset=dataset, deleted=False)
        if column.name not in mapped
    )
    return columns_to_fields


# Public validation messages from the selection, mapping and receipt checks.
# In particular, a ValueError raised by a database reader is *not* public.
_BULK_VALIDATION_MESSAGES = frozenset({
    "Project unavailable in this workspace", "Dataset unavailable in this workspace",
    "One or more selected traces are unavailable in this project",
    "One or more selected spans are unavailable in this project",
    "Select between 1 and 200 spans for a bulk import", "Invalid span ID",
    "Selected span IDs are ambiguous across traces", "Provide unique column mappings",
    "Column unavailable in this dataset", "Column names must be unique",
    "A nonempty column name of at most 255 characters is required",
    "Unsupported column data type", "Invalid source field", get_error_message("DATASET_EXIST_IN_ORG"),
})


def _bulk_dataset_response(gm, request, serializer):
    try:
        return gm.success_response(_add_bulk_dataset(request, serializer))
    except (DatasetLimitReached, DatasetLimitCheckFailed):
        raise  # Preserve the create endpoint's quota responses.
    except Exception as exc:
        if isinstance(exc, ValueError) and len(exc.args) == 1:
            message = exc.args[0]
            if isinstance(message, str) and message in _BULK_VALIDATION_MESSAGES:
                return gm.bad_request(message)
        error_id = str(uuid.uuid4())
        logger.error("observe_bulk_import_failed", error_type=type(exc).__name__, error_id=error_id)
        return gm.internal_server_error_response(f"Dataset import failed. Reference: {error_id}")


def _bulk_creation_key(request, data, org, workspace):
    """Serialize concurrent requests for one destination name, not the whole tenant."""
    scope = [str(org.pk), str(workspace.pk), data["new_dataset_name"]]
    name_bytes = json.dumps(["observe-bulk-create", *scope]).encode()
    lock_id = int.from_bytes(hashlib.sha256(name_bytes).digest()[:8], "big", signed=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])
    canonical = json.dumps([scope, str(request.user.pk), data], sort_keys=True, cls=DjangoJSONEncoder)
    return hashlib.sha256(canonical.encode()).hexdigest()


@transaction.atomic
def _add_bulk_dataset(request, serializer):
    """Opt-in bounded path; legacy asynchronous and whole-session paths stay intact."""
    from tracer.services.dataset_bulk import import_spans_bulk

    data = serializer.validated_data
    org = _request_organization(request)
    workspace = _request_workspace(request)
    project = data["project"]
    if not Project.no_workspace_objects.filter(
        _workspace_scope_q("workspace", workspace, org),
        id=project, organization=org,
    ).exists():
        raise ValueError("Project unavailable in this workspace")
    is_new = "dataset_id" not in data
    if is_new:
        creation_key = _bulk_creation_key(request, data, org, workspace)
        candidates = Dataset.no_workspace_objects.filter(
            organization=org, workspace=workspace, user=request.user, deleted=False,
            name=data["new_dataset_name"], dataset_config__observe_bulk_creation__key=creation_key,
        ).values_list("id", "dataset_config")
        for candidate_id, config in candidates:
            receipt = config["observe_bulk_creation"]["result"]
            # A copied dataset can inherit configuration, not the creation receipt.
            if receipt["dataset_id"] == str(candidate_id):
                return receipt

    # Resolve the complete explicit selection before creating even a dataset or column.
    if data.get("trace_ids"):
        span_ids = _root_span_ids_for_trace_ids(request, data["trace_ids"], project_id=project)
    else:
        _span_ids_for_span_ids(request, data["span_ids"], project_id=project)
        span_ids = data["span_ids"]
    if not 1 <= len(span_ids) <= 200:
        raise ValueError("Select between 1 and 200 spans for a bulk import")

    mappings = data.get("mapping_config") or []
    new_mappings = data.get("new_mapping_config") or []
    validate_import_mapping(mappings, new_columns=is_new)
    validate_import_mapping(new_mappings)
    names = [item.get("col_name") for item in mappings + new_mappings]
    if not names or len(names) != len(set(names)):
        raise ValueError("Provide unique column mappings")
    if is_new:
        dataset = create_new_dataset(data["new_dataset_name"], org, workspace, str(request.user.id))
        columns_to_fields = create_new_columns(dataset, mappings)
    else:
        dataset = Dataset.no_workspace_objects.select_for_update(of=("self",)).filter(
            _workspace_scope_q("workspace", workspace, org),
            id=data["dataset_id"], organization=org, deleted=False,
        ).first()
        if dataset is None:
            raise ValueError("Dataset unavailable in this workspace")
        existing = {column.name: column for column in Column.no_workspace_objects.filter(dataset=dataset, deleted=False)}
        if any(item["col_name"] not in existing for item in mappings):
            raise ValueError("Column unavailable in this dataset")
        # A retried request may name columns created by its first successful call.
        missing = [item for item in new_mappings if item["col_name"] not in existing]
        for item in create_new_columns(dataset, missing) if missing else []:
            existing[item["column"].name] = item["column"]
        columns_to_fields = [
            {"column": existing[item["col_name"]], "span_field": item.get("span_field") or item["col_name"]}
            for item in mappings + new_mappings
        ]
        columns_to_fields.extend(
            {"column": column, "span_field": None}
            for name, column in existing.items() if name not in names
        )
    result = import_spans_bulk(
        dataset_id=dataset.id, project_id=project, organization=org, workspace=workspace,
        span_ids=span_ids,
        column_span_mapping=[{
            "column_id": str(item["column"].id),
            "column_name": item["column"].name,
            "span_field": item["span_field"],
        } for item in columns_to_fields],
        source_context=_row_source_context(serializer, project),
    )
    response = {"dataset_id": str(dataset.id), "dataset_name": dataset.name, "status": "completed", **result}
    if is_new:
        dataset.dataset_config = {
            **(dataset.dataset_config or {}),
            "observe_bulk_creation": {"key": creation_key, "result": response},
        }
        dataset.save(update_fields=["dataset_config"])
    return response


def _row_source_context(serializer, project):
    """The row source context (v1) an import's worker records, or None.

    The request names only the kind; each row's trace, span and session come
    from its own span in the worker. Without ``source_kind`` nothing is
    recorded, exactly as before, and nothing is recorded while row sources are
    turned off (the span export then leaves out each span's session, so a
    session would be recorded as missing). The context never changes which
    rows import.
    """

    source_kind = serializer.validated_data.get("source_kind")
    if source_kind is None or not row_source_enabled():
        return None
    return {
        "v": SOURCE_CONTEXT_VERSION,
        "kind": source_kind,
        "project_id": str(project),
    }


def _session_ids_for_select_all(request, project_id, filters, excluded_ids):
    """Use the Sessions list's filter semantics and cursor, not span filters."""
    from tracer.views.trace_session import TraceSessionView

    selected = []
    seen = set()
    seen_cursors = set()
    body = {
        "project_id": str(project_id),
        "filters": filters,
        "page_size": 500,
        "cursor_mode": True,
        "allow_sampled": False,
    }
    pages = 0
    while True:
        pages += 1
        _check_session_export_limit(pages, SESSION_EXPORT_MAX_PAGES, "selection pages")
        # Keep the authenticated tenant/workspace context; validate only the
        # list request, not the enclosing dataset mapping payload.
        selection_request = copy(request)
        selection_request._full_data = body.copy()
        view = TraceSessionView(request=selection_request, kwargs={}, action="list_sessions")
        response = view.list_sessions(selection_request)
        if response.status_code != 200:
            raise ValueError("Unable to resolve the session selection with these filters.")
        result = response.data.get("result", {})
        metadata = result.get("metadata", {})
        if metadata.get("query_complete") is False:
            raise ValueError("Session selection is incomplete; no rows were added.")
        for row in result.get("table", []):
            session_id = str(row["session_id"])
            if session_id not in excluded_ids and session_id not in seen:
                seen.add(session_id)
                selected.append(session_id)
                _check_session_export_limit(
                    len(selected), SESSION_EXPORT_MAX_SESSIONS, "sessions"
                )
        if not metadata.get("has_more"):
            return selected
        cursor = metadata.get("next_cursor")
        if not cursor or cursor in seen_cursors:
            raise ValueError("Session selection could not be completed; no rows were added.")
        seen_cursors.add(cursor)
        body["cursor"] = cursor


def _session_rows_for_request(request, data):
    """Preflight the entire selection before hydration or any dataset mutation."""
    from tracer.services.clickhouse.v2.end_user_dict_reader import resolve_user_ids
    from tracer.services.clickhouse.v2.trace_session_dict_reader import (
        resolve_session_fields,
    )

    project_id = str(data["project"])
    org_id = str(_request_organization(request).id)
    session_ids = list(dict.fromkeys(str(sid) for sid in data["session_ids"]))
    if data.get("select_all"):
        session_ids = _session_ids_for_select_all(
            request, project_id, data.get("session_filters", []), set(session_ids)
        )
    else:
        _check_session_export_limit(len(session_ids), SESSION_EXPORT_MAX_SESSIONS, "sessions")
    if not session_ids:
        raise ValueError("No sessions selected.")
    mappings = (data.get("mapping_config") or []) + (data.get("new_mapping_config") or [])
    mapped_fields = [mapping.get("span_field") or mapping.get("col_name") for mapping in mappings]
    include_turns = "turns" in mapped_fields

    rows = []
    grouped = {sid: [] for sid in session_ids}
    turn_count = raw_bytes = hydrated_bytes = serialized_bytes = 0
    with get_reader() as reader:
        for start in range(0, len(session_ids), CH_EXPORT_READ_BATCH_SIZE):
            batch = session_ids[start : start + CH_EXPORT_READ_BATCH_SIZE]
            try:
                roots = reader.session_export_roots(
                    batch, project_id=project_id,
                    max_turns=SESSION_EXPORT_MAX_TURNS - turn_count,
                    max_payload_bytes=SESSION_EXPORT_MAX_BYTES - raw_bytes,
                    include_turns=include_turns,
                )
            except ValueError as exc:
                # The reader receives the remaining budget; report the request's
                # configured totals, not a confusing per-batch remainder.
                raise ValueError(
                    f"Session export limits: {SESSION_EXPORT_MAX_TURNS} turns, "
                    f"{SESSION_EXPORT_MAX_BYTES} payload bytes; use narrower filters."
                ) from exc
            turn_count += len(roots)
            raw_bytes += sum(root.payload_bytes for root in roots) if include_turns else 0
            _check_session_export_limit(turn_count, SESSION_EXPORT_MAX_TURNS, "turns")
            _check_session_export_limit(raw_bytes, SESSION_EXPORT_MAX_BYTES, "payload bytes")
            for root in roots:
                sid = str(root.trace_session_id)
                if str(root.project_id) == project_id and sid in batch:
                    grouped[sid].append(root)
        if any(not roots for roots in grouped.values()):
            raise ValueError("One or more sessions were not found in this project.")

        for start in range(0, len(session_ids), CH_EXPORT_READ_BATCH_SIZE):
            batch = session_ids[start : start + CH_EXPORT_READ_BATCH_SIZE]
            user_ids = {
                str(root.end_user_id) for sid in batch for root in grouped[sid] if root.end_user_id
            }
            labels = resolve_user_ids(user_ids) if "user_id" in mapped_fields else {}
            aggregates = (
                reader.aggregate_by_session_ids(batch, project_id=project_id)
                if "metrics" in mapped_fields else {}
            )
            # The session_id a row carries is the session.id the trace sent;
            # only a session stored without one keeps its own id.
            sent_ids = (
                {
                    sid: record.get("external_session_id")
                    for sid, record in resolve_session_fields(
                        batch, project_id=project_id, include_overlay=False
                    ).items()
                }
                if "session_id" in mapped_fields else {}
            )
            for sid in batch:
                roots = sorted(
                    grouped[sid], key=lambda root: (root.start_time, str(root.trace_id), str(root.id))
                )
                internal_user_id = next(
                    (str(root.end_user_id) for root in roots if root.end_user_id), None
                )
                values = {
                    "session_id": str(sent_ids.get(sid) or sid),
                    "user_id": labels.get(internal_user_id),
                    "metrics": aggregates.get(sid, {}),
                    "turns": [],
                }
                if include_turns:
                    for offset in range(0, len(roots), CH_EXPORT_READ_BATCH_SIZE):
                        root_ids = [str(root.id) for root in roots[offset : offset + CH_EXPORT_READ_BATCH_SIZE]]
                        try:
                            exported = reader.export_fields_by_ids(
                                root_ids, {"input", "output"},
                                project_id=project_id, org_id=org_id,
                                max_payload_bytes=SESSION_EXPORT_MAX_BYTES - hydrated_bytes,
                            )
                        except ValueError as exc:
                            raise ValueError(
                                f"Session export limit: {SESSION_EXPORT_MAX_BYTES} payload bytes; "
                                "use narrower filters."
                            ) from exc
                        hydrated_bytes += sum(
                            len((span.get(field) or "").encode("utf-8"))
                            for span in exported.values() for field in ("input", "output")
                        )
                        _check_session_export_limit(
                            hydrated_bytes, SESSION_EXPORT_MAX_BYTES, "payload bytes"
                        )
                        if any(root_id not in exported for root_id in root_ids):
                            raise ValueError("Session turns are unavailable; no rows were added.")
                        for root_id in root_ids:
                            # Offloaded media lands in the turns as data URIs;
                            # the serialized-bytes cap below counts them.
                            span = resolve_media(exported[root_id], project_id)
                            values["turns"].append({
                                "input": _export_span_field_value(span, "input"),
                                "output": _export_span_field_value(span, "output"),
                            })
                # Count actual UTF-8 cell bytes too: JSON escaping and duplicate
                # column mappings can be larger than the stored input/output.
                serialized_bytes += sum(
                    len((_serialize_cell_value(values.get(field)) or "").encode("utf-8"))
                    for field in mapped_fields
                )
                _check_session_export_limit(serialized_bytes, SESSION_EXPORT_MAX_BYTES, "payload bytes")
                rows.append(values)
    return rows


@transaction.atomic
def create_new_session_cells(session_rows, dataset, column_mapping):
    """One atomic row per session, using the existing dataset cell encoding."""
    if not column_mapping:
        raise ValueError("No column mapping provided.")
    # Serialize session appends to this dataset and preserve order after gaps.
    Dataset.no_workspace_objects.select_for_update().get(id=dataset.id)
    last_order = Row.objects.filter(dataset=dataset).aggregate(last=Max("order"))["last"]
    first_order = 0 if last_order is None else last_order + 1
    data_size = 0
    for start in range(0, len(session_rows), CHUNK_SIZE):
        batch = session_rows[start : start + CHUNK_SIZE]
        rows = Row.objects.bulk_create([
            Row(id=uuid.uuid4(), dataset=dataset, order=first_order + start + index)
            for index in range(len(batch))
        ], batch_size=CHUNK_SIZE)
        cells = []
        for row, values in zip(rows, batch):
            for mapping in column_mapping:
                cells.append(Cell(
                    id=uuid.uuid4(), dataset=dataset, row=row, column=mapping["column"],
                    value=_serialize_cell_value(values.get(mapping["span_field"])),
                ))
        Cell.objects.bulk_create(cells, batch_size=1000)
        data_size += sum(len((cell.value or "").encode()) for cell in cells)

    def emit_storage_usage():
        # Same storage event as span exports; emit only after rows commit.
        try:
            from ee.usage.schemas.events import UsageEvent
            from ee.usage.services.emitter import emit

            emit(UsageEvent(
                org_id=str(dataset.organization_id),
                event_type="dataset_row_from_spans",
                amount=data_size,
                properties={
                    "source": "dataset_from_sessions",
                    "source_id": str(dataset.id),
                    "rows_created": len(session_rows),
                },
            ))
        except Exception:
            logger.debug("emit_dataset_storage_event_failed", dataset_id=str(dataset.id))

    transaction.on_commit(emit_storage_usage)


def _request_organization(request):
    return getattr(request, "organization", None) or request.user.organization


def _request_workspace(request):
    return getattr(request, "workspace", None)


def _workspace_scope_q(field_name, workspace, organization):
    if not workspace:
        from tfc.utils.workspace_scope import empty_workspace_filter

        return empty_workspace_filter()

    if getattr(workspace, "is_default", False):
        return (
            Q(**{field_name: workspace})
            | Q(
                **{
                    f"{field_name}__is_default": True,
                    f"{field_name}__organization": organization,
                }
            )
            | Q(**{f"{field_name}__isnull": True})
        )

    return Q(**{field_name: workspace})


def _project_id_from_selected_ids(trace_ids, span_ids, organization, workspace):
    if trace_ids:
        with get_reader() as reader:
            spans = reader.roots_by_trace_ids(
                [str(trace_id) for trace_id in trace_ids],
                org_id=str(organization.id),
            )
        return _first_allowed_project_id(
            [span.project_id for span in spans], organization, workspace
        )

    if span_ids:
        with get_reader() as reader:
            spans = reader.list_by_ids(
                [str(span_id) for span_id in span_ids],
                org_id=str(organization.id),
            )
        return _first_allowed_project_id(
            [span.project_id for span in spans], organization, workspace
        )

    return None


def _first_allowed_project_id(project_ids, organization, workspace):
    ids = [str(project_id) for project_id in project_ids if project_id]
    if not ids:
        return None
    return (
        Project.no_workspace_objects.filter(
            _workspace_scope_q("workspace", workspace, organization),
            id__in=ids,
            organization=organization,
        )
        .values_list("id", flat=True)
        .first()
    )


def _allowed_project_id_strings(project_ids, organization, workspace):
    ids = [str(project_id) for project_id in project_ids if project_id]
    if not ids:
        return set()
    return {
        str(project_id)
        for project_id in Project.no_workspace_objects.filter(
            _workspace_scope_q("workspace", workspace, organization),
            id__in=ids,
            organization=organization,
        ).values_list("id", flat=True)
    }


def _root_span_ids_for_trace_ids(request, trace_ids, project_id=None):
    trace_id_list = [str(trace_id) for trace_id in trace_ids or []]
    if not trace_id_list:
        return []

    org = _request_organization(request)
    workspace = _request_workspace(request)
    with get_reader() as reader:
        ch_spans = reader.roots_by_trace_ids(
            trace_id_list,
            project_id=str(project_id) if project_id else None,
            org_id=None if project_id else str(org.id),
        )

    if not project_id:
        allowed_project_ids = _allowed_project_id_strings(
            [span.project_id for span in ch_spans], org, workspace
        )
        ch_spans = [
            span for span in ch_spans if str(span.project_id) in allowed_project_ids
        ]

    if {str(span.trace_id) for span in ch_spans} != set(trace_id_list):
        raise ValueError("One or more selected traces are unavailable in this project")
    return list(dict.fromkeys(str(span.id) for span in ch_spans))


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
        )

    if not project_id:
        allowed_project_ids = _allowed_project_id_strings(
            [span.project_id for span in ch_spans], org, workspace
        )
        ch_spans = [
            span for span in ch_spans if str(span.project_id) in allowed_project_ids
        ]

    ch_span_ids = {str(span.id) for span in ch_spans}
    if ch_span_ids != set(span_id_list):
        raise ValueError("One or more selected spans are unavailable in this project")
    return list(dict.fromkeys(span_id_list))


def _span_ids_for_select_all(request, project_id, trace_ids, span_ids, filters=None):
    if not project_id:
        return []

    if filters is not None:
        return _span_ids_for_filtered_select_all(
            request, project_id, filters, trace_ids, span_ids
        )

    # Legacy payload without ``filters``: every live row in the project minus
    # the exclusions. The grid always sends its filters now, because this path
    # ignores the time window and filters the user's count was taken under.
    org = _request_organization(request)
    with get_reader() as reader:
        if trace_ids is not None:
            ch_span_ids = reader.root_ids_by_project(
                str(project_id),
                org_id=str(org.id),
                exclude_trace_ids=[str(trace_id) for trace_id in trace_ids],
            )
        elif span_ids is not None:
            ch_span_ids = reader.ids_by_project(
                str(project_id),
                org_id=str(org.id),
                exclude_ids=[str(span_id) for span_id in span_ids],
            )
        else:
            ch_span_ids = []

    return ch_span_ids


def _span_ids_for_filtered_select_all(
    request, project_id, filters, trace_ids, span_ids
):
    """Resolve a grid select-all to exactly the rows the grid counted.

    ``filters`` is the grid's own list filter payload (time window included);
    ``trace_ids`` / ``span_ids`` carry the rows deselected under select-all.
    Trace selections resolve to one root span per trace, so a trace becomes
    one dataset row. Every page shares one request wall; an empty result is
    refused here, before the caller creates a dataset.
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

    selected_ids: list[str] = []
    seen: set[str] = set()
    cursor = None
    # A page that ends on a read-budget checkpoint returns fewer ids than the
    # page size. Running out of pages is only "too large" when none did.
    every_page_full = True
    deadline = ReadDeadline.start(_FILTERED_SELECT_ALL_WALL_MS)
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
                deadline=deadline,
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
        span_id_list = _first_root_span_id_per_trace(selected_ids, project_id)
    else:
        span_id_list = selected_ids
    if not span_id_list:
        raise ValueError("No rows match the selection.")
    return span_id_list


def _first_root_span_id_per_trace(trace_ids, project_id):
    """Return one root span id per trace, in ``trace_ids`` order.

    A trace with several parentless spans still yields a single row; the
    earliest root wins (``roots_by_trace_ids`` orders by start_time, id).
    """
    root_by_trace: dict[str, str] = {}
    with get_reader() as reader:
        for start in range(0, len(trace_ids), _ROOT_SPAN_LOOKUP_CHUNK_SIZE):
            chunk = trace_ids[start : start + _ROOT_SPAN_LOOKUP_CHUNK_SIZE]
            for span in reader.roots_by_trace_ids(chunk, project_id=str(project_id)):
                root_by_trace.setdefault(str(span.trace_id), str(span.id))
    return [
        root_by_trace[trace_id] for trace_id in trace_ids if trace_id in root_by_trace
    ]


def create_new_dataset(new_dataset_name, organization, workspace, user_id):
    if Dataset.no_workspace_objects.filter(
        _workspace_scope_q("workspace", workspace, organization),
        name=new_dataset_name,
        organization=organization,
        deleted=False,
    ).exists():
        raise ValueError(get_error_message("DATASET_EXIST_IN_ORG"))

    if check_if_dataset_creation_is_allowed is not None:
        # Observe creations are never SDK uploads, so the limit binds them.
        check = check_if_dataset_creation_is_allowed(organization)
        if check.outcome == DatasetLimitOutcome.UNVERIFIED:
            raise DatasetLimitCheckFailed
        if check.outcome == DatasetLimitOutcome.LIMIT_REACHED:
            raise DatasetLimitReached(check.limit)

    return Dataset.no_workspace_objects.create(
        id=uuid.uuid4(),
        name=new_dataset_name,
        organization=organization,
        workspace=workspace,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        source=DatasetSourceChoices.OBSERVE.value,
        user_id=user_id,
    )


def create_new_columns(dataset, mapping_config):
    if not isinstance(mapping_config, list):
        raise ValueError("Mapping config must be a list")

    columns_to_create = []
    column_order = []
    column_config = {}
    new_columns = []
    column_span_mapping = []
    column_span_mapping_dict = {}

    for obj in mapping_config:
        new_col_name = obj.get("col_name")
        span_col_name = obj.get("span_field") or new_col_name
        new_col_data_type = obj.get("data_type")

        try:
            column = Column.objects.get(
                name=new_col_name, dataset=dataset, deleted=False
            )
            column_span_mapping.append({"column": column, "span_field": span_col_name})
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
            column_span_mapping_dict[new_col_name] = span_col_name

    if len(columns_to_create) > 0:
        new_columns = Column.objects.bulk_create(columns_to_create)

    for column in new_columns:
        column_span_mapping.append(
            {
                "column": column,
                "span_field": column_span_mapping_dict.get(column.name, None),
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
    import_chunk,
    project_id=None,
    org_id=None,
    source_context=None,
):
    """Submit task via Temporal, fall back to synchronous execution."""
    from tracer.tasks.dataset import DATASET_IMPORT_CHUNK_KEY

    # Older workers accept six arguments and only read the known keys of
    # each column mapping. Copy the first mapping so chunks do not overwrite
    # one another's identity, and keep source_context in its original shape.
    if import_chunk is not None and column_span_mapping_data:
        first, *rest = column_span_mapping_data
        column_span_mapping_data = [
            {**first, DATASET_IMPORT_CHUNK_KEY: import_chunk},
            *rest,
        ]
    args = (
        batch,
        dataset_id,
        column_span_mapping_data,
        project_id,
        org_id,
        source_context,
    )
    try:
        process_spans_chunk_task.delay(*args)
    except Exception:
        logger.warning(
            "temporal_submit_failed_running_sync",
            dataset_id=dataset_id,
            batch_size=len(batch),
        )
        # The queue may have accepted the chunk even though submission raised.
        process_spans_chunk_task(*args)


def create_new_cells(
    span_ids,
    dataset,
    column_span_mapping,
    *,
    project_id=None,
    org_id=None,
    source_context=None,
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
    """
    span_ids_list = [str(sid) for sid in span_ids or []]
    if len(span_ids_list) == 0:
        raise ValueError("No observation spans provided")

    if len(column_span_mapping) == 0:
        raise ValueError("No column span mapping provided")

    # Without a request key, imports of identical spans remain independent.
    _dispatch_span_chunks(
        span_ids_list,
        dataset,
        _serialize_import_column_mapping(column_span_mapping),
        operation_id=str(uuid.uuid4()),
        batch_size=CHUNK_SIZE,
        project_id=project_id,
        org_id=org_id,
        source_context=source_context,
    )


def _serialize_import_column_mapping(column_span_mapping):
    return [
        {
            "column_id": str(item["column"].id),
            "column_name": item["column"].name,
            "span_field": item["span_field"],
        }
        for item in column_span_mapping
    ]


def _dispatch_span_chunks(
    span_ids_list,
    dataset,
    column_span_mapping_data,
    *,
    operation_id,
    batch_size,
    project_id,
    org_id,
    source_context,
):
    total_batches = (len(span_ids_list) + batch_size - 1) // batch_size
    for chunk_index, start in enumerate(range(0, len(span_ids_list), batch_size)):
        _submit_or_run_sync(
            span_ids_list[start : start + batch_size],
            str(dataset.id),
            column_span_mapping_data,
            import_chunk=(operation_id, chunk_index),
            project_id=project_id,
            org_id=org_id,
            source_context=source_context,
        )

    logger.info(
        f"dataset_creation_tasks_submitted: dataset_id={dataset.id}, "
        f"total_spans={len(span_ids_list)}, total_batches={total_batches}, "
        f"batch_size={batch_size}"
    )

    # Returns nothing - tasks run independently in background
