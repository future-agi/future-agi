"""TrajectDB vector adapter used by Future AGI's core embedding stores.

TrajectDB exposes its ClickHouse-compatible HTTP endpoint on port 4318.  This
module deliberately uses that endpoint directly.  Reads are parameterized and
read-only, while writes use bounded JSONEachRow batches.  Vector tables are
append-only ReplacingMergeTree tables.  A delete is represented by a newer
``is_deleted`` row, which keeps lifecycle operations safe on TrajectDB custom
tables where ALTER TABLE mutations are expensive and unsupported by policy.
"""
from __future__ import annotations

import json
import os
import re
import ssl
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

try:
    import requests
except ImportError:  # pragma: no cover - tiny stdlib fallback for smoke tooling
    import urllib.error
    import urllib.parse
    import urllib.request

    class _Response:
        def __init__(self, raw):
            self.status_code = raw.status
            self.text = raw.read().decode("utf-8")
        def json(self):
            return json.loads(self.text)

    class _Session:
        def __init__(self):
            self.verify: bool | str = True

        def post(self, url, *, params=None, data=None, headers=None, timeout=None):
            encoded = urllib.parse.urlencode(params or {})
            request = urllib.request.Request(url + ("?" + encoded if encoded else ""), data=data if isinstance(data, bytes) else str(data).encode(), headers=headers or {}, method="POST")
            context = None
            if isinstance(self.verify, str) and self.verify:
                context = ssl.create_default_context(cafile=self.verify)
            elif self.verify is False:
                context = ssl._create_unverified_context()
            try:
                return _Response(urllib.request.urlopen(request, timeout=timeout, context=context))
            except urllib.error.HTTPError as exc:
                return _Response(exc)
        def close(self):
            return None

    class _Requests:  # matches the small surface used by this adapter
        Session = _Session

    requests = _Requests()

try:
    from django.conf import settings
except Exception:  # pragma: no cover - importable in worker/unit contexts
    settings = None

try:
    import structlog

    logger = structlog.get_logger(__name__)
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger(__name__)

_VECTOR_READ_TIMEOUT_SECONDS = 9.5
_MAX_WRITE_BYTES = 3_500_000
_MAX_WRITE_ROWS = 5_000
_VERSION_LOCK = threading.Lock()
_LAST_VERSION = 0
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*):([A-Za-z0-9_()]+)\}")
_LEGACY_PLACEHOLDER = re.compile(r"%\(([A-Za-z_][A-Za-z0-9_]*)\)s")

# Schemas are intentionally explicit.  In particular, none of these uses the
# old ClickHouse Nested(key,value) metadata columns.
_TABLE_SCHEMAS: dict[str, tuple[tuple[str, str], ...]] = {
    "feedbacks": (
        ("organization_id", "String"), ("eval_id", "String"),
        ("item_key", "String"), ("id", "String"), ("workspace_id", "String"),
        ("feedback_id", "String"), ("feedback_revision", "String"),
        ("feedback_input", "String"), ("item_id", "String"),
        ("input_type", "String"), ("vector_dim", "UInt16"),
        ("vector", "Array(Float32)"), ("metadata_json", "String"),
        ("_version", "Int64"), ("is_deleted", "UInt8"),
    ),
    "ground_truths": (
        ("organization_id", "String"), ("workspace_id", "String"),
        ("eval_id", "String"), ("column_name", "String"),
        ("item_id", "String"), ("id", "String"), ("input_type", "String"),
        ("vector_dim", "UInt16"), ("vector", "Array(Float32)"),
        ("metadata_json", "String"), ("_version", "Int64"),
        ("is_deleted", "UInt8"),
    ),
    "syn": (
        ("organization_id", "String"), ("eval_id", "String"),
        ("file_id", "String"), ("chunk_id", "String"), ("id", "String"),
        ("item_id", "String"), ("source_dataset_id", "String"),
        ("chunk_text", "String"), ("vector", "Array(Float32)"),
        ("metadata_json", "String"), ("_version", "Int64"),
        ("is_deleted", "UInt8"),
    ),
    "dataset_embeddings": (
        ("organization_id", "String"), ("dataset_id", "String"),
        ("cell_id", "String"), ("id", "String"), ("input_type", "String"),
        ("vector_dim", "UInt16"), ("vector", "Array(Float32)"),
        ("media_url", "String"), ("processed_timestamp", "String"),
        ("metadata_json", "String"), ("_version", "Int64"),
        ("is_deleted", "UInt8"),
    ),
}

_ORDER_KEYS = {
    "feedbacks": "(organization_id, eval_id, item_key)",
    "ground_truths": "(organization_id, workspace_id, eval_id, column_name, item_id)",
    "syn": "(organization_id, eval_id, file_id, chunk_id)",
    "dataset_embeddings": "(organization_id, dataset_id, cell_id)",
}

# What a row holds of the customer's content. A lookup leaves it out: TrajectDB
# reads a selected column of every row the scope matches, whatever the LIMIT. A
# delete row holds none of it.
_CONTENT_DEFAULTS = {
    "vector": [], "vector_dim": 0, "metadata_json": "{}", "chunk_text": "", "media_url": "",
}

# TrajectDB has no vector index for a table of our own, so a search reads every
# vector in its scope. It needs about 26 bytes of query memory for each number, so
# the scope is read in ranges of the sort key of this many numbers (some 65 MB), a
# few at a time. One statement over 55,000 vectors of 384 fails at 512 MB.
_SCAN_NUMBERS = 2_500_000
# One search owns one admission slot at a time. A per-search fanout of four
# multiplied by four concurrent searches used to make all workers wait on the
# same four-slot semaphore until their admission deadlines expired.
_SCAN_WORKERS = 1
_SCAN_SAMPLES_PER_RANGE = 16
_SEARCH_DEADLINE_SECONDS = 30.0
_MAX_TOP_K = 10_000
_HYDRATE_ROWS = 200
_MEMORY_LIMIT = "Code: 241"


