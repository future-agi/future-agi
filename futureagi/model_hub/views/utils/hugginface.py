import base64
import gc
import json
import mimetypes
import os
import traceback
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any
from urllib.parse import urlparse

import requests
import structlog
from django.db import close_old_connections
from django.utils import timezone

from evaluations.usage_step import activity_event_id, scheduled_activity
from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset
from model_hub.services.huggingface_access import (
    HubAccessTokenNeeded,
    hub_headers,
    needs_access_status,
    organization_hub_token,
)
from model_hub.utils.utils import load_hf_dataset_with_retries
from tfc.utils.error_codes import get_error_message
from tfc.utils.storage import (
    upload_audio_to_s3_duration,
    upload_document_to_s3,
    upload_image_to_s3,
)

logger = structlog.get_logger(__name__)

_HUGGINGFACE_DATASET_INFO_TIMEOUT_SECONDS = 30


def _guess_document_content_type(path):
    content_type, _ = mimetypes.guess_type(str(path or ""))
    return content_type or "application/pdf"


def _document_bytes_to_data_uri(raw_bytes, path=None):
    return (
        f"data:{_guess_document_content_type(path)};base64,"
        f"{base64.b64encode(bytes(raw_bytes)).decode('ascii')}"
    )


def _document_name_from_path(path, fallback="document"):
    if not path:
        return fallback
    name = os.path.basename(str(path))
    return name or fallback


def _is_remote_document_path(path):
    return urlparse(str(path)).scheme in ("http", "https")


def _pdfplumber_document_to_bytes(value):
    stream = getattr(value, "stream", None)
    if stream and hasattr(stream, "read") and hasattr(stream, "seek"):
        position = None
        try:
            position = stream.tell()
        except Exception:
            position = None

        try:
            stream.seek(0)
            raw_bytes = stream.read()
        finally:
            if position is not None:
                stream.seek(position)

        if isinstance(raw_bytes, str):
            return raw_bytes.encode()
        return bytes(raw_bytes)

    from tfc.utils.lazy_extras import load_extra

    pdf_to_bytes = load_extra("datasets.features.pdf", "ml").pdf_to_bytes

    return pdf_to_bytes(value)


def _coerce_huggingface_document_for_upload(value, fallback_name):
    if isinstance(value, dict):
        path = value.get("path")
        raw_bytes = value.get("bytes")
        document_name = _document_name_from_path(path, fallback=fallback_name)
        if raw_bytes is not None:
            return _document_bytes_to_data_uri(raw_bytes, path), document_name
        if path:
            if _is_remote_document_path(path):
                return str(path), document_name
            raise ValueError(
                "HuggingFace document payload did not include document bytes"
            )
        return value, document_name

    if isinstance(value, (bytes, bytearray, memoryview)):
        return _document_bytes_to_data_uri(value), fallback_name

    try:
        if value.__class__.__module__.startswith("pdfplumber"):
            return (
                _document_bytes_to_data_uri(_pdfplumber_document_to_bytes(value)),
                fallback_name,
            )
    except Exception as e:
        logger.exception("huggingface: Error converting decoded PDF document")
        raise ValueError("Unable to convert HuggingFace decoded PDF document") from e

    document_name = _document_name_from_path(value, fallback=fallback_name)
    return value, document_name


class HuggingFaceDatasetInfoError(Exception):
    def __init__(self, status_code):
        super().__init__(f"{status_code}")
        self.status_code = status_code


def get_huggingface_dataset_info(dataset_path, organization_id):
    if not organization_id:
        raise Exception("Organization not found")

    # The organization's own saved Hugging Face key, or no token.
    auth_token = organization_hub_token(organization_id)
    headers = hub_headers(auth_token)
    API_URL = f"https://datasets-server.huggingface.co/info?dataset={dataset_path}"
    response = requests.get(
        API_URL,
        headers=headers,
        timeout=_HUGGINGFACE_DATASET_INFO_TIMEOUT_SECONDS,
    )
    if response.status_code != 200:
        if needs_access_status(response.status_code, auth_token):
            raise HubAccessTokenNeeded()
        raise HuggingFaceDatasetInfoError(response.status_code)
    response = response.json()

    config_keys = list(response.get("dataset_info", {}).keys())
    config_to_splits = {}
    for key in config_keys:
        config_to_splits[key] = list(
            response.get("dataset_info", {}).get(key, {}).get("splits", {}).keys()
        )

    dataset_info = {
        "splits": config_to_splits,
    }

    return dataset_info


