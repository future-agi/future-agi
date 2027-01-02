# Removed ThreadPoolExecutor import to avoid gevent conflicts
import json
import os
import re
import tempfile
import traceback
import uuid
from io import BytesIO
from typing import Any

import pandas as pd
import structlog
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import close_old_connections, transaction
from django.db.models import Count, Q
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.generics import CreateAPIView
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from analytics.utils import (
    MixpanelEvents,
    MixpanelTypes,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from evaluations.usage_step import (
    activity_event_id,
    scheduled_activity,
    single_run_event_id,
)
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
    determine_data_type,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    CreateDatasetFromLocalFileRequestSerializer,
)
from model_hub.serializers.develop_dataset_contracts import (
    DatasetCreationProgressResponseSerializer,
    LocalFileDatasetCreateStartedResponseSerializer,
)
from model_hub.services.dataset_job_writes import save_from_job
from model_hub.services.file_import_state import (
    ACTIVE_FILE_IMPORT_STATUSES,
    IMPORT_DISPATCH_ERROR_MESSAGE,
    IMPORT_INTERRUPTED_ERROR_MESSAGE,
    mark_file_import_failed,
    purge_incomplete_import_data,
    record_file_import_workflow_id,
    refresh_file_import_status,
)
from model_hub.services.file_media_dispatch import (
    MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY,
    MEDIA_BATCH_COUNT_KEY,
    MEDIA_BATCH_WORKFLOW_IDS_KEY,
    MEDIA_DISPATCHED_CELL_IDS_KEY,
    MEDIA_DISPATCHED_CELL_IDS_TRUNCATED_KEY,
    MEDIA_EXPIRE_FRESHNESS_GRACE,
    MEDIA_FAILURE_MESSAGE,
    _is_read_only_transaction,
    dispatch_import_media,
    refresh_media_dispatch,
)
from model_hub.services.file_media_dispatch import (
    _aware as _media_aware,
)
from model_hub.services.file_media_dispatch import (
    _parse_iso_dt as _media_parse_iso_dt,
)
from model_hub.services.row_activity_writes import file_import_activity
from model_hub.utils.file_reader import FileProcessor
from model_hub.utils.workspace_scope import request_organization
from model_hub.validators import dataset_validators
from model_hub.views.utils.dataset_limit import (
    dataset_add_refusal,
    dataset_row_add_refusal,
)
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.routers import force_primary
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.temporal import temporal_activity
from tfc.temporal.drop_in.marks_failed import MarksFailedTaskWorkflow, failure_marker
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import DatasetLimitCheckFailedErrorSerializer
from tfc.utils.base_viewset import no_workspace_q
from tfc.utils.drf_hardening import SafeJSONParser as JSONParser
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.storage import (
    upload_audio_to_s3_duration,
    upload_document_to_s3,
    upload_image_to_s3,
)
from tfc.utils.storage_client import (
    ensure_bucket,
    extract_object_key,
    get_storage_client,
)

try:
    from ee.usage.utils.usage_entries import (
        ROW_LIMIT_REACHED_MESSAGE,
        log_and_deduct_cost_for_resource_request,
    )
except ImportError:
    ROW_LIMIT_REACHED_MESSAGE = None
    log_and_deduct_cost_for_resource_request = None

logger = structlog.get_logger(__name__)


def _request_organization(request):
    return request_organization(request)


def _request_workspace_filter(request, field_name="workspace"):
    workspace = getattr(request, "workspace", None)
    if not workspace:
        # Every workspace for an organization Admin or Owner, else none.
        return no_workspace_q(request)

    if getattr(workspace, "is_default", False):
        return (
            Q(**{field_name: workspace})
            | Q(
                **{
                    f"{field_name}__is_default": True,
                    f"{field_name}__organization_id": workspace.organization_id,
                }
            )
            | Q(**{f"{field_name}__isnull": True})
        )

    return Q(**{field_name: workspace})


def _request_dataset_queryset(request):
    organization = _request_organization(request)
    if organization is None:
        return Dataset.objects.none()
    return Dataset.objects.filter(
        _request_workspace_filter(request),
        organization=organization,
        deleted=False,
    )


_JSON_CONTAINER_DATA_TYPES = frozenset(
    {
        DataTypeChoices.JSON.value,
        DataTypeChoices.ARRAY.value,
    }
)


def normalize_cell_value(value, *, data_type=None):
    """
    Normalize a cell value by converting empty strings, NaN, and None to None.
    Handles pandas Series/arrays and regular values safely. For JSON and ARRAY
    columns, preserves native dict/list containers as strict JSON text.

    Args:
        value: The value to normalize (can be pandas Series, string, number, etc.)
        data_type: Optional target column DataTypeChoices value.

    Returns:
        Normalized value (None for empty/null values, strict JSON for native
        containers in JSON/ARRAY columns, str(value) otherwise)
    """
    if data_type in _JSON_CONTAINER_DATA_TYPES and isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    try:
        # Check for NaN/None values first (works for pandas Series and regular values)
        if pd.isna(value):
            return None
        # Check for empty strings (after stripping)
        if isinstance(value, str) and value.strip() == "":
            return None
        # Convert to string for non-empty values
        return str(value)
    except (ValueError, TypeError):
        # If pd.isna fails (e.g., for certain pandas Series), try alternative approach
        if value is None or (hasattr(value, "__len__") and len(value) == 0):
            return None
        if isinstance(value, str) and value.strip() == "":
            return None
        # Convert to string for non-empty values
        return str(value)


# What a stored dataset file's name keeps of the uploaded one.
_KEY_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


def dataset_file_key(organization_id, file_name: str) -> str:
    """The key an uploaded dataset file is stored under:
    ``datasets/<organization>/<uuid>/<name>``. The name is the uploaded one
    with each character other than an ASCII letter, a digit, ``.``, ``-`` or
    ``_`` written as ``_``, so the stored URL gives the same key back
    (``tfc.utils.storage_client.extract_object_key`` reads no ``?``, ``%``
    or backslash). The uploaded name itself is kept on the dataset."""
    name: str = _KEY_NAME_UNSAFE.sub("_", str(file_name or ""))
    if not name.strip("."):
        name = "file"
    return f"datasets/{organization_id}/{uuid.uuid4()}/{name}"


def upload_file_to_minio(file_obj, object_key, org_id=None):
    """Upload file to Minio and return the URL"""
    try:
        from tfc.utils.storage_client import get_object_url

        bucket_name = UPLOAD_BUCKET_NAME
        minio_client = get_storage_client()
        # Build the URL first: a misconfigured MINIO_URL then fails the upload
        # before an object is written that nothing would reference.
        url = get_object_url(bucket_name, object_key)
        ensure_bucket(minio_client, bucket_name)

        # Reset file pointer to beginning
        file_obj.seek(0)
        file_content = file_obj.read()

        # Upload the file
        minio_client.put_object(
            bucket_name=bucket_name,
            object_name=object_key,
            data=BytesIO(file_content),
            length=len(file_content),
            content_type="application/octet-stream",
        )

        if org_id:
            try:
                try:
                    from ee.usage.schemas.event_types import BillingEventType
                except ImportError:
                    BillingEventType = None
                try:
                    from ee.usage.schemas.events import UsageEvent
                except ImportError:
                    UsageEvent = None
                try:
                    from ee.usage.services.emitter import emit
                except ImportError:
                    emit = None

                if (
                    emit is not None
                    and UsageEvent is not None
                    and BillingEventType is not None
                ):
                    emit(
                        UsageEvent(
                            event_id=single_run_event_id(),
                            org_id=str(org_id),
                            event_type=BillingEventType.OBSERVE_ADD,
                            amount=len(file_content),
                            properties={"source": "dataset_file"},
                        )
                    )
            except (ImportError, TypeError):
                pass

        return url
    except Exception as e:
        logger.error(f"Error uploading file to Minio: {str(e)}")
        raise


