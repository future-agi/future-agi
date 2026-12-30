"""Application reads against TrajectDB.

One backend and one path: no routing, shadow read or fallback. An outage
raises. Log lines carry a fingerprint of the statement, never its text or its
values; the client from ``get_trajectdb_client`` adds the OpenTelemetry span.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import structlog

from tfc.utils.sql_fingerprint import error_log_fields, query_log_fields
from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.client import (
    Dialect,
    Role,
    TrajectDbClient,
    TrajectDbQueryResult,
    get_trajectdb_client,
)
from tracer.services.trajectdb.errors import TrajectDbError

logger = structlog.get_logger(__name__)


class TrajectDbQueryService:
    """Runs read-only statements under a request's ``ReadDeadline``.

    Pass the deadline of the request that owns the read. Without one the call
    ends after ``timeout_ms``, or the client's own timeout.
    """

    def __init__(
        self, client: TrajectDbClient | None = None, *, role: Role = "reader"
    ) -> None:
        self._client = client
        self._role = role

    @property
    def client(self) -> TrajectDbClient:
        return self._client or get_trajectdb_client(self._role)

    def execute(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        deadline: ReadDeadline | None = None,
        timeout_ms: int | None = None,
        query_id: str | None = None,
        dialect: Dialect = "clickhouse",
        auth_token: str | None = None,
        database: str | None = None,
        cancellable: bool = True,
        max_response_bytes: int | None = None,
    ) -> TrajectDbQueryResult:
        """Run one SELECT. See ``TrajectDbClient.query`` for the arguments."""
        return self._logged(
            sql,
            lambda: self.client.query(
                sql,
                params,
                deadline=deadline,
                timeout_seconds=None if timeout_ms is None else timeout_ms / 1000,
                query_id=query_id,
                dialect=dialect,
                auth_token=auth_token,
                database=database,
                cancellable=cancellable,
                max_response_bytes=max_response_bytes,
            ),
        )

    def execute_atql(
        self,
        statement: str,
        *,
        deadline: ReadDeadline | None = None,
        timeout_ms: int | None = None,
        query_id: str | None = None,
        dialect: Dialect = "standard",
        auth_token: str | None = None,
        cancellable: bool = True,
        max_response_bytes: int | None = None,
    ) -> TrajectDbQueryResult:
        """Run one ATQL command. See ``TrajectDbClient.atql``."""
        return self._logged(
            statement,
            lambda: self.client.atql(
                statement,
                deadline=deadline,
                timeout_seconds=None if timeout_ms is None else timeout_ms / 1000,
                query_id=query_id,
                dialect=dialect,
                auth_token=auth_token,
                cancellable=cancellable,
                max_response_bytes=max_response_bytes,
            ),
        )

    @staticmethod
    def _logged(
        statement: str, run: Callable[[], TrajectDbQueryResult]
    ) -> TrajectDbQueryResult:
        try:
            result = run()
        except TrajectDbError as error:
            logger.warning(
                "trajectdb_query_failed",
                query_id=error.query_id,
                **query_log_fields(statement),
                **error_log_fields(error),
            )
            raise
        logger.debug(
            "trajectdb_query_completed",
            query_id=result.query_id,
            row_count=result.row_count,
            elapsed_ms=round(result.elapsed_ms, 3),
            **query_log_fields(statement),
        )
        return result


__all__ = ["TrajectDbQueryService"]