HUGGINGFACE_CELL_BULK_BATCH_SIZE = 500
HUGGINGFACE_ROW_CHUNK_SIZE = 500


def _huggingface_cell_id(row_id, column_id):
    """The id of the cell an import writes for one row and column.

    The same on every run of the import, so two runs at the same time cannot
    both insert the cell."""
    return uuid.uuid5(
        uuid.NAMESPACE_URL, f"futureagi:huggingface-cell:{row_id}:{column_id}"
    )


def _row_id_at(rows, index):
    # The keys of rows may be strings after JSON serialization (via Temporal).
    return rows.get(index) or rows.get(str(index))


def _stored_huggingface_cells(rows, indices, column_ids):
    """The cells an earlier run of the import left for these rows, as
    ``(row_id, column_id) -> (cell id, status)``."""
    row_ids = [row_id for i in indices if (row_id := _row_id_at(rows, i))]
    stored: dict[tuple[str, str], tuple[uuid.UUID, str]] = {}
    for cell_id, row_id, column_id, status in Cell.objects.filter(
        row_id__in=row_ids, column_id__in=column_ids
    ).values_list("id", "row_id", "column_id", "status"):
        key = (str(row_id), str(column_id))
        if key not in stored or status != CellStatus.ERROR.value:
            stored[key] = (cell_id, status)
    return stored


def _normalize_huggingface_row(item):
    """Strip whitespace from column names and string values without DataFrame overhead."""
    if not isinstance(item, dict):
        return {}
    return {
        (k.strip() if isinstance(k, str) else str(k).strip()): (
            v.strip() if isinstance(v, str) else v
        )
        for k, v in item.items()
    }


def _extract_row_dict(data_dict):
    """Extract a single row mapping from either a columnar dict or a single-row records list."""
    if isinstance(data_dict, dict):
        return {
            k: (v[0] if isinstance(v, list) and len(v) == 1 else v)
            for k, v in data_dict.items()
        }
    if (
        isinstance(data_dict, (list, tuple))
        and data_dict
        and isinstance(data_dict[0], dict)
    ):
        return data_dict[0]
    return {}