def queued_import_key(
    file_url: str, original_filename: str | None, bucket_name: str
) -> str | None:
    """The key of a dataset file an earlier release stored under its uploaded
    name as it was (``datasets/<organization>/<uuid>/<name>``) and queued for
    import by that URL, when the name holds a literal ``?`` or ``%`` (such as
    ``%2E`` or ``%2f``): ``extract_object_key`` rejects raw query markers and
    encoded dot/separator sequences.

    Only literal ``?`` and ``%`` inside the leaf filename are accounted for.
    The same URL with ``%`` written ``%25`` and ``?`` written ``%3F`` in the
    leaf name must give a key under the rules every stored URL is read with
    (``extract_object_key``: our storage, the bucket, no user name, no query,
    no encoded separator or dot segment in the folder path), in that layout and
    ending in the encoded name. The key is then the stored one, with the leaf
    name restored. None otherwise."""
    name: str = str(original_filename or "")
    if (
        ("?" not in name and "%" not in name)
        or "/" in name
        or "\\" in name
        or name in (".", "..")
        or not str(file_url).endswith(f"/{name}")
    ):
        return None
    encoded: str = name.replace("%", "%25").replace("?", "%3F")
    url: str = str(file_url)[: -len(name)] + encoded
    key: str | None = extract_object_key(url, bucket_name)
    if key is None or not key.endswith(f"/{encoded}"):
        return None
    folder: str = key[: -len(encoded)]
    parts: list[str] = folder.split("/")
    if len(parts) != 4 or parts[0] != "datasets" or parts[3] != "":
        return None
    return folder + name


def dataset_file_of_organization(object_key: str, organization_id) -> bool:
    """Whether ``object_key`` is a dataset file uploaded for
    ``organization_id``: exactly ``datasets/<organization>/<folder>/<name>``
    (dataset_file_key) under that organization's id as written. False when
    no organization is given."""
    if not isinstance(organization_id, str | uuid.UUID) or not str(organization_id):
        return False
    parts: list[str] = str(object_key or "").split("/")
    return (
        len(parts) == 4
        and parts[0] == "datasets"
        and parts[1] == str(organization_id)
        and all(parts[2:])
    )


def download_file_from_minio(file_url, original_filename=None, *, organization_id):
    """Download a dataset file of ``organization_id`` from its storage URL to
    a temporary file. The key, read from the URL or from an import an earlier
    release queued (queued_import_key), must be a dataset file of that
    organization (dataset_file_of_organization); nothing is read otherwise."""
    try:
        bucket_name = UPLOAD_BUCKET_NAME
        minio_client = get_storage_client()

        # Extract object key from URL (supports S3, GCS, and local formats). An
        # import queued by an earlier release may name a file with a "?".
        object_key = extract_object_key(file_url, bucket_name) or queued_import_key(
            file_url, original_filename, bucket_name
        )
        if not object_key:
            raise ValueError("Storage URL does not contain an object key")
        if not dataset_file_of_organization(object_key, organization_id):
            raise ValueError("Dataset file is not available to this organization")

        # Preserve file extension from original filename
        file_extension = ""
        if original_filename:
            file_extension = os.path.splitext(original_filename)[1]
        elif object_key:
            # Fallback to extracting from object key
            file_extension = os.path.splitext(object_key)[1]

        # Create temporary file with proper extension
        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=file_extension)
        temp_file.close()  # Close the file handle so minio can write to it

        logger.info(f"Downloading file from Minio: {object_key}")
        logger.info(f"Temporary file path: {temp_file.name}")
        logger.info(f"File extension: {file_extension}")

        minio_client.fget_object(bucket_name, object_key, temp_file.name)

        return temp_file.name
    except Exception as e:
        logger.error(f"Error downloading file from Minio: {str(e)}")
        raise


_MEDIA_COLUMN_TYPES = frozenset(
    {
        DataTypeChoices.IMAGE.value,
        DataTypeChoices.IMAGES.value,
        DataTypeChoices.AUDIO.value,
        DataTypeChoices.DOCUMENT.value,
    }
)


def _media_activity_will_retry(max_retries: int = 3) -> bool:
    """True while Temporal still has retry attempts left for a ``max_retries`` job.

    Matches ``_resolve_retry_policy`` in ``tfc.temporal.drop_in.workflow`` where
    ``max_retries=3`` yields ``maximum_attempts = max_retries + 1 = 4``.
    """
    from temporalio import activity

    if not activity.in_activity():
        return False
    attempt = activity.info().attempt
    max_attempts = max(1, max_retries + 1)
    return attempt < max_attempts


def _finalize_media_columns(dataset_id, column_ids=None):
    """Transition finished media columns out of Running/Uploading per column.

    Locks in canonical ``Dataset -> Column (id)`` order on ``default``.
    """
    now = timezone.now()
    with transaction.atomic(using="default"):
        Dataset.no_workspace_objects.using("default").select_for_update(
            of=("self",), no_key=True
        ).filter(id=dataset_id).first()
        qs = (
            Column.no_workspace_objects.using("default")
            .select_for_update()
            .filter(
                dataset_id=dataset_id,
                data_type__in=_MEDIA_COLUMN_TYPES,
                deleted=False,
            )
            .order_by("id")
        )
        if column_ids is not None:
            qs = qs.filter(id__in=list(column_ids))
        columns = list(qs)
        for col in columns:
            if col.status not in (
                StatusType.RUNNING.value,
                StatusType.UPLOADING.value,
            ):
                continue
            stats = (
                Cell.no_workspace_objects.using("default")
                .filter(
                    dataset_id=dataset_id,
                    column_id=col.id,
                    deleted=False,
                    row__deleted=False,
                )
                .aggregate(
                    running=Count("id", filter=Q(status=CellStatus.RUNNING.value)),
                    passed=Count("id", filter=Q(status=CellStatus.PASS.value)),
                    errored=Count("id", filter=Q(status=CellStatus.ERROR.value)),
                )
            )
            if int(stats["running"] or 0) > 0:
                continue
            passed = int(stats["passed"] or 0)
            errored = int(stats["errored"] or 0)
            if errored == 0:
                target_status = StatusType.COMPLETED.value
            elif passed > 0:
                target_status = StatusType.PARTIAL_COMPLETED.value
            else:
                target_status = StatusType.FAILED.value
            Column.no_workspace_objects.using("default").filter(
                id=col.id,
                status=col.status,
                deleted=False,
            ).update(status=target_status, updated_at=now)


_MAX_RECORDED_DISPATCHED_CELL_IDS = 5000


def _persist_media_batch_tracking(
    dataset_id,
    *,
    coordinator_wf_id: str | None,
    batch_count_delta: int = 0,
    batch_count_floor: int = 0,
    batch_workflow_ids: list[str] | tuple[str, ...] = (),
    dispatched_cell_ids: list[str] | tuple[str, ...] = (),
) -> None:
    """Persist coordinator batch metadata under the ``Dataset`` row lock.

    Called BEFORE ``process_media_batch.delay(...)`` so even a ``.delay()``
    timeout leaves attempted cells protected, and again in ``finally:`` to
    record returned child batch workflow IDs (or explicit ``0`` when no batches
    were attempted).
    """
    with force_primary(), transaction.atomic(using="default"):
        locked_ds = (
            Dataset.no_workspace_objects.using("default")
            .select_for_update(of=("self",), no_key=True)
            .filter(id=dataset_id, deleted=False)
            .first()
        )
        if locked_ds is None:
            return
        cfg = (
            dict(locked_ds.dataset_config)
            if isinstance(locked_ds.dataset_config, dict)
            else {}
        )
        existing_coord = cfg.get(MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY)
        same_coordinator = (
            not coordinator_wf_id
            or not existing_coord
            or existing_coord == coordinator_wf_id
        )
        existing_ids = cfg.get(MEDIA_BATCH_WORKFLOW_IDS_KEY) if same_coordinator else []
        merged_ids = list(existing_ids) if isinstance(existing_ids, list) else []
        for wf_id in batch_workflow_ids:
            if wf_id not in merged_ids:
                merged_ids.append(wf_id)

        raw_prev_count = cfg.get(MEDIA_BATCH_COUNT_KEY) if same_coordinator else None
        prev_count = (
            raw_prev_count
            if isinstance(raw_prev_count, int)
            and not isinstance(raw_prev_count, bool)
            and raw_prev_count >= 0
            else 0
        )
        cfg[MEDIA_BATCH_WORKFLOW_IDS_KEY] = merged_ids
        cfg[MEDIA_BATCH_COUNT_KEY] = max(
            prev_count + max(0, int(batch_count_delta)),
            max(0, int(batch_count_floor)),
            len(merged_ids),
        )
        if coordinator_wf_id:
            cfg[MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY] = coordinator_wf_id

        existing_dispatched = (
            cfg.get(MEDIA_DISPATCHED_CELL_IDS_KEY) if same_coordinator else []
        )
        truncated = bool(
            same_coordinator and cfg.get(MEDIA_DISPATCHED_CELL_IDS_TRUNCATED_KEY)
        )
        merged_dispatched = (
            list(existing_dispatched) if isinstance(existing_dispatched, list) else []
        )
        seen_dispatched = set(merged_dispatched)
        for cid in dispatched_cell_ids:
            if cid not in seen_dispatched:
                if len(merged_dispatched) >= _MAX_RECORDED_DISPATCHED_CELL_IDS:
                    truncated = True
                    break
                seen_dispatched.add(cid)
                merged_dispatched.append(cid)
        cfg[MEDIA_DISPATCHED_CELL_IDS_KEY] = merged_dispatched
        if truncated:
            cfg[MEDIA_DISPATCHED_CELL_IDS_TRUNCATED_KEY] = True
        else:
            cfg.pop(MEDIA_DISPATCHED_CELL_IDS_TRUNCATED_KEY, None)

        locked_ds.dataset_config = cfg
        locked_ds.save(update_fields=["dataset_config"])


