"""Build bounded dataset CSV files before starting a download."""

from __future__ import annotations

import ast
import csv
import io
import json
import uuid
from collections.abc import Collection, Iterable, Iterator, Sequence
from contextlib import ExitStack
from contextvars import ContextVar
from functools import partial
from tempfile import NamedTemporaryFile
from typing import IO, cast

import structlog
from django.db import (
    InterfaceError,
    OperationalError,
    close_old_connections,
    connection,
)
from django.db.models import Case, IntegerField, Q, QuerySet, Value, When
from django.http import FileResponse
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request

from accounts.models.user import User, uncached_membership_reads
from accounts.stream_access import (
    IncrementalStreamingHttpResponse,
    recheck_access,
    request_access_is_current,
)
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.dataset_csv_asgi import check_csv_disconnect, current_download
from model_hub.services.dataset_row_state import shown_rows
from tfc.constants.roles import OrganizationRoles
from tfc.services.csv_export import sanitize_csv_cell, wants_exact_csv_values

logger = structlog.get_logger(__name__)

DATASET_CSV_EXPORT_CHUNK_SIZE = 1000
DATASET_CSV_EXPORT_MAX_BYTES = 512 * 1024 * 1024
MAX_EXPORT_FILENAME_STEM = 200

_export_format_options: ContextVar[tuple[bool, Collection[uuid.UUID]]] = ContextVar(
    "_export_format_options",
    default=(True, frozenset()),
)

_EXPERIMENT_COLUMN_SOURCES = (
    SourceChoices.EXPERIMENT.value,
    SourceChoices.EXPERIMENT_EVALUATION.value,
    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
)


def export_filename(name: str | None) -> str:
    """Return a header-safe CSV filename derived from a dataset name."""
    cleaned = "".join(
        char for char in (name or "") if ord(char) >= 32 and ord(char) != 127
    ).strip()
    cleaned = cleaned.replace("/", "_").replace("\\", "_").replace('"', "_").strip()
    cleaned = cleaned.lstrip(".").strip()
    if len(cleaned) > MAX_EXPORT_FILENAME_STEM:
        cleaned = cleaned[:MAX_EXPORT_FILENAME_STEM].rstrip(" .")
    return f"{cleaned or 'dataset'}.csv"


def ordered_export_columns_with_types(
    dataset: Dataset,
    *,
    columns_qs: QuerySet[Column] | None = None,
    limit: int | None = None,
) -> list[tuple[uuid.UUID, str, str]]:
    """Return active export ``(column_id, name, data_type)`` tuples in column order."""
    qs = (
        columns_qs
        if columns_qs is not None
        else Column.objects.filter(dataset_id=dataset.id, deleted=False)
    )
    column_order = dataset.column_order or []
    order_cases: list[When] = []
    for idx, col_id in enumerate(column_order):
        try:
            parsed_id = uuid.UUID(str(col_id))
        except (ValueError, TypeError, AttributeError):
            continue
        order_cases.append(When(id=parsed_id, then=Value(idx)))

    if order_cases:
        qs = qs.annotate(
            custom_order=Case(
                *order_cases,
                default=Value(len(column_order)),
                output_field=IntegerField(),
            )
        ).order_by("custom_order", "id")
    else:
        qs = qs.order_by("id")

    if dataset.source != DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value:
        qs = qs.exclude(source__in=_EXPERIMENT_COLUMN_SOURCES)

    if limit is not None:
        qs = qs[:limit]

    return [
        (col_id, col_name, col_data_type)
        for col_id, col_name, col_data_type in qs.values_list("id", "name", "data_type")
    ]


def ordered_export_columns(
    dataset: Dataset,
    *,
    columns_qs: QuerySet[Column] | None = None,
    limit: int | None = None,
) -> list[tuple[uuid.UUID, str]]:
    """Return active export ``(column_id, name)`` pairs in dataset column order."""
    return [
        (col_id, col_name)
        for col_id, col_name, _data_type in ordered_export_columns_with_types(
            dataset, columns_qs=columns_qs, limit=limit
        )
    ]


def _utf8_safe_text(text: str) -> str:
    """Repair valid UTF-16 surrogate pairs and replace lone surrogates for UTF-8."""
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _parse_persona_payload(text: str) -> str:
    """Format PERSONA JSON or legacy Python dict repr strings cleanly as UTF-8 JSON."""
    stripped = text.strip()
    if not stripped.startswith("{"):
        return text
    parsed: object
    try:
        parsed = json.loads(stripped)
    except ValueError:
        try:
            parsed = ast.literal_eval(stripped)
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            return text
    if isinstance(parsed, (dict, list)):
        try:
            return _utf8_safe_text(json.dumps(parsed, ensure_ascii=False))
        except (TypeError, ValueError):
            return _utf8_safe_text(text)
    return text