def _build_huggingface_cell_fields(
    row_data, dataset, column, rows, index, usage_scope=None
):
    """Build Cell field values for one (row, column), uploading media when needed.

    ``usage_scope`` is the scheduled activity of the import, which the threads that
    build the cells do not see."""
    col_key = str(column.name)
    value = row_data[col_key] if col_key in row_data else ""
    cell_value_infos = {}
    column_metadata = {}

    def usage_event_id() -> str | None:
        return activity_event_id(
            usage_scope, "huggingface_media", dataset.id, column.id, index
        )

    if column.data_type == DataTypeChoices.IMAGE.value:
        try:
            image_key = f"images/{dataset.id}/{uuid.uuid4()}"
            image_url = upload_image_to_s3(
                value,
                os.getenv("S3_FOR_DATA"),
                image_key,
                org_id=str(dataset.organization_id),
                usage_event_id=usage_event_id(),
            )
            cell_value = image_url
            cell_status = CellStatus.PASS.value
        except ValueError as e:
            logger.exception(f"huggingface: Error uploading image: {str(e)}")
            cell_value = ""
            cell_value_infos["reason"] = str(e)
            cell_status = CellStatus.ERROR.value
        except Exception as e:
            logger.exception(f"huggingface: Error uploading image: {str(e)}")
            cell_value = ""
            cell_value_infos["reason"] = str(e)
            cell_status = CellStatus.ERROR.value

    elif column.data_type == DataTypeChoices.AUDIO.value:
        try:
            audio_key = f"audio/{dataset.id}/{uuid.uuid4()}"
            audio_url, duration = upload_audio_to_s3_duration(
                value,
                os.getenv("S3_FOR_DATA"),
                audio_key,
                org_id=str(dataset.organization_id),
                usage_event_id=usage_event_id(),
            )
            cell_value = audio_url
            cell_status = CellStatus.PASS.value
            if duration:
                column_metadata = {"audio_duration_seconds": duration}
        except Exception as e:
            traceback.print_exc()
            logger.exception(f"huggingface: Error uploading audio: {str(e)}")
            cell_value = ""
            cell_value_infos["reason"] = str(e)
            cell_status = CellStatus.ERROR.value

    elif column.data_type == DataTypeChoices.DOCUMENT.value:
        try:
            document_key = f"documents/{dataset.id}/{uuid.uuid4()}"
            document_input, document_name = _coerce_huggingface_document_for_upload(
                value, fallback_name=f"{column.name}.pdf"
            )
            document_url = upload_document_to_s3(
                document_input,
                bucket_name=os.getenv("S3_FOR_DATA"),
                object_key=document_key,
                org_id=str(dataset.organization_id),
                usage_event_id=usage_event_id(),
            )
            cell_value = document_url
            cell_value_infos["document_url"] = document_url
            cell_value_infos["document_name"] = document_name[:400]
            cell_status = CellStatus.PASS.value
        except Exception as e:
            logger.exception(f"huggingface: Error uploading document: {str(e)}")
            cell_value = ""
            cell_value_infos["reason"] = str(e)
            cell_status = CellStatus.ERROR.value

    else:
        cell_value = str(value)
        cell_status = CellStatus.PASS.value

    row_id = _row_id_at(rows, index)
    return {
        "id": _huggingface_cell_id(row_id, column.id),
        "row_id": row_id,
        "value": cell_value,
        "value_infos": json.dumps(cell_value_infos),
        "column_metadata": column_metadata,
        "status": cell_status,
    }


def _build_huggingface_cell_safe(
    row_data, dataset, column, rows, index, usage_scope=None
):
    try:
        close_old_connections()
        fields = _build_huggingface_cell_fields(
            row_data, dataset, column, rows, index, usage_scope
        )
        return Cell(dataset_id=dataset.id, column_id=column.id, **fields)
    except Exception as e:
        traceback.print_exc()
        logger.exception("huggingface_add_cell_failed", error=str(e))
        return None
    finally:
        close_old_connections()


def _flush_huggingface_cells(cells_to_create):
    if not cells_to_create:
        return
    try:
        # A cell that another run of the same import stored meanwhile stays.
        Cell.objects.bulk_create(
            cells_to_create,
            batch_size=HUGGINGFACE_CELL_BULK_BATCH_SIZE,
            ignore_conflicts=True,
        )
    except Exception as e:
        logger.exception(
            "huggingface_bulk_create_failed",
            cell_count=len(cells_to_create),
            error=str(e),
        )
        for cell in cells_to_create:
            try:
                Cell.objects.create(
                    id=cell.id,
                    dataset_id=cell.dataset_id,
                    column_id=cell.column_id,
                    row_id=cell.row_id,
                    value=cell.value,
                    value_infos=cell.value_infos,
                    column_metadata=cell.column_metadata,
                    status=cell.status,
                )
            except Exception as cell_err:
                logger.exception(
                    "huggingface_single_cell_create_failed",
                    column_id=str(cell.column_id),
                    row_id=str(cell.row_id),
                    error=str(cell_err),
                )


def _cells_stored_as_errors(cells):
    """The cells with a value whose id holds an ERROR cell: a run that failed
    meanwhile stored it first, so the insert left it there."""
    values = {cell.id: cell for cell in cells if cell.status != CellStatus.ERROR.value}
    if not values:
        return []
    errors = Cell.objects.filter(id__in=list(values), status=CellStatus.ERROR.value)
    return [values[cell_id] for cell_id in errors.values_list("id", flat=True)]