def _fail_running_media_cells(
    dataset_id,
    *,
    cell_ids=None,
    exclude_cell_ids=None,
    expected_cell_state: dict[str, tuple[Any, Any]] | None = None,
    coordinator_failure_marker: bool = False,
    reason=MEDIA_FAILURE_MESSAGE,
):
    """Flip still-RUNNING media cells to ERROR and finalize affected columns.

    Locks in canonical ``Dataset -> Column (id) -> Cell (id)`` order on
    ``default`` and enforces freshness/snapshot protection:
    - When ``expected_cell_state`` is provided (in-process batch failure), only
      cells still ``RUNNING`` with identical ``(value, updated_at)`` are updated.
    - Otherwise (out-of-band failure marker), ALWAYS enforces a freshness cutoff:
      ``file_media_dispatch_last_retriggered_at`` / ``file_processing_completed_at``
      from the locked Dataset, falling back to ``now - MEDIA_EXPIRE_FRESHNESS_GRACE``.
    - When ``coordinator_failure_marker=True``, reads batch tracking metadata
      under the ``Dataset`` lock and fails closed (skips bulk-failing) whenever
      ownership or dispatched-cell tracking is missing, mismatched, or truncated.
    """
    now = timezone.now()
    affected_column_ids: set = set()
    with force_primary(), transaction.atomic(using="default"):
        locked_ds = (
            Dataset.no_workspace_objects.using("default")
            .select_for_update(of=("self",), no_key=True)
            .filter(id=dataset_id, deleted=False)
            .first()
        )
        cfg = (
            locked_ds.dataset_config
            if locked_ds is not None and isinstance(locked_ds.dataset_config, dict)
            else {}
        )
        effective_exclude_ids = list(exclude_cell_ids) if exclude_cell_ids else []
        if coordinator_failure_marker:
            if locked_ds is None:
                return
            raw_coord = cfg.get("file_media_dispatch_workflow_id")
            coord_wf_id = (
                raw_coord.strip()
                if isinstance(raw_coord, str) and raw_coord.strip()
                else None
            )
            raw_batch_coord = cfg.get(MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY)
            batch_coord_wf_id = (
                raw_batch_coord.strip()
                if isinstance(raw_batch_coord, str) and raw_batch_coord.strip()
                else None
            )
            batch_count = cfg.get(MEDIA_BATCH_COUNT_KEY)
            dispatched_cell_ids = cfg.get(MEDIA_DISPATCHED_CELL_IDS_KEY)
            dispatched_truncated = bool(
                cfg.get(MEDIA_DISPATCHED_CELL_IDS_TRUNCATED_KEY)
            )

            batch_count_int: int | None = (
                batch_count
                if isinstance(batch_count, int)
                and not isinstance(batch_count, bool)
                and batch_count >= 0
                else None
            )
            coord_matches = (
                bool(coord_wf_id)
                and bool(batch_coord_wf_id)
                and batch_coord_wf_id == coord_wf_id
            )
            if (
                batch_count_int is None
                or not coord_matches
                or dispatched_truncated
                or (
                    batch_count_int > 0
                    and not (
                        isinstance(dispatched_cell_ids, list) and dispatched_cell_ids
                    )
                )
            ):
                logger.warning(
                    "dataset_media_uploads_failed_skipping_ambiguous_or_dispatched",
                    dataset_id=str(dataset_id),
                    batch_count=batch_count,
                    coord_matches=coord_matches,
                    dispatched_truncated=dispatched_truncated,
                )
                return
            if isinstance(dispatched_cell_ids, list) and dispatched_cell_ids:
                effective_exclude_ids.extend(dispatched_cell_ids)

        updated_before = None
        if expected_cell_state is None:
            updated_before = (
                _media_parse_iso_dt(cfg.get("file_media_dispatch_last_retriggered_at"))
                or _media_parse_iso_dt(cfg.get("file_processing_completed_at"))
                or (now - MEDIA_EXPIRE_FRESHNESS_GRACE)
            )

        media_col_ids = list(
            Column.no_workspace_objects.using("default")
            .select_for_update()
            .filter(
                dataset_id=dataset_id,
                data_type__in=_MEDIA_COLUMN_TYPES,
                deleted=False,
            )
            .order_by("id")
            .values_list("id", flat=True)
        )
        if not media_col_ids:
            return
        qs = (
            Cell.no_workspace_objects.using("default")
            .select_for_update()
            .filter(
                dataset_id=dataset_id,
                column_id__in=media_col_ids,
                status=CellStatus.RUNNING.value,
                deleted=False,
            )
            .order_by("id")
        )
        if cell_ids is not None:
            qs = qs.filter(id__in=list(cell_ids))
        if effective_exclude_ids:
            qs = qs.exclude(id__in=effective_exclude_ids)
        if updated_before is not None:
            qs = qs.filter(updated_at__lt=updated_before)
        running_cells = list(
            qs.only("id", "column_id", "status", "value", "value_infos", "updated_at")
        )
        verified_cells = []
        for cell in running_cells:
            if cell.status != CellStatus.RUNNING.value:
                continue
            if expected_cell_state is not None:
                expected = expected_cell_state.get(str(cell.id))
                if expected is None:
                    continue
                expected_value, expected_updated_at = expected
                if cell.value != expected_value or (
                    expected_updated_at is not None
                    and cell.updated_at != expected_updated_at
                ):
                    continue
            elif updated_before is not None:
                cell_updated = _media_aware(getattr(cell, "updated_at", None))
                if cell_updated is not None and cell_updated >= updated_before:
                    continue
            affected_column_ids.add(cell.column_id)
            infos = {}
            if isinstance(cell.value_infos, dict):
                infos = dict(cell.value_infos)
            elif isinstance(cell.value_infos, str) and cell.value_infos.strip():
                try:
                    parsed = json.loads(cell.value_infos)
                    if isinstance(parsed, dict):
                        infos = dict(parsed)
                except (TypeError, ValueError):
                    infos = {}
            infos.pop("note", None)
            infos["reason"] = reason
            cell.status = CellStatus.ERROR.value
            cell.value_infos = json.dumps(infos)
            cell.updated_at = now
            verified_cells.append(cell)
        if verified_cells:
            Cell.no_workspace_objects.using("default").bulk_update(
                verified_cells,
                ["status", "value_infos", "updated_at"],
                batch_size=500,
            )
    _finalize_media_columns(
        dataset_id,
        column_ids=affected_column_ids if affected_column_ids else None,
    )