def _scope_constrains_column(scope: str, column: str) -> bool:
    return bool(
        re.search(
            rf"\b{re.escape(column)}\b\s*(?:=|!=|<=|>=|<|>|IN\b|NOT\s+IN\b|LIKE\b)",
            scope,
            re.IGNORECASE,
        )
    )


def _partition_clause(bounds: tuple[tuple[str, str | None, str | None], ...]) -> tuple[str, dict[str, str]]:
    clauses: list[str] = []
    params: dict[str, str] = {}
    for index, (column, low, high) in enumerate(bounds):
        if low is not None:
            name = f"__scan_low_{index}"
            clauses.append(f"{column} >= {{{name}:String}}")
            params[name] = low
        if high is not None:
            name = f"__scan_high_{index}"
            clauses.append(f"{column} < {{{name}:String}}")
            params[name] = high
    return " AND ".join(clauses), params


def _partition_values(
    execute_read,
    *,
    table_name: str,
    column: str,
    scope: str,
    params: Mapping[str, Any],
    bounds: tuple[tuple[str, str | None, str | None], ...],
) -> list[str]:
    clause, bound = _partition_clause(bounds)
    where = f"{scope} AND {clause}" if clause else scope
    rows = execute_read(
        f"SELECT DISTINCT {column} FROM {table_name} WHERE {where} ORDER BY {column}",
        {**params, **bound},
    )
    return sorted({str(row[0]) for row in rows if row and row[0] is not None})


def _partition_count(
    execute_read,
    *,
    table_name: str,
    scope: str,
    params: Mapping[str, Any],
    bounds: tuple[tuple[str, str | None, str | None], ...],
) -> int:
    clause, bound = _partition_clause(bounds)
    where = f"{scope} AND {clause}" if clause else scope
    rows = execute_read(f"SELECT count() FROM {table_name} WHERE {where}", {**params, **bound})
    return int(rows[0][0]) if rows else 0


