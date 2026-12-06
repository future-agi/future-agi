"""Thread-pool bound for dataset column operations."""

from model_hub.constants import (
    DEFAULT_DATASET_COLUMN_CONCURRENCY,
    MAX_DATASET_COLUMN_CONCURRENCY,
)


def bounded_concurrency(value) -> int:
    """``value`` as a thread-pool size from 1 to the column operation cap.

    Requests are validated, but stored column metadata and jobs already queued
    can still carry a larger value written before the cap, or none at all. A
    value that is not a number uses the default.
    """
    try:
        workers = int(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_DATASET_COLUMN_CONCURRENCY
    return max(1, min(workers, MAX_DATASET_COLUMN_CONCURRENCY))