def handle_columns_bulk(dataset_id, data, column_mapping, row_mapping):
    """Handle bulk creation of cells for all columns - gevent-safe version"""
    try:
        close_old_connections()

        cells_to_create = []
        error_columns = set()
        completed_columns = set()

        logger.info(
            f"Processing {len(column_mapping)} columns for dataset {dataset_id}"
        )

        # Process columns sequentially to avoid threading issues with gevent
        for column_name, column_id in column_mapping.items():
            try:
                column = Column.objects.get(id=column_id)
                values = data[column_name]
                has_error = False
                is_media_column = column.data_type in _MEDIA_COLUMN_TYPES
                column_has_running_media = False

                logger.info(
                    f"Processing column {column_name} with {len(values)} values"
                )

                # Process cells in batches to avoid memory issues
                batch_size = 500
                for i in range(0, len(values), batch_size):
                    batch_values = dict(list(values.items())[i : i + batch_size])

                    for index, value in batch_values.items():
                        try:
                            value_infos = {}
                            column_metadata = {}
                            status = CellStatus.PASS.value

                            # Handle media data types - skip blank/NaN cells instead of queuing "nan"
                            if is_media_column:
                                if (
                                    column.data_type == DataTypeChoices.IMAGES.value
                                    and isinstance(value, (list, tuple))
                                ):
                                    # Preserve native list/tuple values (e.g. JSONL imports)
                                    # as valid JSON arrays so parse_image_urls never sees
                                    # Python repr strings with single quotes.
                                    normalized_media = (
                                        json.dumps(list(value))
                                        if len(value) > 0
                                        else None
                                    )
                                else:
                                    normalized_media = normalize_cell_value(value)
                                if normalized_media is None:
                                    cell_value = None
                                    status = CellStatus.PASS.value
                                else:
                                    cell_value = normalized_media
                                    status = CellStatus.RUNNING.value
                                    column_has_running_media = True
                                    media_label = {
                                        DataTypeChoices.IMAGE.value: "Image",
                                        DataTypeChoices.AUDIO.value: "Audio",
                                        DataTypeChoices.DOCUMENT.value: "Document",
                                        DataTypeChoices.IMAGES.value: "Multiple images",
                                    }.get(column.data_type, "Media")
                                    value_infos["note"] = (
                                        f"{media_label} upload will be processed separately to avoid threading conflicts"
                                    )
                                    logger.info(
                                        "file_upload_raw_media_value_staged",
                                        data_type=column.data_type,
                                        value_length=len(cell_value),
                                    )
                            else:
                                # Handle pandas Series/arrays and regular values safely
                                cell_value = normalize_cell_value(
                                    value, data_type=column.data_type
                                )

                            cells_to_create.append(
                                Cell(
                                    dataset_id=dataset_id,
                                    column=column,
                                    row_id=row_mapping[index],
                                    value=cell_value,
                                    value_infos=json.dumps(value_infos),
                                    column_metadata=column_metadata,
                                    status=status,
                                )
                            )

                        except Exception:
                            logger.exception(
                                f"Error processing cell: {traceback.format_exc()}"
                            )
                            has_error = True

                if has_error:
                    error_columns.add(column_id)
                elif not is_media_column or not column_has_running_media:
                    # Non-media columns, plus 0-row / all-null media columns with no
                    # cells queued for upload, are complete right away.
                    completed_columns.add(column_id)

            except Exception:
                logger.exception(
                    f"Error processing column {column_name}: {traceback.format_exc()}"
                )
                error_columns.add(column_id)

        # Bulk create all cells in batches
        if cells_to_create:
            logger.info(f"Creating {len(cells_to_create)} cells in bulk")
            batch_size = 1000
            for i in range(0, len(cells_to_create), batch_size):
                batch = cells_to_create[i : i + batch_size]
                Cell.objects.bulk_create(batch, batch_size=batch_size)
                logger.info(
                    f"Created batch {i // batch_size + 1} of {(len(cells_to_create) + batch_size - 1) // batch_size}"
                )

        # Update column statuses
        if completed_columns:
            Column.objects.filter(id__in=list(completed_columns)).update(
                status=StatusType.COMPLETED.value
            )

        if error_columns:
            Column.objects.filter(id__in=list(error_columns)).update(
                status=StatusType.PARTIAL_EXTRACTED.value
            )

        # Trigger embeddings task - temporarily disabled to avoid threading conflicts
        # embedding_column_ids = list(error_columns) + list(completed_columns)
        # if embedding_column_ids:
        #     insert_embeddings_task.delay(dataset_id=dataset_id, column_ids=embedding_column_ids)
        logger.info("Skipping embeddings task to avoid threading conflicts with gevent")

        logger.info(
            f"Completed processing: {len(completed_columns)} successful, {len(error_columns)} with errors"
        )
        return len(completed_columns), len(error_columns)

    except Exception as e:
        traceback.print_exc()
        logger.exception(f"Error in bulk cell creation: {e}")
        raise
    finally:
        close_old_connections()


def _current_temporal_workflow_id() -> str | None:
    try:
        from temporalio import activity

        if activity.in_activity():
            return activity.info().workflow_id
    except Exception:  # noqa: BLE001 - outside a Temporal activity there is no ID
        return None
    return None


def _resume_import_media_dispatch(dataset):
    if (dataset.dataset_config or {}).get("file_media_dispatch_status") == "pending":
        transaction.on_commit(
            lambda: dispatch_import_media(
                dataset.id, dataset.organization_id, process_media_uploads.delay
            )
        )


