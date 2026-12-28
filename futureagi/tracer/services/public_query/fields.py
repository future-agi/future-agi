"""Public field registries for runs, traces and threads.

Each resource declares:

* the fields a ``filter=`` expression may name and how each maps onto the
  canonical Observe filter DSL (``column_id`` + ``filter_config``);
* the public response fields ``select=`` may choose from;
* the ``order=`` allowlist and the ClickHouse sort expression behind it.

Nothing here is request-controlled SQL: sort expressions are constants keyed
by an allowlisted public name.
"""

from __future__ import annotations

from dataclasses import dataclass

from tracer.services.public_query.expression import PublicQueryError

RUNS = "runs"
TRACES = "traces"
THREADS = "threads"
RESOURCES = (RUNS, TRACES, THREADS)

SYSTEM_METRIC = "SYSTEM_METRIC"
SPAN_ATTRIBUTE = "SPAN_ATTRIBUTE"

TEXT_OPS = frozenset({"eq", "neq", "in", "contains"})
IDENTITY_OPS = frozenset({"eq", "neq", "in"})
NUMBER_OPS = frozenset({"eq", "neq", "gt", "gte", "lt", "lte"})
DATETIME_OPS = frozenset({"eq", "neq", "gt", "gte", "lt", "lte"})
BOOL_OPS = frozenset({"eq", "neq"})
ATTRIBUTE_OPS = frozenset({"eq", "neq", "gt", "gte", "lt", "lte", "in", "contains"})


@dataclass(frozen=True)
class FilterField:
    """How one public filter field becomes a canonical DSL leaf."""

    kind: str  # text | identity | uuid | number | datetime | error | tags
    column_id: str
    ops: frozenset[str]
    col_type: str = SYSTEM_METRIC


_SPAN_FILTER_FIELDS: dict[str, FilterField] = {
    "name": FilterField("text", "name", TEXT_OPS),
    "run_type": FilterField("text", "observation_type", IDENTITY_OPS),
    "span_kind": FilterField("text", "observation_type", IDENTITY_OPS),
    "status": FilterField("text", "status", IDENTITY_OPS),
    "error": FilterField("error", "status", BOOL_OPS),
    "latency": FilterField("number", "latency_ms", NUMBER_OPS),
    "latency_ms": FilterField("number", "latency_ms", NUMBER_OPS),
    "tokens": FilterField("number", "total_tokens", NUMBER_OPS),
    "total_tokens": FilterField("number", "total_tokens", NUMBER_OPS),
    "prompt_tokens": FilterField("number", "prompt_tokens", NUMBER_OPS),
    "completion_tokens": FilterField("number", "completion_tokens", NUMBER_OPS),
    "cost": FilterField("number", "cost", NUMBER_OPS),
    "tags": FilterField("tags", "tags", frozenset({"contains"})),
    "model": FilterField("text", "model", TEXT_OPS),
    "provider": FilterField("text", "provider", TEXT_OPS),
    "trace_id": FilterField("identity", "trace_id", IDENTITY_OPS),
    "session_id": FilterField("uuid", "session_id", IDENTITY_OPS),
    "start_time": FilterField("datetime", "start_time", DATETIME_OPS),
    "end_time": FilterField("datetime", "end_time", DATETIME_OPS),
}

# Threads are aggregates over a session's spans. Only the identity, the
# request window and the aggregate columns the session list contract already
# exposes (``SessionListQueryBuilder.SESSION_FILTER_MAP``) can be filtered.
_THREAD_FILTER_FIELDS: dict[str, FilterField] = {
    "session_id": FilterField("uuid", "session_id", IDENTITY_OPS),
    "id": FilterField("uuid", "session_id", IDENTITY_OPS),
    "start_time": FilterField("datetime", "start_time", DATETIME_OPS),
    "latency": FilterField("number", "duration", NUMBER_OPS),
    "latency_ms": FilterField("number", "duration", NUMBER_OPS),
    "cost": FilterField("number", "total_cost", NUMBER_OPS),
    "tokens": FilterField("number", "total_tokens", NUMBER_OPS),
    "total_tokens": FilterField("number", "total_tokens", NUMBER_OPS),
    "trace_count": FilterField("number", "traces_count", NUMBER_OPS),
}

SPAN_OWN_TAGS_COLUMN = "span_tags"

_RUN_FILTER_FIELDS: dict[str, FilterField] = {
    **_SPAN_FILTER_FIELDS,
    "tags": FilterField("tags", SPAN_OWN_TAGS_COLUMN, frozenset({"contains"})),
}