def _replace_huggingface_error_cells(cells):
    """Write the cells over the ERROR cells an earlier run stored under their
    ids. A cell that is no longer an error is left as it is."""
    if not cells:
        return
    fields = ["value", "value_infos", "column_metadata", "status", "updated_at"]
    now = timezone.now()
    for cell in cells:
        cell.updated_at = now
    errors = Cell.objects.filter(status=CellStatus.ERROR.value)
    try:
        errors.bulk_update(cells, fields, batch_size=HUGGINGFACE_CELL_BULK_BATCH_SIZE)
    except Exception as e:
        logger.exception(
            "huggingface_bulk_replace_failed", cell_count=len(cells), error=str(e)
        )
        for cell in cells:
            try:
                errors.filter(id=cell.id).update(
                    **{field: getattr(cell, field) for field in fields}
                )
            except Exception as cell_err:
                logger.exception(
                    "huggingface_single_cell_replace_failed",
                    column_id=str(cell.column_id),
                    row_id=str(cell.row_id),
                    error=str(cell_err),
                )


# Function to create cells for dataset imported from huggingface
def process_huggingface_columns(data_dict, dataset_id, column_id, rows, index):
    try:
        close_old_connections()
        row_data = _extract_row_dict(data_dict)
        column = Column.objects.get(id=column_id)
        dataset = Dataset.objects.get(id=dataset_id)
        fields = _build_huggingface_cell_fields(row_data, dataset, column, rows, index)
        Cell.objects.create(dataset=dataset, column=column, **fields)
    except Exception as e:
        traceback.print_exc()
        logger.exception("huggingface_add_cell_failed", error=str(e))
    finally:
        close_old_connections()


# Function to load huggingface dataset and add dataset rows parallely
def _extract_hf_feature_names(hug_dataset: Any) -> set[str]:
    """Return stripped feature names exposed by a loaded HuggingFace dataset, if any."""
    names: set[str] = set()
    column_names = getattr(hug_dataset, "column_names", None)
    if isinstance(column_names, (list, tuple, set)):
        names.update(str(name).strip() for name in column_names if str(name).strip())
    features = getattr(hug_dataset, "features", None)
    if isinstance(features, dict):
        names.update(str(name).strip() for name in features if str(name).strip())
    return names


def _resolve_owned_status_column_ids(
    columns: list[Any],
    imported_column_ids: list[Any] | None,
    feature_names: set[str],
) -> list[Any]:
    """Return column IDs whose status is owned by this HuggingFace import.

    Placeholder cells are still created for every column in ``column_order``; only
    column status transitions are scoped to columns this import actually populates.
    """
    if imported_column_ids is not None:
        owned_set = {str(cid) for cid in imported_column_ids}
        return [col.id for col in columns if str(col.id) in owned_set]
    if feature_names:
        return [
            col.id
            for col in columns
            if str(getattr(col, "name", "")).strip() in feature_names
        ]
    # Load failed before any feature metadata or rows arrived: only update columns
    # that the import view marked RUNNING (or test stubs with no status attribute).
    running = [
        col.id
        for col in columns
        if getattr(col, "status", None) == StatusType.RUNNING.value
    ]
    if running:
        return running
    return [col.id for col in columns if getattr(col, "status", None) is None]


def record_huggingface_import_workflow_id(dataset_id, column_ids, workflow_id) -> None:
    """Persist the Temporal workflow ID on still-RUNNING HF import columns."""
    if not isinstance(workflow_id, str) or not workflow_id.strip() or not column_ids:
        return
    wf_id = workflow_id.strip()
    now = timezone.now()
    cols = list(
        Column.no_workspace_objects.using("default")
        .filter(
            dataset_id=dataset_id,
            id__in=list(column_ids),
            status=StatusType.RUNNING.value,
            deleted=False,
        )
        .order_by("id")
    )
    for col in cols:
        meta = dict(col.metadata) if isinstance(col.metadata, dict) else {}
        meta["active_workflow_id"] = wf_id
        Column.no_workspace_objects.using("default").filter(
            id=col.id,
            status=StatusType.RUNNING.value,
            deleted=False,
        ).update(metadata=meta, updated_at=now)


def _clear_huggingface_workflow_metadata(column_ids) -> None:
    if not column_ids:
        return
    cols = list(
        Column.no_workspace_objects.using("default")
        .filter(id__in=list(column_ids), deleted=False)
        .only("id", "metadata")
    )
    for col in cols:
        if isinstance(col.metadata, dict) and "active_workflow_id" in col.metadata:
            meta = dict(col.metadata)
            meta.pop("active_workflow_id", None)
            Column.no_workspace_objects.using("default").filter(
                id=col.id, deleted=False
            ).update(metadata=meta)