@temporal_activity(
    time_limit=3600 * 2,
    queue="tasks_l",
    workflow_class=MarksFailedTaskWorkflow,
)
@file_import_activity
def process_dataset_from_file(dataset_id, file_url, original_filename):
    """
    Background activity to process dataset creation from an uploaded file.
    """
    attempt_id = str(uuid.uuid4())
    workflow_id = _current_temporal_workflow_id()
    try:
        close_old_connections()

        logger.info(f"Starting background processing for dataset {dataset_id}")

        # Update dataset metadata to show processing started; if table publication
        # already completed, only resume pending media dispatch without re-importing.
        with transaction.atomic():
            dataset = (
                Dataset.no_workspace_objects.select_for_update(
                    of=("self",), no_key=True
                )
                .filter(id=dataset_id)
                .first()
            )
            if dataset is None:
                logger.info(
                    "Dataset was deleted; its file is not imported",
                    dataset_id=str(dataset_id),
                )
                return
            dataset_config = (
                dict(dataset.dataset_config)
                if isinstance(dataset.dataset_config, dict)
                else {}
            )
            if dataset_config.get("file_processing_status") == "completed":
                _resume_import_media_dispatch(dataset)
                return
            purged = purge_incomplete_import_data(dataset.id)
            if any(purged.values()):
                logger.warning(
                    "dataset_import_retry_purged_partial_data",
                    dataset_id=str(dataset_id),
                    attempt_id=attempt_id,
                    purged_cells=purged["cells"],
                    purged_rows=purged["rows"],
                    purged_columns=purged["columns"],
                )
            dataset_config.update(
                {
                    "file_processing_status": "processing",
                    "file_processing_started_at": pd.Timestamp.now().isoformat(),
                    "file_processing_attempt_id": attempt_id,
                    "original_filename": original_filename,
                    "file_url": file_url,
                }
            )
            if workflow_id:
                dataset_config["file_processing_workflow_id"] = workflow_id
            dataset_config.pop("file_processing_error", None)
            dataset_config.pop("file_processing_failed_at", None)
            dataset.dataset_config = dataset_config
            dataset.column_order = []
            dataset.column_config = {}
            dataset.save(
                update_fields=[
                    "dataset_config",
                    "column_order",
                    "column_config",
                    "updated_at",
                ]
            )

        # Download file from Minio to temporary location
        temp_file_path = download_file_from_minio(
            file_url, original_filename, organization_id=dataset.organization_id
        )

        try:
            # Process the file
            logger.info(f"Processing file: {temp_file_path}")
            logger.info(f"Original filename: {original_filename}")

            # Create a file-like object with the original filename for FileProcessor
            class FileWithName:
                def __init__(self, file_obj, name):
                    self.file_obj = file_obj
                    self.name = name

                def __getattr__(self, name):
                    return getattr(self.file_obj, name)

            with open(temp_file_path, "rb") as temp_file:
                file_with_name = FileWithName(temp_file, original_filename)
                data, error = FileProcessor.process_file(file_obj=file_with_name)

            if error:
                logger.error(f"FileProcessor error: {error}")
                raise Exception(f"File processing error: {error}")

            data.columns = data.columns.str.strip()

            # Strip whitespace, as "Add rows" from a file and the Hugging Face import do,
            # and convert empty strings to None (pandas will convert to NaN)
            def process_value(x):
                if isinstance(x, str):
                    stripped = x.strip()
                    return None if stripped == "" else stripped
                return x

            data = data.map(process_value)
            data.reset_index(drop=True, inplace=True)

            # Create columns and rows in bulk
            columns_to_create = []
            rows_to_create = []
            column_order = []
            column_config = {}
            column_mapping = {}
            row_mapping = {}

            # Prepare columns
            for column_name in data.columns:
                column_id = uuid.uuid4()
                data_type = determine_data_type(data[column_name])
                status = StatusType.RUNNING.value
                if data_type in [
                    DataTypeChoices.IMAGE.value,
                    DataTypeChoices.AUDIO.value,
                ]:
                    # Mark as running instead of uploading to avoid threading conflicts
                    status = StatusType.RUNNING.value

                columns_to_create.append(
                    Column(
                        id=column_id,
                        name=column_name,
                        data_type=data_type,
                        source=SourceChoices.OTHERS.value,
                        status=status,
                        dataset=dataset,
                    )
                )

                column_order.append(str(column_id))
                column_mapping[column_name] = str(column_id)
                column_config[str(column_id)] = {"is_visible": True, "is_frozen": None}

                # Prepare rows

            for i, index in enumerate(data.index):
                row_id = uuid.uuid4()
                rows_to_create.append(Row(id=row_id, dataset=dataset, order=i))
                row_mapping[index] = str(row_id)

            # Bulk create columns and rows under the dataset row lock so a retry
            # or superseded attempt can never duplicate schema or rows.
            with transaction.atomic():
                locked_dataset = (
                    Dataset.no_workspace_objects.select_for_update(
                        of=("self",), no_key=True
                    )
                    .filter(id=dataset_id)
                    .first()
                )
                if locked_dataset is None:
                    logger.info(
                        "Dataset was deleted; its import stops",
                        dataset_id=str(dataset_id),
                    )
                    return
                locked_config = (
                    dict(locked_dataset.dataset_config)
                    if isinstance(locked_dataset.dataset_config, dict)
                    else {}
                )
                if locked_config.get("file_processing_status") == "completed":
                    _resume_import_media_dispatch(locked_dataset)
                    return
                if locked_config.get("file_processing_attempt_id") != attempt_id:
                    logger.info(
                        "dataset_import_attempt_superseded",
                        dataset_id=str(dataset_id),
                        attempt_id=attempt_id,
                    )
                    return
                purge_incomplete_import_data(locked_dataset.id)
                Column.objects.bulk_create(columns_to_create)
                Row.objects.bulk_create(rows_to_create)

                # Update dataset configuration and progress
                saved = save_from_job(
                    dataset_id,
                    {
                        "file_processing_status": "creating_cells",
                        "total_rows": len(data),
                        "total_columns": len(data.columns),
                    },
                    column_order=column_order,
                    column_config=column_config,
                )
                if saved is None:
                    logger.info(
                        "Dataset was deleted; its import stops",
                        dataset_id=str(dataset_id),
                    )
                    transaction.set_rollback(True)
                    return

            # Process cells in bulk
            completed_cols, error_cols = handle_columns_bulk(
                str(dataset.id), data.to_dict(), column_mapping, row_mapping
            )

            # Pin post-insert read to primary so replica lag never falsely skips
            # media dispatch or prematurely marks media columns Completed.
            with force_primary():
                has_media_cells = (
                    Cell.no_workspace_objects.using("default")
                    .filter(
                        dataset_id=dataset.id,
                        status=CellStatus.RUNNING.value,
                        column__data_type__in=_MEDIA_COLUMN_TYPES,
                        deleted=False,
                        row__deleted=False,
                    )
                    .exists()
                )
                if not has_media_cells:
                    logger.info(
                        "file_upload_no_media_cells_skipping_dispatch",
                        dataset_id=str(dataset_id),
                    )
                    Column.no_workspace_objects.using("default").filter(
                        dataset_id=dataset.id,
                        data_type__in=_MEDIA_COLUMN_TYPES,
                        status__in=(
                            StatusType.RUNNING.value,
                            StatusType.UPLOADING.value,
                        ),
                        deleted=False,
                    ).update(
                        status=StatusType.COMPLETED.value, updated_at=timezone.now()
                    )

            logger.info(
                "Skipping recommendations to avoid threading conflicts with gevent"
            )

            # Commit completed publication and media handoff intent atomically;
            # schedule media dispatch outside the transaction via on_commit.
            with force_primary(), transaction.atomic(using="default"):
                locked_dataset = (
                    Dataset.no_workspace_objects.using("default")
                    .select_for_update(of=("self",), no_key=True)
                    .filter(id=dataset_id)
                    .first()
                )
                if locked_dataset is None:
                    logger.info(
                        "Dataset was deleted; its import stops",
                        dataset_id=str(dataset_id),
                    )
                    return
                dataset_config = (
                    dict(locked_dataset.dataset_config)
                    if isinstance(locked_dataset.dataset_config, dict)
                    else {}
                )
                if dataset_config.get("file_processing_status") == "completed":
                    _resume_import_media_dispatch(locked_dataset)
                    return
                if dataset_config.get("file_processing_attempt_id") != attempt_id:
                    logger.info(
                        "dataset_import_attempt_superseded",
                        dataset_id=str(dataset_id),
                        attempt_id=attempt_id,
                    )
                    return
                dataset_config.update(
                    {
                        "file_processing_status": "completed",
                        "file_processing_completed_at": pd.Timestamp.now().isoformat(),
                        "completed_columns": (
                            int(completed_cols) if completed_cols is not None else 0
                        ),
                        "error_columns": int(error_cols)
                        if error_cols is not None
                        else 0,
                        "dataset_source_local": True,
                    }
                )
                dataset_config.pop("file_processing_error", None)
                dataset_config.pop("file_processing_failed_at", None)
                if has_media_cells:
                    dataset_config["file_media_dispatch_status"] = "pending"
                locked_dataset.dataset_config = dataset_config
                locked_dataset.save(update_fields=["dataset_config", "updated_at"])
                _resume_import_media_dispatch(locked_dataset)

            logger.info(f"Successfully completed processing for dataset {dataset_id}")

        finally:
            # Clean up temporary file
            if os.path.exists(temp_file_path):
                os.unlink(temp_file_path)

    except Exception as e:
        logger.error(
            "dataset_processing_failed",
            dataset_id=str(dataset_id),
            error_class=type(e).__name__,
        )

        # Update dataset with error status only if publication has not completed
        # and no newer attempt has taken ownership; a post-commit media dispatch
        # failure leaves publication intact.
        try:
            mark_file_import_failed(
                dataset_id,
                error_message=str(e) or IMPORT_INTERRUPTED_ERROR_MESSAGE,
                expected_attempt_id=attempt_id,
                allow_unset_attempt_id=True,
            )
        except Exception as save_error:
            logger.exception(f"Error updating dataset status: {str(save_error)}")

        # Re-raise for workflow retry mechanism
        raise
    finally:
        close_old_connections()


@failure_marker("process_dataset_from_file")
def mark_dataset_file_import_failed(
    dataset_id,
    file_url=None,
    original_filename=None,
    *,
    expected_workflow_id: str | None = None,
):
    """Mark failed a file import whose job died without recording its end."""
    workflow_id = expected_workflow_id or _current_temporal_workflow_id()
    marked = mark_file_import_failed(
        dataset_id,
        error_message=IMPORT_INTERRUPTED_ERROR_MESSAGE,
        expected_workflow_id=workflow_id,
        allow_unset_workflow_id=True,
        require_unset_workflow_id=workflow_id is None,
        only_if_active=True,
    )
    logger.warning(
        "dataset_file_import_job_died_marked_failed",
        dataset_id=str(dataset_id),
        workflow_id=workflow_id,
        marked_failed=marked,
    )