def _format_csv_cell_value(
    value: object,
    *,
    cell_status: str | None,
    is_persona: bool,
    sanitize_cells: bool,
) -> str:
    if cell_status == CellStatus.ERROR.value or value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    if is_persona:
        text = _parse_persona_payload(text)
    text = _utf8_safe_text(text)
    if sanitize_cells:
        return _utf8_safe_text(str(sanitize_csv_cell(text)))
    return text


def _encode_csv_row(values: Sequence[str]) -> bytes:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerow(values)
    return _utf8_safe_text(buf.getvalue()).encode("utf-8")


def _fetch_csv_batch(
    dataset: Dataset,
    column_ids: Sequence[uuid.UUID],
    last_cursor: tuple[int, uuid.UUID] | None,
    batch_size: int,
    *,
    sanitize_cells: bool | None = None,
    persona_column_ids: Collection[uuid.UUID] | None = None,
) -> tuple[bytes | None, tuple[int, uuid.UUID] | None, bool]:
    """Fetch and encode one keyset-paginated batch of dataset rows."""
    ctx_sanitize, ctx_persona_ids = _export_format_options.get()
    effective_sanitize = ctx_sanitize if sanitize_cells is None else sanitize_cells
    effective_persona_ids = (
        ctx_persona_ids if persona_column_ids is None else persona_column_ids
    )
    batch_qs = shown_rows(Row.objects.filter(dataset=dataset, deleted=False))
    if last_cursor is not None:
        last_order, last_id = last_cursor
        batch_qs = batch_qs.filter(
            Q(order__gt=last_order) | Q(order=last_order, id__gt=last_id)
        )
    batch_rows = batch_qs.order_by("order", "id").values_list("id", "order")
    row_batch: list[tuple[uuid.UUID, int]] = [
        (row_id, row_order) for row_id, row_order in batch_rows[:batch_size]
    ]
    if not row_batch:
        return None, last_cursor, False

    row_ids = [row_id for row_id, _row_order in row_batch]
    cells_qs = Cell.objects.filter(
        row_id__in=row_ids,
        column_id__in=column_ids,
        deleted=False,
    ).values_list("row_id", "column_id", "value", "status")
    cell_values: dict[tuple[uuid.UUID, uuid.UUID], str] = {
        (row_id, column_id): _format_csv_cell_value(
            value,
            cell_status=cell_status,
            is_persona=column_id in effective_persona_ids,
            sanitize_cells=effective_sanitize,
        )
        for row_id, column_id, value, cell_status in cells_qs
    }

    chunk_buf = io.StringIO()
    writer = csv.writer(chunk_buf, lineterminator="\n")
    for row_id in row_ids:
        writer.writerow(
            [cell_values.get((row_id, col_id), "") for col_id in column_ids]
        )

    last_row_id, last_row_order = row_batch[-1]
    next_cursor = (last_row_order, last_row_id)
    has_more = len(row_batch) == batch_size
    return _utf8_safe_text(chunk_buf.getvalue()).encode("utf-8"), next_cursor, has_more


def stream_dataset_csv_chunks(
    dataset: Dataset,
    columns: Sequence[tuple[uuid.UUID, str]],
    *,
    chunk_size: int | None = None,
    sanitize_cells: bool = True,
    persona_column_ids: Collection[uuid.UUID] | None = None,
) -> Iterator[bytes]:
    """Yield the header and one keyset page at a time to the file writer."""
    batch_size = DATASET_CSV_EXPORT_CHUNK_SIZE if chunk_size is None else chunk_size
    if batch_size <= 0:
        raise ValueError("chunk_size must be positive")

    if not columns:
        yield b"\n"
        return

    persona_ids = frozenset(persona_column_ids or ())
    column_ids = [col_id for col_id, _col_name in columns]
    headers = [
        _utf8_safe_text(str(sanitize_csv_cell(col_name)))
        if sanitize_cells
        else _utf8_safe_text(col_name)
        for _col_id, col_name in columns
    ]
    yield _encode_csv_row(headers)

    token = _export_format_options.set((sanitize_cells, persona_ids))
    try:
        cursor: tuple[int, uuid.UUID] | None = None
        has_more = True
        while has_more:
            check_csv_disconnect()
            chunk, cursor, has_more = _fetch_csv_batch(
                dataset, column_ids, cursor, batch_size
            )
            check_csv_disconnect()
            if chunk is None:
                break
            yield chunk
    finally:
        _export_format_options.reset(token)


class DatasetCSVTooLarge(Exception):
    """The encoded CSV would exceed the per-download disk budget."""


