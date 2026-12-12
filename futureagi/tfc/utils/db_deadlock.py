"""Recognise a PostgreSQL deadlock abort behind Django's OperationalError.

PostgreSQL aborts one side of a deadlock with SQLSTATE 40P01; the aborted
request's transaction is rolled back, so the request can be retried as is.
"""

DEADLOCK_SQLSTATE = "40P01"

DEADLOCK_RETRY_MESSAGE = (
    "The request conflicted with a concurrent change and nothing was saved. "
    "Please retry."
)
# For requests that commit in steps: only the aborted step was rolled back.
DEADLOCK_PARTIAL_RETRY_MESSAGE = (
    "The request conflicted with a concurrent change and was stopped. Some "
    "items may already be deleted; please retry to delete the rest."
)


def is_deadlock(exc: BaseException | None) -> bool:
    """True if ``exc`` or a driver error it was raised from has SQLSTATE 40P01."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        for attribute in ("sqlstate", "pgcode"):
            if getattr(exc, attribute, None) == DEADLOCK_SQLSTATE:
                return True
        exc = exc.__cause__
    return False