def mark_huggingface_import_columns_failed(
    dataset_id,
    column_order=None,
    imported_column_ids=None,
    rows=None,
):
    """Idempotently settle still-RUNNING HuggingFace import columns on job/dispatch failure."""
    now = timezone.now()
    target_ids = (
        imported_column_ids if imported_column_ids is not None else column_order
    )
    qs = Column.no_workspace_objects.filter(
        dataset_id=dataset_id,
        status=StatusType.RUNNING.value,
        deleted=False,
    )
    if target_ids is not None:
        qs = qs.filter(id__in=list(target_ids))

    row_ids = list(rows.values()) if isinstance(rows, dict) and rows else None
    columns = list(qs)
    for col in columns:
        Cell.no_workspace_objects.filter(
            dataset_id=dataset_id,
            column_id=col.id,
            status=CellStatus.RUNNING.value,
            deleted=False,
            **({"row_id__in": row_ids} if row_ids else {}),
        ).update(
            status=CellStatus.ERROR.value,
            value_infos=json.dumps(
                {"reason": get_error_message("FAILED_TO_GET_DATA_FROM_HUGGINGFACE")}
            ),
            updated_at=now,
        )
        has_pass = Cell.no_workspace_objects.filter(
            dataset_id=dataset_id,
            column_id=col.id,
            status=CellStatus.PASS.value,
            deleted=False,
            row__deleted=False,
            **({"row_id__in": row_ids} if row_ids else {}),
        ).exists()
        target_status = (
            StatusType.PARTIAL_COMPLETED.value if has_pass else StatusType.FAILED.value
        )
        Column.no_workspace_objects.filter(
            id=col.id,
            status=StatusType.RUNNING.value,
            deleted=False,
        ).update(status=target_status, updated_at=now)
    _clear_huggingface_workflow_metadata([col.id for col in columns])