@temporal_activity(
    time_limit=1800,
    queue="tasks_l",
    max_retries=3,
    workflow_class=MarksFailedTaskWorkflow,
)
def process_media_uploads(dataset_id):
    """
    Coordinator task to handle image and audio uploads after dataset creation.
    This task splits work into batches and fires separate Celery tasks for each batch.
    """
    try:
        close_old_connections()

        logger.info(f"Starting media upload processing for dataset {dataset_id}")

        # Get all cell IDs that need media processing (primary-pinned)
        cells_query = (
            Cell.no_workspace_objects.using("default")
            .filter(
                dataset_id=dataset_id,
                status=CellStatus.RUNNING.value,
                column__data_type__in=_MEDIA_COLUMN_TYPES,
                deleted=False,
                row__deleted=False,
            )
            .order_by("id")
        )

        total_cells = cells_query.count()

        if total_cells == 0:
            logger.info(
                "file_upload_no_media_cells_to_process",
                dataset_id=str(dataset_id),
            )
            _finalize_media_columns(dataset_id)
            return

        logger.info(
            "file_upload_media_batches_starting",
            dataset_id=str(dataset_id),
            total_cells=total_cells,
        )

        # Split cells into batches via keyset pagination (id__gt=last_cell_id)
        # so cells completing mid-loop never shift offsets and skip rows.
        # Record attempted batch cell IDs & increment batch_count BEFORE calling
        # .delay() so even a .delay() timeout protects potentially queued batches,
        # and persist returned batch workflow IDs in finally.
        batch_size = 40
        batch_tasks = []
        batch_workflow_ids: list[str] = []
        coordinator_wf_id = _current_temporal_workflow_id()
        last_cell_id = None
        batch_index = 0

        try:
            while True:
                chunk_qs = (
                    cells_query.filter(id__gt=last_cell_id)
                    if last_cell_id is not None
                    else cells_query
                )
                batch_cell_ids = list(
                    chunk_qs.values_list("id", flat=True)[:batch_size]
                )
                if not batch_cell_ids:
                    break
                last_cell_id = batch_cell_ids[-1]
                batch_index += 1

                # Persist cell ownership and incremented count BEFORE .delay() so
                # a timeout after Temporal accepted the workflow never leaves cells
                # unprotected against mark_media_uploads_failed or reconciler fast-fail.
                _persist_media_batch_tracking(
                    dataset_id,
                    coordinator_wf_id=coordinator_wf_id,
                    batch_count_delta=1,
                    dispatched_cell_ids=[str(cid) for cid in batch_cell_ids],
                )

                # Fire batch processing task
                task = process_media_batch.delay(dataset_id, batch_cell_ids)
                batch_tasks.append(task)
                wf_id = getattr(task, "id", None)
                if isinstance(wf_id, str) and wf_id.strip():
                    batch_workflow_ids.append(wf_id.strip())
                logger.info(
                    "file_upload_media_batch_dispatched",
                    dataset_id=str(dataset_id),
                    batch_index=batch_index,
                    cell_count=len(batch_cell_ids),
                )
        finally:
            _persist_media_batch_tracking(
                dataset_id,
                coordinator_wf_id=coordinator_wf_id,
                batch_count_floor=len(batch_tasks),
                batch_workflow_ids=batch_workflow_ids,
            )

        logger.info(
            "file_upload_media_batches_dispatched",
            dataset_id=str(dataset_id),
            batch_count=len(batch_tasks),
        )

    except Exception as e:
        logger.exception(
            f"Error in media upload coordinator for dataset {dataset_id}: {str(e)}"
        )
        raise
    finally:
        close_old_connections()


@failure_marker("process_media_uploads")
def mark_media_uploads_failed(dataset_id):
    """Settle ONLY unbatched running media cells when coordinator retries exhaust.

    Reads batch ownership/dispatched-cell tracking inside the ``Dataset`` row
    lock and fails closed whenever metadata is missing, mismatched, or truncated
    so already-launched child batches are never clobbered.
    """
    _fail_running_media_cells(
        dataset_id,
        coordinator_failure_marker=True,
        reason=MEDIA_FAILURE_MESSAGE,
    )
    logger.warning(
        "dataset_media_uploads_job_died_marked_failed",
        dataset_id=str(dataset_id),
    )


@temporal_activity(
    time_limit=3600,
    queue="tasks_l",
    max_retries=3,
    workflow_class=MarksFailedTaskWorkflow,
)
def process_media_batch(dataset_id, cell_ids):
    """
    Process a single batch of media cells.
    This task handles parallel S3 uploads and atomic database updates.
    At the end, finalizes affected media columns once no RUNNING cells remain.
    """
    expected_cell_state: dict[str, tuple[Any, Any]] | None = None
    try:
        # Ensure clean database connections
        from concurrent.futures import ThreadPoolExecutor, as_completed

        close_old_connections()

        logger.info(
            f"Processing batch with {len(cell_ids)} cells for dataset {dataset_id}"
        )

        org_id = (
            Dataset.no_workspace_objects.using("default")
            .filter(id=dataset_id)
            .values_list("organization_id", flat=True)
            .first()
        )

        # Fetch live still-RUNNING cells for this batch from primary with column relationship
        batch = list(
            Cell.no_workspace_objects.using("default")
            .filter(
                id__in=cell_ids,
                dataset_id=dataset_id,
                status=CellStatus.RUNNING.value,
                deleted=False,
                row__deleted=False,
            )
            .select_related("column")
            .order_by("id")
        )

        if not batch:
            logger.warning(
                "file_upload_media_batch_empty",
                dataset_id=str(dataset_id),
                requested_count=len(cell_ids),
            )
            _finalize_media_columns(dataset_id)
            return

        affected_column_ids = {cell.column_id for cell in batch}

        # Prepare serialized cell data to avoid DB access in threads and
        # snapshot expected value/updated_at so delayed uploads never clobber
        # a concurrent user edit or already-settled cell.
        serialized_cells = []
        batch_expected_state: dict[str, tuple[Any, Any]] = {}
        for cell in batch:
            serialized_cells.append(
                {
                    "cell_id": cell.id,
                    "cell_value": cell.value,
                    "value_infos": cell.value_infos,
                    "data_type": cell.column.data_type,
                }
            )
            batch_expected_state[str(cell.id)] = (cell.value, cell.updated_at)
        expected_cell_state = batch_expected_state

        # Step 1: Upload all media files in parallel
        upload_results = {}
        usage_scope = scheduled_activity()

        with ThreadPoolExecutor(max_workers=10) as executor:
            future_to_cell_data = {}
            for cell_data in serialized_cells:
                future = executor.submit(
                    upload_cell_media,
                    cell_data,
                    dataset_id,
                    org_id=str(org_id) if org_id else None,
                    usage_scope=usage_scope,
                )
                future_to_cell_data[future] = cell_data

            # Process results as they complete
            for future in as_completed(future_to_cell_data):
                cell_data = future_to_cell_data[future]
                try:
                    result = future.result()
                    upload_results[str(result["cell_id"])] = result
                except Exception as e:
                    logger.error(
                        "file_upload_media_cell_parallel_failed",
                        cell_id=str(cell_data["cell_id"]),
                        error=str(e),
                    )
                    upload_results[str(cell_data["cell_id"])] = {
                        "cell_id": cell_data["cell_id"],
                        "success": False,
                        "status": CellStatus.ERROR.value,
                        "value_infos": {"reason": str(e)},
                    }

        # Step 2: Re-lock in canonical Dataset -> Column (id) -> Cell (id) order
        # and update ONLY cells that are still RUNNING and unmodified since upload start.
        now = timezone.now()
        target_cell_ids = [cell.id for cell in batch]
        with force_primary(), transaction.atomic(using="default"):
            Dataset.no_workspace_objects.using("default").select_for_update(
                of=("self",), no_key=True
            ).filter(id=dataset_id).first()
            list(
                Column.no_workspace_objects.using("default")
                .select_for_update()
                .filter(
                    dataset_id=dataset_id,
                    id__in=sorted(affected_column_ids, key=str),
                    deleted=False,
                )
                .order_by("id")
                .values_list("id", flat=True)
            )
            locked_cells = list(
                Cell.no_workspace_objects.using("default")
                .select_for_update()
                .filter(
                    dataset_id=dataset_id,
                    id__in=target_cell_ids,
                    status=CellStatus.RUNNING.value,
                    deleted=False,
                )
                .order_by("id")
            )

            cells_to_update = []
            for cell in locked_cells:
                cell_id_str = str(cell.id)
                expected = batch_expected_state.get(cell_id_str)
                if expected is None:
                    continue
                expected_value, expected_updated_at = expected
                if (
                    cell.status != CellStatus.RUNNING.value
                    or cell.value != expected_value
                    or (
                        expected_updated_at is not None
                        and cell.updated_at != expected_updated_at
                    )
                ):
                    continue

                result = upload_results.get(cell_id_str)
                if result:
                    status_value = result.get("status")
                    if status_value is None:
                        logger.warning(
                            "file_upload_media_result_missing_status",
                            cell_id=cell_id_str,
                        )
                        cell.status = CellStatus.ERROR.value
                    else:
                        cell.status = status_value

                    if result.get("value") is not None:
                        cell.value = result["value"]
                    if result.get("column_metadata") is not None:
                        cell.column_metadata = result["column_metadata"]
                    if result.get("value_infos") is not None:
                        cell.value_infos = json.dumps(result["value_infos"])
                    elif "value_infos" in result:
                        cell.value_infos = json.dumps({})
                else:
                    logger.warning(
                        "file_upload_media_result_missing",
                        cell_id=cell_id_str,
                    )
                    cell.status = CellStatus.ERROR.value
                    cell.value_infos = json.dumps(
                        {
                            "reason": "Upload result missing - upload may have failed silently"
                        }
                    )

                cell.updated_at = now
                cells_to_update.append(cell)

            if cells_to_update:
                Cell.no_workspace_objects.using("default").bulk_update(
                    cells_to_update,
                    ["value", "status", "value_infos", "column_metadata", "updated_at"],
                    batch_size=50,
                )
                logger.info(
                    "file_upload_media_batch_cells_updated",
                    dataset_id=str(dataset_id),
                    updated_count=len(cells_to_update),
                )

        _finalize_media_columns(dataset_id, column_ids=affected_column_ids)

        logger.info(
            "file_upload_media_batch_completed",
            dataset_id=str(dataset_id),
        )

    except Exception as e:
        logger.exception(
            "file_upload_media_batch_failed",
            dataset_id=str(dataset_id),
            error=str(e),
        )
        if getattr(e, "non_retryable", False) or not _media_activity_will_retry(
            max_retries=3
        ):
            _fail_running_media_cells(
                dataset_id,
                cell_ids=cell_ids,
                expected_cell_state=expected_cell_state,
                reason=str(e) or MEDIA_FAILURE_MESSAGE,
            )
        raise
    finally:
        close_old_connections()


