"""One request-owned wall deadline for interactive trace/span list actions."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from functools import partial, wraps
from typing import Any

import structlog
from django.db import (
    DEFAULT_DB_ALIAS,
    DatabaseError,
    connection,
    connections,
    transaction,
)
from rest_framework import status

from tracer.services.postgres_read_policy import (
    ApplicationPostgresReadError,
    application_postgres_reads,
)
from tracer.services.read_deadlines.read_deadline import (
    ReadDeadline,
    ReadDeadlineExceeded,
)

logger = structlog.get_logger(__name__)


@contextmanager
def bounded_list_postgres_reads(
    deadline: ReadDeadline, page_read_alias: str | None = None
):
    """Keep request checks separate from PostgreSQL execution.

    Releases each PostgreSQL statement transaction immediately when not already
    inside an outer transaction so list views never hold a database transaction
    open while waiting on telemetry queries or response formatting.

    Statements are uncapped unless ``page_read_alias`` names the connection
    the page read is routed to: each statement there is then stopped at what
    is left of ``deadline``, recomputed when it is sent. On ``default`` that
    is this same scope; another alias gets a read-only scope of its own.
    """

    def remaining_ms() -> int:
        return deadline.remaining_ms(floor_ms=1)

    try:
        with ExitStack() as scopes:
            scopes.enter_context(
                application_postgres_reads(
                    connection=connection,
                    atomic=transaction.atomic,
                    check_request=remaining_ms,
                    statement_timeout_ms=(
                        remaining_ms if page_read_alias == DEFAULT_DB_ALIAS else None
                    ),
                    release_after_statement=True,
                )
            )
            if page_read_alias is not None and page_read_alias != DEFAULT_DB_ALIAS:
                scopes.enter_context(
                    application_postgres_reads(
                        connection=connections[page_read_alias],
                        atomic=partial(transaction.atomic, using=page_read_alias),
                        check_request=remaining_ms,
                        statement_timeout_ms=remaining_ms,
                        read_only=True,
                        release_after_statement=True,
                    )
                )
            yield
    except DatabaseError as exc:
        raise ApplicationPostgresReadError("List PostgreSQL read unavailable") from exc


def bounded_list_request(
    *,
    wall_ms: int,
    resource: str,
    unavailable_message: str,
    on_unavailable: Callable[[Any, str, Exception | None], None] | None = None,
    page_read_alias: Callable[[Any], str] | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Own one list wall across ORM scope, telemetry reads, and formatting.

    ``page_read_alias``, given the view, names the connection its page read is
    routed to; that read is then capped at the wall
    (``bounded_list_postgres_reads``).
    """

    if wall_ms <= 0:
        raise ValueError("list request wall must be positive")

    def decorate(view_method):
        @wraps(view_method)
        def wrapped(view, request, *args, **kwargs):
            # Bounded export actions already own a wall before delegating to a
            # list action. Reuse it instead of resetting the clock.
            deadline = kwargs.get("read_deadline")
            if deadline is None:
                deadline = ReadDeadline.start(wall_ms)
                kwargs["read_deadline"] = deadline

            scope_error = None
            try:
                # Only an action that names its page read's connection passes
                # it, so every other action's scope is set up as before.
                scope_kwargs: dict[str, Any] = {}
                if page_read_alias is not None:
                    scope_kwargs["page_read_alias"] = page_read_alias(view)
                with bounded_list_postgres_reads(deadline, **scope_kwargs):
                    response = view_method(view, request, *args, **kwargs)
            except (ReadDeadlineExceeded, DatabaseError) as exc:
                logger.warning(
                    "observe_list_request_read_unavailable",
                    resource=resource,
                    error_type=type(exc).__name__,
                )
                scope_error = exc
                response = view._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    unavailable_message,
                    code="service_unavailable",
                )

            # Scope restoration can replace even an error response. Report
            # only the outcome that will actually leave this boundary. An
            # export's page read is internal: the export decides what its
            # caller receives (a later page's 503 becomes a truncated CSV)
            # and logs that itself, so it is not a list-route outcome.
            if (
                on_unavailable is not None
                and not kwargs.get("bounded_export")
                and getattr(response, "status_code", None)
                == status.HTTP_503_SERVICE_UNAVAILABLE
            ):
                on_unavailable(view, resource, scope_error)
            return response

        # Preserve the historical one-hop inspection escape hatch. The real
        # closure still invokes ``view_method`` (including validated_request),
        # while direct unit callers and inspect.unwrap retain their old target.
        wrapped.__wrapped__ = getattr(view_method, "__wrapped__", view_method)
        return wrapped

    return decorate


__all__ = [
    "bounded_list_postgres_reads",
    "bounded_list_request",
]