FILTER_FIELDS: dict[str, dict[str, FilterField]] = {
    RUNS: _RUN_FILTER_FIELDS,
    TRACES: _SPAN_FILTER_FIELDS,
    THREADS: _THREAD_FILTER_FIELDS,
}
# Prefixes mapped to SPAN_ATTRIBUTE keys. ``metadata.<key>`` keeps its
# prefix (the flattened OTel convention); ``attributes.<key>`` is the raw key.
ATTRIBUTE_PREFIXES: dict[str, dict[str, str]] = {
    RUNS: {"metadata.": "metadata.", "attributes.": ""},
    TRACES: {"metadata.": "metadata.", "attributes.": ""},
    THREADS: {},
}


RUN_FIELDS = (
    "id",
    "trace_id",
    "parent_run_id",
    "session_id",
    "project_id",
    "name",
    "run_type",
    "status",
    "status_message",
    "error",
    "start_time",
    "end_time",
    "latency_ms",
    "model",
    "provider",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
    "tags",
    "attributes",
    "inputs",
    "outputs",
)
TRACE_FIELDS = (
    "id",
    "root_run_id",
    "session_id",
    "project_id",
    "name",
    "run_type",
    "status",
    "status_message",
    "error",
    "start_time",
    "end_time",
    "latency_ms",
    "model",
    "provider",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
    "tags",
    "inputs",
    "outputs",
)
THREAD_FIELDS = (
    "id",
    "name",
    "project_id",
    "start_time",
    "end_time",
    "latency_ms",
    "trace_count",
    "run_count",
    "error_count",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
)
SELECT_FIELDS: dict[str, tuple[str, ...]] = {
    RUNS: RUN_FIELDS,
    TRACES: TRACE_FIELDS,
    THREADS: THREAD_FIELDS,
}
MAX_SELECT_FIELDS = 64


@dataclass(frozen=True)
class OrderSpec:
    name: str  # public order key, e.g. "latency"
    descending: bool
    expression: str  # constant ClickHouse sort expression
    value_kind: str  # datetime | number | text

    @property
    def token(self) -> str:
        return f"-{self.name}" if self.descending else self.name


_SPAN_ORDERS = {
    "start_time": ("start_time", "datetime"),
    "latency": ("latency_ms", "number"),
    "latency_ms": ("latency_ms", "number"),
    "cost": ("cost", "number"),
    "total_tokens": ("total_tokens", "number"),
    "tokens": ("total_tokens", "number"),
    "name": ("name", "text"),
}
_THREAD_ORDERS = {
    "start_time": ("session_start", "datetime"),
    "end_time": ("session_end", "datetime"),
    "latency": ("latency_ms", "number"),
    "latency_ms": ("latency_ms", "number"),
    "cost": ("cost", "number"),
    "total_tokens": ("total_tokens", "number"),
    "tokens": ("total_tokens", "number"),
    "trace_count": ("trace_count", "number"),
}
ORDER_FIELDS: dict[str, dict[str, tuple[str, str]]] = {
    RUNS: _SPAN_ORDERS,
    TRACES: _SPAN_ORDERS,
    THREADS: _THREAD_ORDERS,
}
DEFAULT_ORDER = "-start_time"


def order_choices(resource: str) -> list[str]:
    names = sorted(ORDER_FIELDS[resource])
    return [token for name in names for token in (name, f"-{name}")]


def parse_order(resource: str, raw: str | None) -> OrderSpec:
    token = (raw or DEFAULT_ORDER).strip()
    descending = token.startswith("-")
    name = token[1:] if descending else token
    spec = ORDER_FIELDS[resource].get(name)
    if spec is None:
        raise PublicQueryError(
            "invalid_order",
            f"Unknown order {token!r}. Use one of: "
            + ", ".join(order_choices(resource))
            + ".",
            param="order",
        )
    expression, value_kind = spec
    # Normalise aliases so equivalent orders share one cursor identity.
    canonical = {"latency_ms": "latency", "tokens": "total_tokens"}.get(name, name)
    return OrderSpec(canonical, descending, expression, value_kind)


def parse_select(resource: str, raw: str | None) -> tuple[str, ...]:
    """Return the selected public fields in declaration order (``id`` always)."""

    available = SELECT_FIELDS[resource]
    if raw is None or not raw.strip():
        return available
    requested = [part.strip() for part in raw.split(",")]
    if any(not part for part in requested):
        raise PublicQueryError(
            "invalid_select", "select contains an empty field name.", param="select"
        )
    if len(requested) > MAX_SELECT_FIELDS:
        raise PublicQueryError(
            "invalid_select",
            f"select may name at most {MAX_SELECT_FIELDS} fields.",
            param="select",
        )
    unknown = sorted(set(requested) - set(available))
    if unknown:
        raise PublicQueryError(
            "invalid_select",
            f"Unknown select field(s): {', '.join(unknown)}. Available: "
            + ", ".join(available)
            + ".",
            param="select",
        )
    chosen = set(requested) | {"id"}
    return tuple(field for field in available if field in chosen)