@failure_marker("process_media_batch")
def mark_media_batch_failed(dataset_id, cell_ids):
    """Settle still-running batch media cells/columns when batch retries exhaust."""
    _fail_running_media_cells(
        dataset_id, cell_ids=cell_ids, reason=MEDIA_FAILURE_MESSAGE
    )
    logger.warning(
        "dataset_media_batch_job_died_marked_failed",
        dataset_id=str(dataset_id),
        cell_count=len(cell_ids) if cell_ids else 0,
    )


def upload_cell_media(cell_data, dataset_id, org_id=None, usage_scope=None):
    """
    Thread-safe function to upload media files to S3.
    Does not access Django ORM to avoid thread-safety issues.

    Args:
        cell_data: Dict containing cell_id, cell_value, value_infos, data_type
        dataset_id: UUID of the dataset
        usage_scope: The scheduled activity whose cells these are. This thread does
            not see it.

    Returns:
        Dict containing upload results
    """
    cell_id = cell_data["cell_id"]
    cell_value = cell_data["cell_value"]
    data_type = cell_data["data_type"]

    value_infos = (
        json.loads(cell_data["value_infos"]) if cell_data["value_infos"] else {}
    )
    result = {
        "cell_id": cell_id,
        "success": False,
        "value": None,
        "status": None,
        "value_infos": value_infos,
        "column_metadata": None,
    }

    def usage_event_id(file: int = 0) -> str | None:
        return activity_event_id(usage_scope, "cell_media", cell_id, file)

    try:
        # Check for empty/null values before processing
        normalized_value = normalize_cell_value(cell_value)
        if normalized_value is None:
            logger.warning(f"Empty cell value for cell {cell_id} (type: {data_type})")
            result["status"] = CellStatus.ERROR.value
            result["success"] = False
            result["value_infos"] = {"reason": "Empty or null cell value"}
            return result

        # Use normalized value for processing
        cell_value = normalized_value

        if data_type == DataTypeChoices.IMAGE.value:
            # Process image upload
            image_key = f"images/{dataset_id}/{uuid.uuid4()}"
            image_url = upload_image_to_s3(
                cell_value,
                os.getenv("S3_FOR_DATA"),
                image_key,
                org_id=org_id,
                usage_event_id=usage_event_id(),
            )
            result["value"] = image_url
            result["status"] = CellStatus.PASS.value
            result["success"] = True

        elif data_type == DataTypeChoices.AUDIO.value:
            # Process audio upload
            audio_key = f"audio/{dataset_id}/{uuid.uuid4()}"
            audio_url, duration = upload_audio_to_s3_duration(
                cell_value,
                os.getenv("S3_FOR_DATA"),
                audio_key,
                org_id=org_id,
                usage_event_id=usage_event_id(),
            )
            result["value"] = audio_url
            result["status"] = CellStatus.PASS.value
            result["success"] = True
            if duration:
                result["column_metadata"] = {"audio_duration_seconds": duration}

        elif data_type == DataTypeChoices.DOCUMENT.value:
            doc_key = f"documents/{dataset_id}/{uuid.uuid4()}"
            doc_url = upload_document_to_s3(
                cell_value,
                bucket_name=os.getenv("S3_FOR_DATA"),
                object_key=doc_key,
                org_id=org_id,
                usage_event_id=usage_event_id(),
            )

            if not isinstance(value_infos, dict):
                value_infos = {}
            value_infos["document_url"] = doc_url
            value_infos["document_name"] = cell_value[:400]
            result["value"] = doc_url
            result["status"] = CellStatus.PASS.value
            result["success"] = True

        elif data_type == DataTypeChoices.IMAGES.value:
            # Process multiple images - supports JSON array or comma-separated
            from model_hub.utils.image_utils import parse_image_urls

            image_urls_str = cell_value.strip()
            logger.debug("processing_images_type", cell_id=cell_id)
            logger.debug("raw_cell_value", value=image_urls_str[:500])

            raw_urls = parse_image_urls(image_urls_str)

            logger.debug("parsed_urls", count=len(raw_urls), urls=raw_urls)

            uploaded_urls = []
            upload_errors = []

            for i, raw_url in enumerate(raw_urls):
                try:
                    image_key = f"images/{dataset_id}/{uuid.uuid4()}"
                    image_url = upload_image_to_s3(
                        raw_url,
                        os.getenv("S3_FOR_DATA"),
                        image_key,
                        org_id=org_id,
                        usage_event_id=usage_event_id(i),
                    )
                    uploaded_urls.append(image_url)
                except Exception as e:
                    logger.error(
                        "image_upload_failed",
                        cell_id=cell_id,
                        image_index=i,
                        error=str(e),
                    )
                    upload_errors.append(f"Image {i}: {str(e)}")

            if uploaded_urls:
                # Store as JSON array
                result["value"] = json.dumps(uploaded_urls)
                result["status"] = CellStatus.PASS.value
                result["success"] = True
                if upload_errors:
                    # Partial success - some images failed
                    value_infos["partial_upload_errors"] = upload_errors
            else:
                # All uploads failed
                result["status"] = CellStatus.ERROR.value
                result["success"] = False
                value_infos["reason"] = "No images could be uploaded"
                if upload_errors:
                    value_infos["errors"] = upload_errors

        # Clear the processing note
        if "note" in value_infos:
            del value_infos["note"]
        result["value_infos"] = value_infos

    except Exception as e:
        logger.error(
            f"Error uploading media for cell {cell_id} (type: {data_type}): {str(e)}"
        )
        result["status"] = CellStatus.ERROR.value
        result["success"] = False
        if not isinstance(value_infos, dict):
            value_infos = {}
        value_infos["reason"] = str(e)
        result["value_infos"] = value_infos

    return result