def process_huggingface_dataset(
    dataset_id,
    huggingface_dataset_name,
    huggingface_dataset_config,
    huggingface_dataset_split,
    organization_id,
    num_rows,
    column_order,
    rows,
    imported_column_ids=None,
    revision=None,
):
    """Fill the cells of the rows created for this import.

    Safe to run again for the same rows: a cell that is stored stays as it is, a
    missing one is added and an ERROR one is replaced once its value arrives."""
    columns = None
    seen_feature_names: set[str] = set()
    any_chunk_flushed = False
    submitted_row_indices: set[int] = set()
    final_column_status = StatusType.COMPLETED.value
    try:
        hug_dataset = load_hf_dataset_with_retries(
            huggingface_dataset_name,
            huggingface_dataset_config,
            huggingface_dataset_split,
            organization_id,
            **({"revision": revision} if revision else {}),
        )
        seen_feature_names.update(_extract_hf_feature_names(hug_dataset))
        dataset = Dataset.objects.get(id=dataset_id)
        columns = list(Column.objects.filter(id__in=column_order))
        chunk_rows = 0
        futures: list[Future[Any]] = []
        stored_errors: dict[tuple[str, str], uuid.UUID] = {}
        stored_until = 0

        def _flush_pending_chunk():
            nonlocal any_chunk_flushed, chunk_rows
            chunk_cells = [
                cell for future in futures if (cell := future.result()) is not None
            ]
            futures.clear()
            new_cells, replaced_cells = [], []
            for cell in chunk_cells:
                error_id = stored_errors.get((str(cell.row_id), str(cell.column_id)))
                if error_id is None:
                    new_cells.append(cell)
                else:
                    cell.id = error_id
                    replaced_cells.append(cell)
            _flush_huggingface_cells(new_cells)
            replaced_cells.extend(_cells_stored_as_errors(new_cells))
            _replace_huggingface_error_cells(replaced_cells)
            if chunk_cells:
                any_chunk_flushed = True
            chunk_rows = 0

        usage_scope = scheduled_activity()
        with ThreadPoolExecutor(max_workers=10) as executor:
            try:
                if num_rows > 0:
                    for i, item in enumerate(hug_dataset):
                        if i >= stored_until:
                            stored_until = min(i + HUGGINGFACE_ROW_CHUNK_SIZE, num_rows)
                            stored_cells = _stored_huggingface_cells(
                                rows, range(i, stored_until), column_order
                            )
                            stored_errors.update(
                                (key, cell_id)
                                for key, (cell_id, status) in stored_cells.items()
                                if status == CellStatus.ERROR.value
                            )
                        try:
                            row_data = _normalize_huggingface_row(item)
                            seen_feature_names.update(row_data.keys())
                            row_id = _row_id_at(rows, i)
                            for column in columns:
                                key = (str(row_id), str(column.id))
                                if key in stored_cells and key not in stored_errors:
                                    any_chunk_flushed = True
                                    continue
                                future = executor.submit(
                                    _build_huggingface_cell_safe,
                                    row_data,
                                    dataset,
                                    column,
                                    rows,
                                    i,
                                    usage_scope,
                                )
                                futures.append(future)
                            submitted_row_indices.add(i)
                            chunk_rows += 1
                            if chunk_rows >= HUGGINGFACE_ROW_CHUNK_SIZE:
                                _flush_pending_chunk()
                        except Exception as e:
                            logger.exception(
                                "huggingface_add_row_failed",
                                row_index=i,
                                error=str(e),
                            )
                        if i + 1 >= num_rows:
                            gc.collect()
                            break
            except Exception:
                _flush_pending_chunk()
                raise

            _flush_pending_chunk()
        gc.collect()

    except Exception as e:
        final_column_status = (
            StatusType.PARTIAL_COMPLETED.value
            if any_chunk_flushed
            else StatusType.FAILED.value
        )
        cell_value_infos = {
            "reason": (
                str(e)
                if isinstance(e, HubAccessTokenNeeded)
                else get_error_message("FAILED_TO_GET_DATA_FROM_HUGGINGFACE")
            )
        }
        cell_status = CellStatus.ERROR.value
        if columns is None:
            columns = list(Column.objects.filter(id__in=column_order))
        unreached = [i for i in range(num_rows) if i not in submitted_row_indices]
        stored_cells = {}
        for start in range(0, len(unreached), HUGGINGFACE_ROW_CHUNK_SIZE):
            stored_cells.update(
                _stored_huggingface_cells(
                    rows,
                    unreached[start : start + HUGGINGFACE_ROW_CHUNK_SIZE],
                    column_order,
                )
            )
        # An earlier run may have stored what this one could not read.
        imported = sum(
            status != CellStatus.ERROR.value for _, status in stored_cells.values()
        )
        if imported and imported == len(unreached) * len(columns):
            final_column_status = StatusType.COMPLETED.value
        elif imported:
            final_column_status = StatusType.PARTIAL_COMPLETED.value
        error_cells = []
        for i in unreached:
            row_id = _row_id_at(rows, i)
            for column in columns:
                if (str(row_id), str(column.id)) in stored_cells:
                    continue
                error_cells.append(
                    Cell(
                        id=_huggingface_cell_id(row_id, column.id),
                        dataset_id=dataset_id,
                        column_id=column.id,
                        row_id=row_id,
                        value="",
                        value_infos=json.dumps(cell_value_infos),
                        column_metadata={},
                        status=cell_status,
                    )
                )
        if error_cells:
            _flush_huggingface_cells(error_cells)
        logger.exception(
            "huggingface_dataset_processing_failed",
            partial_write=any_chunk_flushed,
            error=str(e),
        )

    finally:
        status_column_ids = (
            _resolve_owned_status_column_ids(
                columns, imported_column_ids, seen_feature_names
            )
            if columns
            else []
        )
        if status_column_ids:
            Column.objects.filter(id__in=status_column_ids).update(
                status=final_column_status
            )
            if any(isinstance(col, Column) for col in (columns or [])):
                _clear_huggingface_workflow_metadata(status_column_ids)
        gc.collect()
        # insert_embeddings_task.delay(dataset_id=dataset_id, column_ids=column_order)