def _bounded_partitions(
    execute_read,
    *,
    table_name: str,
    scope: str,
    params: Mapping[str, Any],
    total: int,
    size: int,
) -> list[tuple[tuple[str, str | None, str | None], ...]]:
    """Build disjoint keyset ranges over every unconstrained sort column.

    ``syn`` is ordered by organization, eval, file and chunk. Restricting only
    the final chunk column is unsafe because thousands of files commonly share
    ``chunk_id='0'``. We first split on the earliest unconstrained sort column
    with useful cardinality, then recursively split oversized ranges on the
    later columns. ``id`` is the final fallback when a single sort-key value
    still contains more rows than the budget.
    """
    if total <= size:
        return [()]
    candidates = [
        column
        for column in _sort_columns(table_name)
        if not _scope_constrains_column(scope, column)
    ]
    if not _scope_constrains_column(scope, "id"):
        candidates.append("id")

    def split(
        bounds: tuple[tuple[str, str | None, str | None], ...],
        remaining: list[str],
        count: int,
    ) -> list[tuple[tuple[str, str | None, str | None], ...]]:
        if count <= size:
            return [bounds]
        for position, column in enumerate(remaining):
            values = _partition_values(
                execute_read,
                table_name=table_name,
                column=column,
                scope=scope,
                params=params,
                bounds=bounds,
            )
            if len(values) <= 1:
                continue
            groups = min(len(values), max(2, (count + size - 1) // size))
            width = max(1, (len(values) + groups - 1) // groups)
            result: list[tuple[tuple[str, str | None, str | None], ...]] = []
            for start in range(0, len(values), width):
                stop = min(len(values), start + width)
                child = bounds + ((column, values[start], values[stop] if stop < len(values) else None),)
                child_count = _partition_count(
                    execute_read,
                    table_name=table_name,
                    scope=scope,
                    params=params,
                    bounds=child,
                )
                result.extend(split(child, remaining[position + 1 :], child_count))
            if result:
                return result
        # Every candidate had one value. There is no safe way to reduce this
        # keyset further without reading the rows, so keep one range and let the
        # memory-limit retry choose a smaller plan if the server rejects it.
        return [bounds]

    return split((), candidates, total)


def _bounded_nearest(
    execute_read,
    *,
    table_name: str,
    key: str,
    scope: str,
    params: Mapping[str, Any],
    top_k: int,
    dim: int,
    select: str,
) -> list[tuple[Any, ...]]:
    """Run a vector scan in dimension-sized ranges.

    ``cosineDistance`` materializes the vectors selected by a statement.  A
    single ``ORDER BY`` over a tenant can therefore exceed TrajectDB's per
    query limit even when its final result is small.  Keep each statement to a
    bounded number of scalar values and merge the small candidate sets here.
    ``execute_read`` is deliberately injected so the legacy AgentHub stores
    use the same protection as the main vector adapter.
    """
    deadline = time.monotonic() + _SEARCH_DEADLINE_SECONDS
    counted = execute_read(f"SELECT count() FROM {table_name} WHERE {scope}", params)
    total = int(counted[0][0]) if counted else 0
    if not total:
        return []

    def read(bounds: tuple[tuple[str, str | None, str | None], ...]) -> list[tuple[Any, ...]]:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"the search of {table_name} took over {_SEARCH_DEADLINE_SECONDS:.0f}s")
        bound = {**params, "top_k": top_k}
        sql = select
        partition, partition_params = _partition_clause(bounds)
        if partition:
            sql = f"{sql} AND {partition}"
            bound.update(partition_params)
        return execute_read(f"{sql} ORDER BY distance ASC LIMIT {{top_k:UInt32}}", bound)

    for share in (1, 4, 16):
        ranges = _bounded_partitions(
            execute_read,
            table_name=table_name,
            scope=scope,
            params=params,
            total=total,
            size=max(1, _SCAN_NUMBERS // max(1, dim) // share),
        )
        try:
            if len(ranges) == 1:
                return read(ranges[0])
            if _SCAN_WORKERS <= 1:
                return [row for bounds in ranges for row in read(bounds)]
            with ThreadPoolExecutor(max_workers=_SCAN_WORKERS) as pool:
                return [row for rows in pool.map(read, ranges) for row in rows]
        except Exception as exc:
            if _MEMORY_LIMIT not in str(exc) or share == 16:
                raise
    return []


def bounded_vector_search(
    execute_read,
    *,
    table_name: str,
    key: str,
    query_vector: list[float],
    scope: str,
    params: Mapping[str, Any],
    top_k: int,
    select: str,
) -> list[tuple[Any, ...]]:
    """Public bounded-scan entry point for custom vector table adapters."""
    rows = _bounded_nearest(
        execute_read,
        table_name=table_name,
        key=key,
        scope=scope,
        params=params,
        top_k=min(int(top_k), _MAX_TOP_K),
        dim=len(query_vector),
        select=select,
    )
    # Each range applies its own LIMIT. Merge those candidate lists before
    # returning so callers receive the true nearest global top-k.
    return sorted(rows, key=lambda row: float(row[-1] if row[-1] is not None else 1.0))[: min(int(top_k), _MAX_TOP_K)]


def _bounded_ranges(
    execute_read,
    *,
    table_name: str,
    key: str,
    scope: str,
    params: Mapping[str, Any],
    total: int,
    size: int,
) -> list[tuple[tuple[str, str | None, str | None], ...]]:
    # Keep this compatibility helper for callers that used the old one-column
    # API, while making its plan use every unconstrained sort-key column. The
    # ``key`` argument remains accepted because older callers still provide it.
    _ = key
    return _bounded_partitions(
        execute_read,
        table_name=table_name,
        scope=scope,
        params=params,
        total=total,
        size=size,
    )


def _next_version() -> int:
    global _LAST_VERSION
    with _VERSION_LOCK:
        now = time.time_ns()
        _LAST_VERSION = max(now, _LAST_VERSION + 1)
        return _LAST_VERSION


def _safe_identifier(value: str) -> str:
    value = str(value)
    if not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"Unsafe TrajectDB table identifier: {value!r}")
    return value


def _setting(name: str, default: Any = None) -> Any:
    configured = None
    if settings is not None:
        try:
            configured = getattr(settings, "TRAJECTDB", None)
        except Exception:
            configured = None
    if isinstance(configured, Mapping):
        for key in (f"TRAJECTDB_{name.upper()}", name, name.upper(), name.lower()):
            if key in configured and configured[key] not in (None, ""):
                return configured[key]
    elif configured is not None:
        for key in (name, name.upper(), name.lower()):
            value = getattr(configured, key, None)
            if value not in (None, ""):
                return value
    return os.getenv(f"TRAJECTDB_{name.upper()}", default)


def get_trajectdb_config() -> dict[str, Any]:
    url = str(_setting("url", "http://trajectdb:4318")).rstrip("/")
    # A configured URL may include the ClickHouse endpoint path.  The adapter
    # always posts SQL to the root endpoint, as required by v1.14.2.
    if url.endswith("/query"):
        url = url[:-6]
    # A mounted key file wins over the plain key, as for ``TrajectDbClient``.
    key_file = str(_setting("api_key_file", "") or "").strip()
    if key_file:
        with open(key_file, encoding="utf-8") as mounted:
            api_key = mounted.read().strip()
    else:
        api_key = str(_setting("api_key", "") or "")
    return {
        "url": url or "http://trajectdb:4318",
        "api_key": api_key,
        "database": str(_setting("database", "default") or "default"),
        "ca_cert": str(_setting("ca_cert", "") or ""),
    }


def _table_schema(table_name: str) -> tuple[tuple[str, str], ...]:
    return _TABLE_SCHEMAS.get(
        table_name,
        (
            ("organization_id", "String"), ("eval_id", "String"),
            ("item_key", "String"), ("id", "String"),
            ("input_type", "String"), ("vector_dim", "UInt16"),
            ("vector", "Array(Float32)"), ("metadata_json", "String"),
            ("_version", "Int64"), ("is_deleted", "UInt8"),
        ),
    )


def _schema_columns(table_name: str) -> list[str]:
    return [name for name, _ in _table_schema(table_name)]


def _lookup_columns(table_name: str) -> list[str]:
    return [name for name in _schema_columns(table_name) if name not in _CONTENT_DEFAULTS]


def _sort_columns(table_name: str) -> list[str]:
    return _ORDER_KEYS.get(table_name, "(organization_id, eval_id, item_key)").strip("()").split(", ")


def _sort_key(table_name: str, row: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(str(row.get(column) or "") for column in _sort_columns(table_name))


def _ddl(table_name: str) -> str:
    table_name = _safe_identifier(table_name)
    columns = ",\n    ".join(f"{name} {type_}" for name, type_ in _table_schema(table_name))
    order = _ORDER_KEYS.get(table_name, "(organization_id, eval_id, item_key)")
    index = ",\n    INDEX idx_syn_chunk_text chunk_text TYPE text GRANULARITY 1" if table_name == "syn" else ""
    return (
        f"CREATE TABLE IF NOT EXISTS {table_name} (\n    {columns}{index}\n) "
        f"ENGINE = ReplacingMergeTree(_version, is_deleted) ORDER BY {order} "
        "SETTINGS allow_experimental_replacing_merge_with_cleanup = 1"
    )


def _infer_type(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return "Array(String)"
    if isinstance(value, bool):
        return "UInt8"
    if isinstance(value, int):
        return "Int64"
    if isinstance(value, float):
        return "Float64"
    return "String"


def _normalize_sql(query: str, params: Mapping[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """Convert legacy clickhouse-driver placeholders to TrajectDB params."""
    params = dict(params or {})

    def replace_legacy(match: re.Match[str]) -> str:
        key = match.group(1)
        return "{" + key + ":" + _infer_type(params.get(key)) + "}"

    query = _LEGACY_PLACEHOLDER.sub(replace_legacy, query)
    # TrajectDB's ClickHouse endpoint accepts query params named param_<name>.
    return query, params


# What the server unescapes in the text of a scalar ``param_<name>``.
_PARAM_ESCAPES = str.maketrans(
    {
        "\\": "\\\\", "'": "\\'", "\n": "\\n", "\t": "\\t",
        "\r": "\\r", "\0": "\\0", "\b": "\\b", "\f": "\\f",
    }
)


def _param_text(value: Any) -> str:
    """``value`` as a ``param_<name>`` that the server reads back unchanged.

    A list is an array literal, whose JSON escapes the server reads. The text of
    a scalar has no quotes around it but is unescaped all the same: sent as it
    is, the id ``a\\b`` arrives as ``a`` and a backspace, and finds no row.
    """
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, default=_json_default)
    return str(value).translate(_PARAM_ESCAPES)


# The whole request line, encoded, has to fit in 8 KiB; a longer one is HTTP 414.
_MAX_URL_LIST_CHARS = 2_000


def _text_array_literal(values: Iterable[Any]) -> str:
    """The values as an ``Array(String)`` literal, for the statement's body."""
    return "[" + ",".join(f"'{_param_text(str(value))}'" for value in values) + "]"


def _float_array_literal(values: Iterable[Any]) -> str:
    """Return a validated ClickHouse array literal for a vector query.

    Large vectors must stay in the POST SQL body.  Sending them as
    ``param_qvec`` URL values causes HTTP 414 on TrajectDB for ordinary model
    dimensions.  Values are finite floats only and are formatted without any
    user-controlled SQL tokens.
    """
    import math

    numbers = [float(value) for value in values]
    if not numbers or any(not math.isfinite(value) for value in numbers):
        raise ValueError("query vector must contain finite floats")
    return "[" + ",".join(format(value, ".9g") for value in numbers) + "]"


def _json_default(value: Any) -> Any:
    if isinstance(value, (uuid.UUID, datetime)):
        return str(value)
    if isinstance(value, set):
        return list(value)
    raise TypeError(f"Value is not JSON serializable: {type(value).__name__}")


def _coerce_vector(value: Any) -> list[float]:
    if value is None:
        return []
    return [float(v) for v in value]


def _metadata_json(metadata: Mapping[str, Any] | None) -> str:
    return json.dumps(dict(metadata or {}), default=_json_default, ensure_ascii=False, separators=(",", ":"))


class TrajectDBVectorDB:
    """Small synchronous vector-store client over TrajectDB HTTP."""

    _read_admission = threading.BoundedSemaphore(4)

    def __init__(self, *, session: requests.Session | None = None, config: Mapping[str, Any] | None = None):
        cfg = dict(get_trajectdb_config())
        if config:
            cfg.update(config)
        self.base_url = str(cfg["url"]).rstrip("/")
        self.api_key = str(cfg.get("api_key") or "")
        self.database = str(cfg.get("database") or "default")
        self.ca_cert = str(cfg.get("ca_cert") or "")
        self.session = session or requests.Session()
        if self.ca_cert and hasattr(self.session, "verify"):
            self.session.verify = self.ca_cert
        self._owns_session = session is None
        self._created_tables: set[str] = set()

    @property
    def client(self) -> TrajectDBVectorDB:
        """Compatibility property for callers that previously used a driver client."""
        return self

    def _headers(self) -> dict[str, str]:
        headers = {"X-ClickHouse-Database": self.database}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _request(self, query: str, *, params: Mapping[str, Any] | None = None, read: bool = False, body: bytes | None = None, timeout: float | None = None) -> requests.Response:
        query, params = _normalize_sql(query, params)
        url_params: dict[str, Any] = {"readonly": 2} if read else {}
        for key, value in params.items():
            text = _param_text(value)
            if isinstance(value, (list, tuple, set)) and len(text) > _MAX_URL_LIST_CHARS:
                query = query.replace(f"{{{key}:Array(String)}}", _text_array_literal(value))
            else:
                url_params[f"param_{key}"] = text
        headers = self._headers()
        if body is None:
            headers["Content-Type"] = "text/plain; charset=utf-8"
            payload = query
        else:
            payload = body
        # TrajectDB accepts SQL in the POST body.  Keeping SELECT SQL there
        # avoids putting large inline vector literals in the URL and prevents
        # HTTP 414 responses. FORMAT JSONEachRow inserts keep their SQL in the
        # query parameter and NDJSON in the body.
        if body is None:
            request_params = url_params
            payload = query.encode()
        else:
            request_params = {"query": query, **url_params}
        response = self.session.post(
            self.base_url + "/",
            params=request_params,
            data=payload,
            headers=headers,
            timeout=timeout or _VECTOR_READ_TIMEOUT_SECONDS,
        )
        if response.status_code >= 400:
            raise RuntimeError(f"TrajectDB HTTP {response.status_code}: {response.text[:1000]}")
        return response

    @staticmethod
    def _decode_rows(response: requests.Response) -> list[tuple[Any, ...]]:
        text = response.text.strip()
        if not text:
            return []
        try:
            value = response.json()
        except ValueError:
            # FORMAT JSONEachRow is useful for a few mocked endpoints and is
            # harmless to accept here.
            rows = []
            for line in text.splitlines():
                if line.strip():
                    rows.append(tuple(json.loads(line).values()))
            return rows
        if isinstance(value, dict):
            data = value.get("data", [])
        else:
            data = value
        if not isinstance(data, list):
            return []
        return [tuple(row) if isinstance(row, list) else tuple(row.values()) for row in data]

    @classmethod
    def _ensure_read_statement(cls, query: str) -> None:
        stripped = query.strip()
        while stripped:
            if stripped.startswith("--"):
                nl = stripped.find("\n")
                stripped = "" if nl < 0 else stripped[nl + 1 :].lstrip()
            elif stripped.startswith("/*"):
                end = stripped.find("*/")
                if end < 0:
                    raise RuntimeError("Unterminated comment in TrajectDB vector read")
                stripped = stripped[end + 2 :].lstrip()
            else:
                break
        if not re.match(r"^(SELECT|WITH|EXISTS|SHOW|DESCRIBE|EXPLAIN)\b", stripped, re.I):
            raise RuntimeError("Only read statements are allowed for TrajectDB vector reads")
        # Reject multi-statement queries outside string literals (allow a single trailing ';').
        in_quote: str | None = None
        i = 0
        length = len(stripped)
        while i < length:
            ch = stripped[i]
            if in_quote:
                if ch == "\\":
                    i += 2
                    continue
                if ch == in_quote:
                    if i + 1 < length and stripped[i + 1] == in_quote:
                        i += 2
                        continue
                    in_quote = None
            else:
                if ch in ("'", '"', "`"):
                    in_quote = ch
                elif ch == ";" and stripped[i + 1 :].strip():
                    raise RuntimeError("Multi-statement queries are not allowed for TrajectDB vector reads")
            i += 1

    def execute_read(self, query: str, params: Mapping[str, Any] | None = None, *, settings: Mapping[str, Any] | None = None, max_result_rows: int | None = None) -> list[tuple[Any, ...]]:
        self._ensure_read_statement(query)
        acquired = self._read_admission.acquire(timeout=_VECTOR_READ_TIMEOUT_SECONDS)
        if not acquired:
            raise TimeoutError("TrajectDB vector read admission deadline exhausted")
        try:
            # JSONCompact is explicit because TrajectDB's default format may be
            # changed by deployment configuration.
            sql = query.rstrip().rstrip(";") + " FORMAT JSONCompact"
            rows = self._decode_rows(self._request(sql, params=params, read=True))
            if max_result_rows is not None:
                rows = rows[: int(max_result_rows)]
            return rows
        finally:
            self._read_admission.release()

    def execute(self, query: str, params: Mapping[str, Any] | None = None, *, settings: Mapping[str, Any] | None = None) -> list[tuple[Any, ...]]:
        return self.execute_read(query, params, settings=settings)

    def _write_rows(self, table_name: str, rows: list[dict[str, Any]]) -> None:
        table_name = _safe_identifier(table_name)
        if not rows:
            return
        columns = _schema_columns(table_name)
        query = f"INSERT INTO {table_name} ({', '.join(columns)}) FORMAT JSONEachRow"
        chunk: list[dict[str, Any]] = []
        chunk_bytes = len(query) + 1
        for row in rows:
            normalized = {column: row.get(column) for column in columns}
            if normalized.get("vector") is None:
                normalized["vector"] = []
            encoded = (json.dumps(normalized, default=_json_default, ensure_ascii=False) + "\n").encode()
            if chunk and (chunk_bytes + len(encoded) > _MAX_WRITE_BYTES or len(chunk) >= _MAX_WRITE_ROWS):
                self._request(query, body="".join(json.dumps(item, default=_json_default, ensure_ascii=False) + "\n" for item in chunk).encode())
                chunk = []
                chunk_bytes = len(query) + 1
            chunk.append(normalized)
            chunk_bytes += len(encoded)
        if chunk:
            self._request(query, body="".join(json.dumps(item, default=_json_default, ensure_ascii=False) + "\n" for item in chunk).encode())

    def create_table(self, table_name: str, **_: Any) -> None:
        table_name = _safe_identifier(table_name)
        self._request(_ddl(table_name))
        self._created_tables.add(table_name)

    def get_or_create_collection(self, table_name: str) -> None:
        self.create_table(table_name)

    def drop_table(self, table_name: str) -> None:
        self._request(f"DROP TABLE IF EXISTS {_safe_identifier(table_name)}")
        self._created_tables.discard(table_name)

    @staticmethod
    def is_clustered(*_: Any, **__: Any) -> bool:
        return False

    def _row_from_metadata(self, table_name: str, *, id_: str, eval_id: Any, vector: Any, metadata: Mapping[str, Any], version: int, is_deleted: int = 0) -> dict[str, Any]:
        metadata = dict(metadata)
        values: dict[str, Any] = dict.fromkeys(_schema_columns(table_name), "")
        values.update({"id": str(id_), "_version": int(version), "is_deleted": int(is_deleted), "metadata_json": _metadata_json(metadata)})
        values["vector"] = _coerce_vector(vector)
        values["vector_dim"] = len(values["vector"])
        if table_name == "feedbacks":
            values.update({"organization_id": str(metadata.get("organization_id", "")), "eval_id": str(eval_id), "workspace_id": str(metadata.get("workspace_id", "")), "feedback_id": str(metadata.get("feedback_id", "")), "feedback_revision": str(metadata.get("feedback_revision", "")), "feedback_input": str(metadata.get("feedback_input", metadata.get("input_column", ""))), "item_id": str(metadata.get("item_id", "")), "input_type": str(metadata.get("input_type", "text"))})
            # With the revision, a new embedding is a row of its own beside the
            # previous one. Under one key it would replace it at once, and a
            # retune that fails half way would have nothing to fall back to.
            parts = (values["feedback_id"], values["feedback_input"], values["feedback_revision"])
            values["item_key"] = ":".join(part for part in parts if part) if values["feedback_id"] else values["item_id"]
        elif table_name == "ground_truths":
            values.update({"organization_id": str(metadata.get("organization_id", "")), "workspace_id": str(metadata.get("workspace_id", "")), "eval_id": str(eval_id), "column_name": str(metadata.get("column_name", "")), "item_id": str(metadata.get("item_id", "")), "input_type": str(metadata.get("input_type", "text"))})
        elif table_name == "syn":
            values.update({"organization_id": str(metadata.get("organization_id", "")), "eval_id": str(eval_id), "file_id": str(metadata.get("file_id", "")), "chunk_id": str(metadata.get("chunk_id", id_)), "item_id": str(metadata.get("item_id", "")), "source_dataset_id": str(metadata.get("source_dataset_id", "")), "chunk_text": str(metadata.get("chunk_text", metadata.get("index_column", "")))})
        elif table_name == "dataset_embeddings":
            values.update({"organization_id": str(metadata.get("organization_id", "")), "dataset_id": str(metadata.get("dataset_id", eval_id)), "cell_id": str(metadata.get("cell_id", metadata.get("item_id", ""))), "input_type": str(metadata.get("input_type", "text")), "media_url": str(metadata.get("media_url", "")), "processed_timestamp": str(metadata.get("processed_timestamp", ""))})
        else:
            values.update({"organization_id": str(metadata.get("organization_id", "")), "eval_id": str(eval_id), "item_key": str(metadata.get("item_key", metadata.get("item_id", id_))), "input_type": str(metadata.get("input_type", "text"))})
        return values

    def _matching_rows(self, table_name: str, filters: Mapping[str, Any], *, eval_id: Any | None = None, columns: list[str] | None = None) -> list[dict[str, Any]]:
        clauses = ["is_deleted = 0"]
        params: dict[str, Any] = {}
        if eval_id is not None and "eval_id" in _schema_columns(table_name):
            clauses.append("eval_id = {eval_id:String}")
            params["eval_id"] = str(eval_id)
        for index, (key, value) in enumerate(filters.items()):
            if key not in _schema_columns(table_name):
                continue
            name = f"f{index}"
            if isinstance(value, (list, tuple, set)):
                clauses.append(f"{key} IN {{{name}:Array(String)}}")
                params[name] = [str(v) for v in value]
            else:
                clauses.append(f"{key} = {{{name}:String}}")
                params[name] = str(value)
        columns = columns or _schema_columns(table_name)
        sql = f"SELECT {', '.join(columns)} FROM {_safe_identifier(table_name)} WHERE {' AND '.join(clauses)}"
        rows = self.execute_read(sql, params)
        return [dict(zip(columns, row, strict=False)) for row in rows]

    def _tombstones(self, table_name: str, rows: Iterable[Mapping[str, Any]]) -> None:
        """Delete ``rows``. The delete rows stay in the table (see
        ``model_hub.tasks.optimize_vector_tables``), so they keep the ids only."""
        tombstones = []
        for old in rows:
            row = {column: old.get(column, "") for column in _lookup_columns(table_name)}
            tombstones.append({**row, **_CONTENT_DEFAULTS, "_version": _next_version(), "is_deleted": 1})
        self._write_rows(table_name, tombstones)

    def _replace(self, table_name: str, old: Iterable[Mapping[str, Any]], new: list[dict[str, Any]], before_write=None) -> None:
        """Write ``new``, then delete ``old``: a write that fails loses nothing.

        An old row under the sort key of a new one is replaced by it. A delete row
        of that key would be the newer version and hide the new row."""
        if before_write:
            before_write()
        self._write_rows(table_name, new)
        written = {_sort_key(table_name, row) for row in new}
        gone = {_sort_key(table_name, row): row for row in old}
        if before_write:
            before_write()
        self._tombstones(table_name, [row for key, row in gone.items() if key not in written])

    def upsert_vector(self, table_name: str, eval_id: str, vector: list[float], metadata: Mapping[str, Any], unique_keys: list[str], exclude_keys: list[str] | None = None, mark_existing_deleted: bool = True) -> str:
        table_name = _safe_identifier(table_name)
        new_id = str(uuid.uuid4())
        filters = {key: metadata[key] for key in unique_keys if key in metadata}
        if table_name == "ground_truths" and metadata.get("column_name"):
            filters["column_name"] = metadata["column_name"]
        old: list[dict[str, Any]] = []
        if mark_existing_deleted and filters:
            old = self._matching_rows(table_name, filters, eval_id=eval_id, columns=_lookup_columns(table_name))
            if exclude_keys:
                old = [r for r in old if not any(str(r.get(k, "")) == str(metadata.get(k, "")) for k in exclude_keys)]
        self._replace(table_name, old, [self._row_from_metadata(table_name, id_=new_id, eval_id=eval_id, vector=vector, metadata=metadata, version=_next_version())])
        return new_id

    def bulk_upsert_vectors(self, table_name: str, eval_id: str, vectors: list[list[float]], metadata_list: list[Mapping[str, Any]], unique_keys: list[str], exclude_keys: list[str] | None = None, *, before_write=None) -> list[str]:
        if len(vectors) != len(metadata_list):
            raise ValueError("Number of vectors must match number of metadata dictionaries")
        old: list[dict[str, Any]] = []
        for metadata in metadata_list:
            filters = {key: metadata[key] for key in unique_keys if key in metadata}
            if table_name == "ground_truths" and metadata.get("column_name"):
                filters["column_name"] = metadata["column_name"]
            if filters:
                old.extend(self._matching_rows(table_name, filters, eval_id=eval_id, columns=_lookup_columns(table_name)))
        if exclude_keys:
            old = [r for r in old if not any(str(r.get(k, "")) == str(m.get(k, "")) for m in metadata_list for k in exclude_keys)]
        ids = [str(uuid.uuid4()) for _ in vectors]
        rows = [self._row_from_metadata(table_name, id_=id_, eval_id=eval_id, vector=vector, metadata=metadata, version=_next_version()) for id_, vector, metadata in zip(ids, vectors, metadata_list, strict=True)]
        self._replace(table_name, old, rows, before_write)
        return ids

    @staticmethod
    def version_mark() -> int:
        """A version between every row written before now and every later one."""
        return _next_version()

    def mark_deleted_by_metadata(self, table_name: str, filters: Mapping[str, Any], eval_id: str | None = None, exclude_filters: Mapping[str, Any] | None = None, *, before: int | None = None, since: int | None = None) -> None:
        """Delete what the filters match: with ``before`` or ``since`` (a
        ``version_mark``), only what was written before it or since."""
        if not filters:
            raise ValueError("At least one metadata filter is required")
        # ``_matching_rows`` skips a filter that is no column. A search then finds
        # too much; a delete would take vectors nobody named.
        if unknown := set(filters) - set(_schema_columns(table_name)):
            raise ValueError(f"not a {table_name} column: {sorted(unknown)}")
        rows = self._matching_rows(table_name, filters, eval_id=eval_id, columns=_lookup_columns(table_name))
        for key, value in (exclude_filters or {}).items():
            rows = [r for r in rows if str(r.get(key, "")) != str(value)]
        if before is not None:
            rows = [r for r in rows if int(r["_version"]) < before]
        if since is not None:
            rows = [r for r in rows if int(r["_version"]) > since]
        self._tombstones(table_name, rows)

    def mark_file_chunks_deleted(self, table_name: str, kb_id: str, file_id: str, organization_id: str) -> None:
        if not kb_id or not file_id or not organization_id:
            raise ValueError("kb_id, file_id and organization_id are required")
        self.mark_deleted_by_metadata(table_name, {"file_id": str(file_id), "organization_id": str(organization_id)}, eval_id=str(kb_id))

    def fetch_vector_by_id(self, table_name: str, id: str) -> dict[str, Any] | None:
        rows = self._matching_rows(table_name, {"id": str(id)})
        if not rows:
            return None
        row = rows[0]
        return {"id": row.get("id"), "vector": row.get("vector", []), "metadata": json.loads(row.get("metadata_json") or "{}")}

    def fetch_all_vectors(self, table_name: str, filter_by: Mapping[str, Any] | None = None) -> list[tuple[str, list[float], dict[str, Any]]]:
        rows = self._matching_rows(table_name, filter_by or {})
        return [(str(row.get("id")), row.get("vector") or [], self._row_metadata(row)) for row in rows]

    def fetch_vectors_by_query(self, query: str):
        rows = self.execute_read(query)
        columns = _schema_columns(query.split("FROM", 1)[1].split()[0]) if "FROM" in query.upper() else []
        return rows if not columns else [(r[0], r[1], self._row_metadata(dict(zip(columns, r, strict=False)))) for r in rows]

    @staticmethod
    def _row_metadata(row: Mapping[str, Any]) -> dict[str, Any]:
        try:
            data = json.loads(row.get("metadata_json") or "{}")
            if isinstance(data, dict):
                return data
        except (TypeError, ValueError):
            pass
        return {}

    def _search_rows(self, table_name: str, query_vector: list[float], filters: Mapping[str, Any], eval_id: str | None, top_k: int, threshold: float | None = None, *, columns: list[str] | None = None) -> list[tuple[dict[str, Any], float]]:
        """The ``top_k`` rows nearest to ``query_vector`` in the scope, exact and
        nearest first. Vectors of another length are not compared."""
        table_name = _safe_identifier(table_name)
        dim, top_k = len(query_vector), min(int(top_k), _MAX_TOP_K)
        distance = f"cosineDistance(vector, {_float_array_literal(query_vector)})"
        if top_k < 1:
            return []
        clauses = ["is_deleted = 0"]
        params: dict[str, Any] = {}
        if eval_id is not None and "eval_id" in _schema_columns(table_name):
            clauses.append("eval_id = {eval_id:String}")
            params["eval_id"] = str(eval_id)
        for index, (key, value) in enumerate(filters.items()):
            if key not in _schema_columns(table_name):
                continue
            name = f"s{index}"
            if value == "__NOT_EMPTY__":
                clauses.append(f"{key} != ''")
            elif isinstance(value, (list, tuple, set)):
                clauses.append(f"{key} IN {{{name}:Array(String)}}")
                params[name] = [str(item) for item in value]
            else:
                clauses.append(f"{key} = {{{name}:String}}")
                params[name] = str(value)
        if not params:
            # Every table holds the vectors of all customers.
            raise ValueError(f"a search of {table_name} needs its organization or its eval")
        scope = " AND ".join(clauses)
        test = f"length(vector) = {dim}"
        if threshold is not None:
            test += f" AND {distance} <= {float(threshold)!r}"
        key = _sort_columns(table_name)[-1]
        nearest = self._nearest(
            table_name, key, scope, params, top_k, dim,
            f"SELECT {key}, id, {distance} AS distance FROM {table_name} WHERE {scope} AND {test}",
        )
        columns = list(dict.fromkeys([key, "id", *(columns or _schema_columns(table_name))]))
        rows: dict[tuple[str, str], dict[str, Any]] = {}
        for start in range(0, len(nearest), _HYDRATE_ROWS):
            # The final sort-key component is not unique for ``syn``. Hydrate
            # by id so chunk_id='0' across many files cannot pull every file's
            # vector back into one request.
            wanted = sorted({found[1] for found in nearest[start : start + _HYDRATE_ROWS]})
            for raw in self.execute_read(
                f"SELECT {', '.join(columns)} FROM {table_name} WHERE {scope} AND id IN {{wanted:Array(String)}}",
                {**params, "wanted": wanted},
            ):
                row = dict(zip(columns, raw, strict=False))
                rows[(str(row.get(key, "")), str(row["id"]))] = row
        # A row deleted since it was found is left out.
        return [(rows[(key_, id_)], found) for key_, id_, found in nearest if (key_, id_) in rows]

    def _nearest(self, table_name: str, key: str, scope: str, params: Mapping[str, Any], top_k: int, dim: int, select: str) -> list[tuple[str, str, float]]:
        """``(sort key, id, distance)`` of the nearest rows, read range by range."""
        found = _bounded_nearest(
            self.execute_read,
            table_name=table_name,
            key=key,
            scope=scope,
            params=params,
            top_k=top_k,
            dim=dim,
            select=select,
        )
        nearest = [(str(key_), str(id_), 1.0 if distance is None else float(distance)) for key_, id_, distance in found]
        return sorted(nearest, key=lambda item: item[2])[:top_k]

    def _ranges(self, table_name: str, key: str, scope: str, params: Mapping[str, Any], total: int, size: int) -> list[tuple[tuple[str, str | None, str | None], ...]]:
        """Disjoint multi-column bounds that keep each scan near ``size`` rows."""
        return _bounded_ranges(
            self.execute_read,
            table_name=table_name,
            key=key,
            scope=scope,
            params=params,
            total=total,
            size=size,
        )

    def vector_similarity_search(self, table_name: str, query_vector: list[float], filter_by: Mapping[str, Any] | None = None, metadata_column_not_null: str | None = None, eval_id: str | None = None, top_k: int = 5, syn_data_flag: bool = False, *, with_vectors: bool = True):
        """``(id, vector, metadata, cosine distance)``, nearest first. A distance
        is smaller for a better match. ``with_vectors=False`` leaves them empty."""
        filters = dict(filter_by or {})
        if metadata_column_not_null and metadata_column_not_null in _schema_columns(table_name):
            filters.setdefault(metadata_column_not_null, "__NOT_EMPTY__")
        if syn_data_flag and eval_id:
            filters["id"] = eval_id if isinstance(eval_id, str) else str(eval_id)
            eval_id = None
        return [(str(row.get("id")), row.get("vector") or [], self._row_metadata(row) | {k: row.get(k) for k in ("item_id", "column_name", "input_type", "chunk_text") if k in row and row.get(k) not in (None, "")}, distance) for row, distance in self._search_rows(table_name, query_vector, filters, eval_id, int(top_k), columns=None if with_vectors else [c for c in _schema_columns(table_name) if c != "vector"])]

    def vector_similarity_search_with_threshold(self, table_name: str, query_vector: list[float], filter_by: Mapping[str, Any] | None = None, metadata_column_not_null: str | None = None, dataset_id: str | None = None, top_k: int | None = None, threshold: float = 0.75):
        filters = dict(filter_by or {})
        if dataset_id is not None:
            if table_name == "dataset_embeddings":
                filters["dataset_id"] = str(dataset_id)
            else:
                filters["eval_id"] = str(dataset_id)
        rows = self._search_rows(table_name, query_vector, filters, None if table_name == "dataset_embeddings" else dataset_id, int(top_k or 1000), threshold)
        return [{"id": str(row.get("id")), "dataset_id": str(row.get("dataset_id", dataset_id or "")), "vector": row.get("vector") or [], "metadata": self._row_metadata(row) | {k: row.get(k) for k in ("item_id", "column_name", "input_type", "chunk_text") if k in row and row.get(k) not in (None, "")}, "similarity": distance} for row, distance in rows]

    def get_num_vectors(self, doc_ids: Iterable[Any], table_name: str):
        rows = self._matching_rows(table_name, {"id": [str(v) for v in doc_ids]}, columns=["id"])
        return [(len(rows),)]

    def get_random_examples(self, doc_ids: list[str], table_name: str, limit: int) -> list[tuple[Any, ...]]:
        ids = [str(v) for v in doc_ids]
        if not ids:
            return []
        order_key = "chunk_id" if table_name == "syn" else "id"
        sql = f"SELECT * FROM {_safe_identifier(table_name)} WHERE id IN {{ids:Array(String)}} AND is_deleted = 0 ORDER BY sipHash64(concat({order_key}, {{seed:String}})) LIMIT {{limit:UInt32}}"
        return self.execute_read(sql, {"ids": ids, "seed": str(time.time_ns()), "limit": int(limit)})

    def optimize(self, table_name: str) -> None:
        """Drop replaced versions. Delete rows stay: without them an older write
        that arrives late would show again."""
        self._request(f"OPTIMIZE TABLE {_safe_identifier(table_name)} FINAL")

    def close(self) -> None:
        if self._owns_session and self.session is not None:
            self.session.close()
        self.session = None  # type: ignore[assignment]


__all__ = ["TrajectDBVectorDB", "get_trajectdb_config"]