class CreateDatasetFromLocalFileView(CreateAPIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser, JSONParser)

    @validated_request(
        request_serializer=CreateDatasetFromLocalFileRequestSerializer,
        responses={
            200: LocalFileDatasetCreateStartedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            503: DatasetLimitCheckFailedErrorSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            validated_data = request.validated_data
            file = validated_data["file"]
            new_dataset_name = validated_data.get("new_dataset_name")
            model_type = validated_data.get("model_type")
            source = validated_data.get("source") or DatasetSourceChoices.BUILD.value

            if not file:
                return self._gm.bad_request(get_error_message("NO_FILE_UPLOADED"))

            organization = getattr(request, "organization", None)
            workspace = getattr(request, "workspace", None)
            if (
                organization is None
                or workspace is None
                or workspace.organization_id != organization.id
            ):
                return self._gm.bad_request("An active workspace is required.")

            try:
                dataset_validators.validate_file_size(file)
                data, error = FileProcessor.process_file(file_obj=file)
                if error:
                    return self._gm.bad_request(error)

                new_dataset_name = new_dataset_name or file.name
                dataset = Dataset(
                    name=new_dataset_name,
                    organization=organization,
                    workspace=workspace,
                    model_type=model_type,
                    source=source,
                    user=request.user,
                )
                dataset.full_clean()
                dataset_validators.validate_dataset_name_unique(
                    new_dataset_name, organization
                )
            except DRFValidationError as exc:
                return self._gm.bad_request(exc.detail)
            except DjangoValidationError as exc:
                return self._gm.bad_request(getattr(exc, "message_dict", exc.messages))

            rows_in_dataset = data.shape[0]

            # Check usage limits after validation so failed requests do not consume quota.
            call_log_row_entry = None
            call_log_row = None
            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row_entry = log_and_deduct_cost_for_resource_request(
                    organization=organization,
                    api_call_type=APICallTypeChoices.DATASET_ADD.value,
                    sdk_source=True
                    if source == DatasetSourceChoices.SDK.value
                    else False,
                    workspace=workspace,
                )
                refusal = dataset_add_refusal(
                    call_log_row_entry,
                    sdk_source=source == DatasetSourceChoices.SDK.value,
                )
                if refusal is not None:
                    return refusal

                call_log_row = log_and_deduct_cost_for_resource_request(
                    organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": rows_in_dataset},
                    workspace=workspace,
                )
                row_refusal = dataset_row_add_refusal(
                    call_log_row, ROW_LIMIT_REACHED_MESSAGE
                )
                if row_refusal is not None:
                    return row_refusal

            # Upload file to Minio immediately
            _org = organization
            file_key = dataset_file_key(_org.id, file.name)
            file_url = upload_file_to_minio(file, file_key, org_id=str(_org.id))
            logger.info(f"File uploaded to Minio: {file_url}")
            logger.info(f"File key: {file_key}")

            # Create dataset with initial metadata
            dataset.dataset_config = {
                "dataset_source_local": True,
                "file_processing_status": "queued",
                "file_processing_queued_at": pd.Timestamp.now().isoformat(),
                "original_filename": file.name,
                "file_url": file_url,
                "estimated_rows": rows_in_dataset,
                "estimated_columns": data.shape[1],
            }
            try:
                dataset.save(force_insert=True)
            except DjangoValidationError as exc:
                return self._gm.bad_request(getattr(exc, "message_dict", exc.messages))

            if call_log_row_entry is not None:
                call_log_row_entry.status = APICallStatusChoices.SUCCESS.value
                call_log_row_entry.save()
            if call_log_row is not None:
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()

            # Start background processing
            try:
                task_result = process_dataset_from_file.delay(
                    str(dataset.id), file_url, file.name
                )
            except Exception:
                mark_file_import_failed(
                    dataset.id,
                    error_message=IMPORT_DISPATCH_ERROR_MESSAGE,
                    expected_attempt_id=None,
                    require_unset_workflow_id=True,
                    only_if_active=True,
                )
                raise
            record_file_import_workflow_id(dataset.id, getattr(task_result, "id", None))

            if request.headers.get("X-Api-Key") is not None:
                properties = get_mixpanel_properties(
                    user=request.user,
                    dataset=dataset,
                    type=MixpanelTypes.LOCAL_FILE.value,
                    name=new_dataset_name,
                    row_count=int(data.shape[0]),
                    col_count=int(data.shape[1]),
                )
                track_mixpanel_event(
                    MixpanelEvents.SDK_DATASET_CREATE.value, properties
                )

            return self._gm.success_response(
                {
                    "message": "Dataset creation started successfully. Processing in background.",
                    "dataset_id": str(dataset.id),
                    "dataset_name": dataset.name,
                    "dataset_model_type": model_type,
                    "processing_status": "queued",
                    "estimated_rows": rows_in_dataset,
                    "estimated_columns": data.shape[1],
                }
            )

        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in creating dataset from local: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_DATASET_FROM_LOCAL")
            )


class DatasetCreationProgressView(APIView):
    """
    API endpoint to check the progress of dataset creation from file upload
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    parser_classes = (JSONParser,)

    @swagger_auto_schema(
        responses={
            200: DatasetCreationProgressResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, dataset_id, *args, **kwargs):
        try:
            # Get dataset and validate ownership
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()

            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            dataset_config = dataset.dataset_config or {}

            # Check if this is a file-based dataset
            if not dataset_config.get("dataset_source_local"):
                return self._gm.bad_request(
                    "This endpoint is only for file-based datasets"
                )

            if not _is_read_only_transaction():
                with force_primary():
                    refresh_file_import_status(dataset)
                    dataset_config = refresh_media_dispatch(dataset)

            # Extract processing status information
            status = dataset_config.get("file_processing_status", "unknown")

            # Determine if processing is still ongoing
            is_processing = status in ACTIVE_FILE_IMPORT_STATUSES
            is_completed = status == "completed"
            is_failed = status == "failed"

            progress_info = {
                "dataset_id": str(dataset.id),
                "dataset_name": dataset.name,
                "processing_status": status,
                "is_processing": is_processing,
                "is_completed": is_completed,
                "is_failed": is_failed,
                "media_dispatch_status": dataset_config.get(
                    "file_media_dispatch_status"
                ),
                "media_dispatch_attempts": dataset_config.get(
                    "file_media_dispatch_attempts", 0
                ),
                "media_dispatch_last_error_class": dataset_config.get(
                    "file_media_dispatch_last_error_class"
                ),
                "media_processing_message": (
                    MEDIA_FAILURE_MESSAGE
                    if dataset_config.get("file_media_dispatch_status") == "failed"
                    else None
                ),
                "original_filename": dataset_config.get("original_filename"),
                "estimated_rows": dataset_config.get("estimated_rows"),
                "estimated_columns": dataset_config.get("estimated_columns"),
                "queued_at": dataset_config.get("file_processing_queued_at"),
                "started_at": dataset_config.get("file_processing_started_at"),
                "completed_at": dataset_config.get("file_processing_completed_at"),
                "failed_at": dataset_config.get("file_processing_failed_at"),
                "error_message": dataset_config.get("file_processing_error"),
            }

            return self._gm.success_response(progress_info)

        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error getting dataset creation progress: {str(e)}")
            return self._gm.internal_server_error_response(
                "Failed to get dataset creation progress"
            )
