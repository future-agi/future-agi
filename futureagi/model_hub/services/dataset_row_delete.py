"""Delete dataset rows, checked against the number of rows a person confirmed."""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError as RequestValidationError

from model_hub.models.develop_dataset import Cell, Row
from model_hub.services.bounded_dataset_read import (
    BoundedDatasetReadDeadlineExceeded,
    BoundedDatasetReadLimitExceeded,
)
from model_hub.services.dataset_read_columns import readable_columns
from model_hub.services.dataset_row_state import shown_rows
from model_hub.services.dataset_updated_time import mark_dataset_updated

ID_BATCH = 10_000
# Rows may arrive or go between the page's count and the delete: 1% of the
# confirmed number, so an exact match below 100 rows, and never more than this.
MAX_COUNT_DRIFT = 100
UNREADABLE_FILTER = (
    "These filters can't be applied to a delete. Nothing was deleted. "
    "Change the filters, or select the rows one by one."
)


class RowDeleteRefused(Exception):
    """Nothing was deleted; ``message`` says why."""

    def __init__(self, message, *, status=400, code=None):
        super().__init__(message)
        self.message, self.status, self.code = message, status, code


def _rows_word(count):
    return f"{count:,} row{'' if count == 1 else 's'}"


def _has_valid_confirmed_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def check_confirmed_count(confirmed, actual):
    """Refuse a delete of clearly more or fewer rows than were confirmed.

    A client that sends no number is not checked.
    """
    if confirmed is None:
        return
    if abs(actual - confirmed) > min(confirmed // 100, MAX_COUNT_DRIFT):
        raise RowDeleteRefused(
            f"You confirmed {_rows_word(confirmed)}, but this would delete "
            f"{_rows_word(actual)}. Nothing was deleted. Check the rows and "
            "try again.",
            status=409,
            code="row_count_changed",
        )


def shown_row_ids(dataset, selection, *, user_id=None):
    """Ids of the rows the dataset table shows for these filters, search and sort.

    Resolved by the table read's own code, and strictly: a filter that can't be
    applied must never widen a delete. A sort only orders: the table shows rows
    that have no value to sort by last, so they are deleted too. ``user_id`` is
    who "me" is in a filter.
    """
    from model_hub.services.dataset_version_save import (
        SaveError,
        validate_selection_filters,
    )
    from model_hub.views.develop_dataset import GetDatasetTableView

    filters = selection.get("filters") or []
    search = selection.get("search") or {}
    sort = selection.get("sort") or []
    key = search.get("key")
    if (search and not (isinstance(key, str) and key)) or not (
        filters or search or sort
    ):
        # An empty selection would match every row.
        raise RowDeleteRefused(UNREADABLE_FILTER)
    columns = {str(column.id): column for column in readable_columns(dataset)}
    rows = Row.objects.filter(dataset=dataset, deleted=False)
    cells = Cell.objects.filter(
        row__in=rows, column_id__in=list(columns), deleted=False
    )
    errors: list[str] = []
    try:
        # The table reader itself refuses a column it does not know. It takes the
        # value of a filter on a path inside a column as given: check it here too.
        bases = [str(item.get("column_id") or "").split("::", 1)[0] for item in filters]
        validate_selection_filters(
            [
                {**item, "column_id": base}
                for base, item in zip(bases, filters, strict=True)
                if base in columns
            ]
        )
        table = GetDatasetTableView()
        rows, _ = table._matching_rows(
            dataset,
            cells,
            rows,
            filters,
            search,
            errors,
            columns,
            strict=True,
            user_id=user_id,
        )
        if sort:
            rows = table._apply_sorting(cells, rows, sort, errors, columns)
        found = list(rows.order_by().values_list("id", flat=True))
    except BoundedDatasetReadDeadlineExceeded as error:
        raise RowDeleteRefused(
            "This filter took too long on this dataset. Nothing was deleted. Add "
            "a filter that keeps fewer rows, or try again.",
            status=503,
            code="dataset_read_unavailable",
        ) from error
    except BoundedDatasetReadLimitExceeded as error:
        raise RowDeleteRefused(
            f"{error} Nothing was deleted.",
            status=413,
            code="dataset_read_limit_exceeded",
        ) from error
    except (
        SaveError,
        ValueError,
        TypeError,
        OverflowError,
        AttributeError,
        ValidationError,
        RequestValidationError,
    ) as error:
        raise RowDeleteRefused(UNREADABLE_FILTER) from error
    if errors:
        raise RowDeleteRefused(UNREADABLE_FILTER)
    excluded = {str(row_id) for row_id in selection.get("exclude_row_ids") or []}
    return [row_id for row_id in found if str(row_id) not in excluded]


def _check_named(dataset, row_ids, confirmed):
    rows = Row.objects.filter(dataset=dataset, id__in=row_ids)
    live = rows.count()
    if live == len(row_ids):
        return
    # A table of saved rows can name some that were deleted since.
    known = Row.all_objects.filter(dataset=dataset, id__in=row_ids).count()
    if confirmed is None or known != len(row_ids):
        raise RowDeleteRefused("Some row IDs were not found in this dataset")
    if not live:
        raise RowDeleteRefused(
            "These rows are already deleted.", status=409, code="rows_already_deleted"
        )


def delete_dataset_rows(
    dataset,
    *,
    row_ids=(),
    all_rows=False,
    selection=None,
    confirmed_count=None,
    user_id=None,
):
    """Soft-delete rows and their cells, all or nothing. Returns the number.

    ``row_ids`` names the rows, or under ``all_rows`` the rows to keep.
    ``selection`` is the rows a filtered table shows to ``user_id``.
    """
    needs_count = all_rows or selection is not None
    if needs_count and not _has_valid_confirmed_count(confirmed_count):
        raise RowDeleteRefused(
            "Send the number of rows that was confirmed.",
            status=400,
            code="confirmed_count_required",
        )
    named = None
    if selection is not None:
        # Before the transaction: the search helper must not hold its locks.
        named = shown_row_ids(dataset, selection, user_id=user_id)
        check_confirmed_count(confirmed_count, len(named))
    elif not all_rows:
        named = list(row_ids)
        _check_named(dataset, named, confirmed_count)
        check_confirmed_count(confirmed_count, len(named))

    now = timezone.now()
    rows = Row.objects.filter(dataset=dataset, deleted=False)
    with transaction.atomic():
        if named is None:
            # Every row the unfiltered table shows; it hides archived rows.
            target = shown_rows(rows)
            target = target.exclude(id__in=row_ids) if row_ids else target
            check_confirmed_count(confirmed_count, target.count())
            deleted = target.update(deleted=True, deleted_at=now)
        else:
            deleted = sum(
                rows.filter(id__in=named[start : start + ID_BATCH]).update(
                    deleted=True, deleted_at=now
                )
                for start in range(0, len(named), ID_BATCH)
            )
        if named is None or selection is not None:
            # Rows may have come in since the count: what counts is what went.
            check_confirmed_count(confirmed_count, deleted)
        # The cells of exactly these rows, not of a row added meanwhile.
        Cell.objects.filter(
            dataset=dataset,
            row_id__in=Row.all_objects.filter(
                dataset=dataset, deleted=True, deleted_at=now
            )
            .order_by()
            .values("id"),
        ).update(deleted=True, deleted_at=now)
    if deleted:
        mark_dataset_updated(dataset.pk)
    return deleted
