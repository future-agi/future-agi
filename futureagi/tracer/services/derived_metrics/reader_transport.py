"""Exclusive TrajectDB adapter used only by reader_lifetime's subprocesses.

No shared pool, retry of a data query, or write. Transport bounds are complemented
by the supervisor's hard wall deadline; a timeout or a closed HTTP response is
never returned as a drain receipt.
"""

import re
import time
from dataclasses import dataclass

from tracer.services.derived_metrics.publication import MetricStore
from tracer.services.derived_metrics.reader_lifetime import (
    IncapableReadLane,
    ReadBudget,
    ReadNotSubmitted,
    ReadReceipt,
)
from tracer.services.private_boundary_log import PrivateBoundaryLogger

private_logger = PrivateBoundaryLogger(__name__)

# A deliberately small compiler subset, not a SQL security boundary or a public
# SQL API. An unknown function or source is refused until separately qualified.
_LOCAL_FUNCTIONS = frozenset(
    {
        "array",
        "avg",
        "cast",
        "coalesce",
        "count",
        "if",
        "max",
        "min",
        "nullif",
        "sum",
        "tuple",
        "todatetime64",
        "tofloat64",
        "tostring",
    }
)
_TERMINAL = "('QueryFinish', 'ExceptionWhileProcessing', 'ExceptionBeforeStart')"


@dataclass(frozen=True, repr=False)
class MetricsReadTransport:
    url: str
    database: str
    # ``MetricStore.identity()`` of the store the pinned manifest names.
    store: tuple[str, ...]
    local_tables: tuple[str, ...]
    api_key: str = ""
    admin_api_key: str = ""

    def _client(self, budget: ReadBudget, seconds: float, *, admin: bool = False):
        from tfc.utils.trajectdb_auth import credential_from
        from tracer.services.trajectdb.client import TrajectDbClient

        control = credential_from(self.admin_api_key, "")
        return TrajectDbClient(
            self.url,
            credential=(admin and control) or credential_from(self.api_key, ""),
            admin_credential=control,
            database=self.database,
            read_only=True,
            timeout_seconds=min(seconds, budget.transport_s),
            connect_timeout_seconds=budget.transport_s,
            pool_size=1,
        )

    def _check_store(self, client) -> None:
        if tuple(MetricStore(client).identity()) != tuple(self.store):
            raise IncapableReadLane("selected metrics store identity changed")

    def _check_local_sql(self, sql: str) -> None:
        # Pyformat parameters are represented as literals for structural
        # validation only. The actual execution uses the client's safe binder.
        import sqlglot
        from sqlglot import exp

        try:
            parsed = sqlglot.parse(
                re.sub(r"%\([a-zA-Z_][a-zA-Z_0-9]*\)s", "NULL", sql), read="clickhouse"
            )
        except sqlglot.errors.ParseError:
            raise IncapableReadLane("unsupported metrics SELECT syntax") from None
        if len(parsed) != 1 or not isinstance(parsed[0], exp.Select | exp.Union):
            raise IncapableReadLane("bounded lane accepts local SELECTs only")
        tree = parsed[0]
        for node in tree.walk():
            if isinstance(node, exp.Command | exp.Into):
                raise IncapableReadLane("unsupported metrics statement")
            # Clauses on UNION branches/subqueries can override transport-owned
            # limits. Formats also change the shape of the reply.
            if node.args.get("settings") or node.args.get("format"):
                raise IncapableReadLane("metrics settings and format are reader-owned")
        for function in tree.find_all(exp.Func):
            # SQLGlot models boolean connectors as Func nodes too. They are not
            # callable functions, and their children are still visited below.
            if isinstance(function, (exp.And, exp.Or)):
                continue
            name = (
                function.name
                if isinstance(function, exp.Anonymous)
                else function.sql_name()
            )
            if name.lower().replace("_", "") not in _LOCAL_FUNCTIONS:
                raise IncapableReadLane("unqualified metrics function")
        for table in tree.find_all(exp.Table):
            if isinstance(table.this, exp.Func):
                raise IncapableReadLane("nonlocal metrics table function")
            if (
                table.catalog
                or table.db not in {"", self.database}
                or table.name not in self.local_tables
            ):
                raise IncapableReadLane("unqualified metrics table")

    def execute(
        self, sql: str, params: dict, receipt: ReadReceipt, budget: ReadBudget
    ) -> list:
        client = self._client(budget, budget.execute_s)
        try:
            try:
                self._check_store(client)
                self._check_local_sql(sql)
            except Exception as exc:
                private_logger.exception("metric_read_preflight_refused", exc)
                # These probes only read the store's identity. No tracked data
                # query was submitted; a completed child can attest that fact.
                raise ReadNotSubmitted(
                    "metrics lane refused before submission"
                ) from None
            return client.query(
                sql,
                params,
                query_id=receipt.query_id,
                timeout_seconds=budget.execute_s,
                max_response_bytes=budget.result_bytes,
            ).rows
        finally:
            client.close()

    def drain(self, receipt: ReadReceipt, budget: ReadBudget) -> bool:
        """Stop the query and require a terminal record of it.

        The data query is never sent again. An empty process list alone cannot
        exclude a delayed submission, so positive evidence of this unique id is
        required. TrajectDB keeps its newest 256 query records in memory: when
        the record is gone, the prepared guard stays for recovery.
        """
        client = self._client(budget, budget.cancel_s, admin=True)
        deadline = time.monotonic() + budget.cancel_s
        tag = f"/* fagi_qid:{receipt.query_id} */"
        store = MetricStore(client, statement_seconds=max(1, int(budget.cancel_s)))
        try:
            self._check_store(client)
            client.kill_query(receipt.query_id)
            while time.monotonic() < deadline:
                ended = store.catalog(
                    "SELECT count() FROM system.query_log "
                    f"WHERE type IN {_TERMINAL} AND startsWith(query, %(tag)s)",
                    {"tag": tag},
                )[0][0]
                if ended and not any(
                    str(text).startswith(tag)
                    for (text,) in store.catalog("SELECT query FROM system.processes")
                ):
                    return True
                time.sleep(min(0.02, max(0, deadline - time.monotonic())))
            return False
        finally:
            client.close()