def _write_dataset_csv(
    dataset: Dataset,
    output: IO[bytes],
    *,
    sanitize_cells: bool = True,
) -> None:
    column_specs = ordered_export_columns_with_types(dataset)
    columns = [(col_id, col_name) for col_id, col_name, _ in column_specs]
    persona_column_ids = frozenset(
        col_id
        for col_id, _col_name, data_type in column_specs
        if data_type == DataTypeChoices.PERSONA.value
    )
    for chunk in stream_dataset_csv_chunks(
        dataset,
        columns,
        sanitize_cells=sanitize_cells,
        persona_column_ids=persona_column_ids,
    ):
        if output.tell() + len(chunk) > DATASET_CSV_EXPORT_MAX_BYTES:
            raise DatasetCSVTooLarge
        if output.write(chunk) != len(chunk):
            raise OSError("Incomplete CSV write")
    output.flush()
    output.seek(0)


def _download_access_is_current(request: Request, dataset: Dataset) -> bool:
    workspace = getattr(request, "workspace", None)
    # A scoped lookup with no workspace requires organization-wide access.
    with uncached_membership_reads():
        if request_access_is_current(
            request, dataset.organization_id, every_workspace=workspace is None
        ):
            return True

    # can_access_workspace requires an organization membership. Legacy owners
    # predate both membership tables. Even a removed or inactive row rules out
    # this fallback, and the account and role must still match on each read.
    if workspace is None or workspace.organization_id != dataset.organization_id:
        return False
    user_id = request.user.pk
    if user_id is None:
        return False
    return User.objects.filter(
        pk=user_id,
        is_active=True,
        organization_id=dataset.organization_id,
        organization_role=OrganizationRoles.OWNER,
        organization_memberships__isnull=True,
        workspace_memberships__isnull=True,
    ).exists()


class DatasetCSVFileResponse(FileResponse, IncrementalStreamingHttpResponse):
    """Serve a finished file with live access checks under WSGI and ASGI."""

    def __init__(self, request: Request, dataset: Dataset) -> None:
        still_allowed = partial(_download_access_is_current, request, dataset)
        if not still_allowed():
            raise PermissionDenied()
        check_csv_disconnect()
        with ExitStack() as cleanup:
            output = cleanup.enter_context(
                NamedTemporaryFile(suffix=".csv", delete=True)
            )
            download_state = current_download.get()
            if download_state is not None:
                download_state.track(output)
            try:
                _write_dataset_csv(
                    dataset,
                    output,
                    sanitize_cells=not wants_exact_csv_values(request),
                )
                check_csv_disconnect()
                if not still_allowed():
                    raise PermissionDenied()
                check_csv_disconnect()
            except (OperationalError, InterfaceError):
                _close_broken_db_connection(dataset.id)
                raise

            super().__init__(
                output,
                as_attachment=True,
                filename=export_filename(dataset.name),
                content_type="text/csv",
            )
            guarded = recheck_access(
                cast(Iterable[bytes], self.streaming_content), still_allowed
            )

            def download() -> Iterator[bytes]:
                try:
                    yield from terminate_csv_stream_on_error(
                        guarded, dataset_id=dataset.id
                    )
                finally:
                    output.close()

            # Keep the file headers and close hook. Replacing the iterator
            # prevents a WSGI file wrapper from bypassing membership checks.
            self.streaming_content = download()
            cleanup.pop_all()


def _close_broken_db_connection(dataset_id: uuid.UUID | str) -> None:
    try:
        if not connection.in_atomic_block:
            close_old_connections()
            connection.close()
    except Exception:
        logger.warning(
            "dataset_csv_export_db_close_failed",
            dataset_id=str(dataset_id),
            exc_info=True,
        )


def terminate_csv_stream_on_error(
    chunks: Iterable[bytes],
    *,
    dataset_id: uuid.UUID | str,
) -> Iterator[bytes]:
    """Stop a file transfer on a read or access-check error after headers.

    Only the completed file passes through this guard. Build errors must
    reach the view while it can still return a JSON error response.
    """
    source = iter(chunks)
    try:
        while True:
            try:
                chunk = next(source)
            except StopIteration:
                return
            except (OperationalError, InterfaceError):
                logger.exception(
                    "dataset_csv_export_stream_db_failed",
                    dataset_id=str(dataset_id),
                )
                _close_broken_db_connection(dataset_id)
                # Re-raising to abort the chunked response requires granian
                # >= 2.8.6 (emmett-framework/granian#949); on 2.8.3 an
                # unhandled mid-stream exception leaves the socket silent
                # until client timeout.
                return
            except Exception:
                logger.exception(
                    "dataset_csv_export_stream_failed",
                    dataset_id=str(dataset_id),
                )
                return
            yield chunk
    finally:
        close = getattr(source, "close", None)
        if callable(close):
            close()
