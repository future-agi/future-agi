"""One experiment run's traces, joined by run id.

An SDK run's traces are stored in an Observe project (the collector creates it
by name), so the run page cannot find them by project or project version. The
SDK writes the link twice: every stored run item carries its trial's
``trace_id`` / ``root_span_id``, and every span of the trial carries the run id
as ``fi.experiment.run_id``. This read joins on both: it takes a page of the
run's items, reads the page's root spans from the span store inside the
caller's project scope (one bounded read for the whole page:
``tracer.services.clickhouse.v2.trace_root_reads``, two queries whatever the
page size), and lists a trace only when its root span names THIS run.

A trace whose root names another run, or names none, is never listed as this
run's; it is reported in ``not_joined`` with the reason, as is a trace the
span store does not hold (yet). A run made from traces that already existed
(``trace_run_source``) is the exception: its spans were sent before the run was
made, so its traces are listed when they are in the project it was made from.
Reads never write.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.db.models import Q

from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.example_order import run_items_in_dataset_order
from model_hub.services.results_ops import _tokens
from model_hub.services.run_metadata_public import RUN_WRITE_METADATA_KEY

if TYPE_CHECKING:
    from tracer.services.clickhouse.v2.trace_root_reads import TraceRoot

RUN_ID_ATTRIBUTE = "fi.experiment.run_id"
EXAMPLE_ATTRIBUTE = "fi.experiment.example_id"
TRIAL_ATTRIBUTE = "fi.experiment.trial"
DEFAULT_LIMIT = 50
MAX_LIMIT = 100

# reasons a recorded trace is not listed as the run's
NOT_FOUND = "not_found"  # the span store has no such trace in the caller's projects
OTHER_RUN = "other_run"  # its root span names another run id
NO_RUN_ID = "no_run_id"  # its root span names no run id


_OTEL_TRACE_ID = re.compile(r"[0-9a-fA-F]{32}")
RECORDED_TRACE_METADATA_KEY = "recorded_trace"
_RECORDED_TRACE_NAMESPACE = uuid.UUID("7f3b5e1d-9c4a-4b82-9e6a-2b1c4d8e0f31")
DEFAULT_RECORDED_SPAN_NAME = "native.prompt.trial"
# What the runner writes in the model's place when there was none to name.
_NO_MODEL = ("native.prompt.eval", "llm.call")


def is_otel_enabled() -> bool:
    """Return whether OpenTelemetry tracing is currently enabled.

    Respects an explicit Django ``settings.OTEL_ENABLED`` setting/override
    first, then falls back to ``tfc.telemetry.config.OTEL_ENABLED``.
    """
    from django.conf import settings

    sentinel = object()
    configured = getattr(settings, "OTEL_ENABLED", sentinel)
    if configured is not sentinel:
        return bool(configured)
    try:
        from tfc.telemetry import config as telemetry_config

        return bool(getattr(telemetry_config, "OTEL_ENABLED", False))
    except ImportError:
        return False


def deterministic_recorded_trace_ids(
    run_id: Any, example_id: Any, trial_number: int = 1
) -> tuple[str, str]:
    """Derive a deterministic, resolvable (trace_id, root_span_id) pair for a trial."""
    seed = f"{run_id}:{example_id}:{int(trial_number)}"
    trace_id = str(uuid.uuid5(_RECORDED_TRACE_NAMESPACE, seed))
    root_span_id = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    return trace_id, root_span_id


def build_recorded_trace_payload(
    *,
    trace_id: str,
    root_span_id: str | None,
    run_id: Any,
    example_id: Any,
    trial_number: int = 1,
    root_span_name: str = DEFAULT_RECORDED_SPAN_NAME,
    start_time: str | None = None,
    end_time: str | None = None,
    latency_ms: float | None = None,
    model: str | None = None,
    input_payload: Any = None,
    output_payload: Any = None,
    error_payload: Any = None,
    status: str = "completed",
    project_id: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build canonical metadata['recorded_trace'] payload stored on ExperimentRunItem."""
    canonical_tid = store_trace_id(trace_id)
    now_iso = datetime.now(UTC).isoformat()
    span_id = (
        root_span_id
        or deterministic_recorded_trace_ids(run_id, example_id, trial_number)[1]
    )
    merged_attrs: dict[str, Any] = {
        RUN_ID_ATTRIBUTE: str(run_id),
        EXAMPLE_ATTRIBUTE: str(example_id),
        TRIAL_ATTRIBUTE: int(trial_number),
    }
    if model:
        merged_attrs["gen_ai.request.model"] = str(model)
        merged_attrs["llm.model_name"] = str(model)
    if isinstance(attributes, dict):
        merged_attrs.update(attributes)
    return {
        "trace_id": canonical_tid,
        "root_span_id": span_id,
        "run_id": str(run_id),
        "example_id": str(example_id),
        "trial_number": int(trial_number),
        "root_span_name": root_span_name or DEFAULT_RECORDED_SPAN_NAME,
        "start_time": start_time or now_iso,
        "end_time": end_time or now_iso,
        "latency_ms": latency_ms,
        "model": model,
        "input": input_payload,
        "output": output_payload,
        "error": error_payload,
        "status": status,
        "span_count": 1,
        "project_id": str(project_id) if project_id else None,
        "attributes": merged_attrs,
    }


def record_item_recorded_trace(
    item: ExperimentRunItem,
    *,
    recorded_trace: dict[str, Any] | None = None,
    model: str | None = None,
    project_id: str | None = None,
    root_span_name: str = DEFAULT_RECORDED_SPAN_NAME,
    lock: bool = True,
) -> dict[str, Any]:
    """Persist metadata['recorded_trace'] (and deterministic trace/span IDs if absent).

    When ``lock=True`` (default), the read-modify-write runs inside an atomic
    transaction under ``select_for_update()`` so concurrent metadata updates
    cannot clobber each other. Pass ``lock=False`` only when the caller
    already holds the row lock inside an active transaction.
    """

    def _apply(target: ExperimentRunItem) -> dict[str, Any]:
        det_tid, det_sid = deterministic_recorded_trace_ids(
            target.run_id, target.example_id, target.trial_number
        )
        raw_tid = (
            (recorded_trace or {}).get("trace_id")
            if isinstance(recorded_trace, dict)
            else None
        ) or target.trace_id
        canonical_tid = store_trace_id(raw_tid) if raw_tid else det_tid
        raw_sid = (
            (recorded_trace or {}).get("root_span_id")
            if isinstance(recorded_trace, dict)
            else None
        ) or target.root_span_id
        span_id = str(raw_sid).strip() if raw_sid else det_sid

        payload = build_recorded_trace_payload(
            trace_id=canonical_tid,
            root_span_id=span_id,
            run_id=target.run_id,
            example_id=target.example_id,
            trial_number=target.trial_number,
            root_span_name=(
                (recorded_trace or {}).get("root_span_name")
                if isinstance(recorded_trace, dict)
                else None
            )
            or root_span_name,
            start_time=(
                (recorded_trace or {}).get("start_time")
                if isinstance(recorded_trace, dict)
                else None
            )
            or _iso(getattr(target, "created_at", None)),
            end_time=(
                (recorded_trace or {}).get("end_time")
                if isinstance(recorded_trace, dict)
                else None
            )
            or _iso(getattr(target, "updated_at", None)),
            latency_ms=target.latency_ms,
            model=model
            or (
                (recorded_trace or {}).get("model")
                if isinstance(recorded_trace, dict)
                else None
            ),
            input_payload=target.input,
            output_payload=target.output,
            error_payload=target.error,
            status=str(target.status),
            project_id=project_id
            or (
                (recorded_trace or {}).get("project_id")
                if isinstance(recorded_trace, dict)
                else None
            ),
            attributes=(
                (recorded_trace or {}).get("attributes")
                if isinstance(recorded_trace, dict)
                else None
            ),
        )

        meta = dict(target.metadata or {})
        meta[RECORDED_TRACE_METADATA_KEY] = payload
        update_fields = ["metadata"]
        target.metadata = meta
        if target.trace_id != canonical_tid:
            target.trace_id = canonical_tid
            update_fields.append("trace_id")
        if target.root_span_id != span_id:
            target.root_span_id = span_id
            update_fields.append("root_span_id")
        target.save(update_fields=update_fields)
        if target is not item:
            item.metadata = target.metadata
            item.trace_id = target.trace_id
            item.root_span_id = target.root_span_id
        return payload

    if not lock:
        return _apply(item)
    with transaction.atomic():
        locked = ExperimentRunItem.no_workspace_objects.select_for_update().get(
            pk=item.pk
        )
        return _apply(locked)


def _recorded_trace_for_item(
    item: ExperimentRunItem,
    *,
    run_id: str,
    trace_id: str,
) -> dict[str, Any] | None:
    meta = item.metadata if isinstance(item.metadata, dict) else {}
    recorded = meta.get(RECORDED_TRACE_METADATA_KEY)
    if not isinstance(recorded, dict):
        return None
    recorded_run_id = recorded.get("run_id")
    if recorded_run_id is not None and str(recorded_run_id) != run_id:
        return None
    recorded_tid = recorded.get("trace_id")
    if recorded_tid is not None and store_trace_id(str(recorded_tid)) != trace_id:
        return None
    return recorded


def resolve_recorded_trace_detail(
    *,
    trace_id: str,
    organization_id: Any,
    workspace_id: Any = None,
    workspace_is_default: bool = False,
    dataset_scope_q: Q | None = None,
    allow_org_wide: bool = False,
) -> dict[str, Any] | None:
    """Resolve a TraceDetail-shaped payload from ExperimentRunItem.metadata['recorded_trace'].

    Fails closed when no caller workspace scope is provided (unless
    ``allow_org_wide=True`` is explicitly set by an authorized caller).
    """
    if not trace_id or organization_id is None:
        return None
    canonical_tid = store_trace_id(trace_id)
    candidates = {str(trace_id).strip(), canonical_tid}
    try:
        candidates.add(uuid.UUID(canonical_tid).hex)
    except ValueError:
        pass

    qs = (
        ExperimentRunItem.no_workspace_objects.select_related(
            "run", "run__dataset_version__dataset"
        )
        .filter(
            deleted=False,
            run__deleted=False,
            run__dataset_version__deleted=False,
            run__dataset_version__dataset__deleted=False,
            run__dataset_version__dataset__organization_id=organization_id,
        )
        .filter(Q(trace_id__in=candidates))
    )
    if dataset_scope_q is not None:
        qs = qs.filter(dataset_scope_q)
    elif workspace_id is not None:
        ws_filter = Q(run__dataset_version__dataset__workspace_id=workspace_id)
        if workspace_is_default:
            ws_filter |= Q(run__dataset_version__dataset__workspace_id__isnull=True)
        qs = qs.filter(ws_filter)
    elif not allow_org_wide:
        return None

    item = qs.order_by("-updated_at", "-created_at").first()
    if item is None:
        return None
    recorded = _recorded_trace_for_item(
        item, run_id=str(item.run_id), trace_id=canonical_tid
    )
    if recorded is None:
        return None

    # The answer has the shape of tracer's own trace detail
    # (TraceDetailHandlerV2), so every reader of that one reads this one too.
    from tracer.services.clickhouse.query_builders.trace_detail import (
        compute_trace_summary_and_graph,
    )

    entries = _recorded_span_entries(item, recorded, trace_id=canonical_tid)
    summary, graph = compute_trace_summary_and_graph(entries)
    if item.cost is None:
        summary["total_cost"] = None  # unknown, which is not free
    root = entries[0]["observation_span"]
    return {
        "trace": {
            "id": canonical_tid,
            "project": recorded.get("project_id"),
            "project_version": None,
            "name": root["name"],
            "metadata": {
                "source": RECORDED_TRACE_METADATA_KEY,
                "experiment_run_id": str(item.run_id),
                "example_id": str(item.example_id),
                "trial_number": item.trial_number,
            },
            "input": root["input"],
            "output": root["output"],
            "error": summary["error_count"] > 0,
            "session": None,
            "external_id": None,
            "tags": [],
        },
        "observation_spans": entries,
        "summary": summary,
        "graph": graph,
    }


def _named_values(value: Any) -> Any:
    """An example's ``{"values": {column id: value}}`` under the column names."""
    values = value.get("values") if isinstance(value, dict) else None
    if not isinstance(values, dict) or set(value) != {"values"}:
        return value
    from model_hub.models.develop_dataset import Column

    ids = []
    for key in values:
        try:
            ids.append(uuid.UUID(str(key)))
        except ValueError:
            return value
    names = {
        str(pk): name
        for pk, name in Column.all_objects.filter(id__in=ids).values_list("id", "name")
    }
    shown = {names.get(str(key), str(key)): val for key, val in values.items()}
    return shown if len(shown) == len(values) else value


def _sent_messages(item: ExperimentRunItem) -> list | None:
    """The rendered messages of the call, kept in the attempt's sealed receipt."""
    receipt = (item.metadata or {}).get(RUN_WRITE_METADATA_KEY)
    receipt = receipt.get("result_receipt") if isinstance(receipt, dict) else None
    evidence = receipt.get("prompt_evidence") if isinstance(receipt, dict) else None
    messages = evidence.get("messages") if isinstance(evidence, dict) else None
    return messages if isinstance(messages, list) else None


def _end_time(start: str | None, latency_ms: Any, fallback: str | None) -> str | None:
    try:
        return (
            datetime.fromisoformat(str(start)) + timedelta(milliseconds=latency_ms)
        ).isoformat()
    except (TypeError, ValueError, OverflowError):
        return fallback


def _recorded_span_entries(
    item: ExperimentRunItem, recorded: dict[str, Any], *, trace_id: str
) -> list[dict[str, Any]]:
    """The recorded spans as tracer's tree, ``{"observation_span", "children"}``.

    Two shapes are stored: one span described by the payload's own keys
    (build_recorded_trace_payload), and a ``spans`` list (a native prompt trial:
    the attempt and the model call in it). A listed span has no input or output
    of its own; the attempt's are the ones on the item.
    """
    error = recorded["error"] if recorded.get("error") is not None else item.error
    failed = bool(error) or (
        str(recorded.get("status") or item.status).lower()
        == ExperimentRunItem.Status.FAILED
    )
    message = error.get("message") if isinstance(error, dict) else error
    usage = item.token_usage if isinstance(item.token_usage, dict) else {}
    usage = {
        key: usage.get(key)
        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
    }
    given = _named_values(recorded["input"] if "input" in recorded else item.input)
    answer = recorded["output"] if "output" in recorded else item.output
    started = _iso(recorded.get("start_time") or getattr(item, "created_at", None))
    stored = [
        span
        for span in recorded.get("spans") or []
        if isinstance(span, dict) and span.get("id")
    ] or [
        {
            "id": recorded.get("root_span_id")
            or item.root_span_id
            or deterministic_recorded_trace_ids(
                item.run_id, item.example_id, item.trial_number
            )[1],
            "name": recorded.get("root_span_name") or DEFAULT_RECORDED_SPAN_NAME,
            "span_kind": recorded.get("observation_type") or "llm",
            "model": recorded.get("model"),
            "duration_ms": recorded.get("latency_ms", item.latency_ms),
            "end_time": _iso(
                recorded.get("end_time") or getattr(item, "updated_at", None)
            ),
            "span_attributes": recorded.get("attributes"),
        }
    ]
    roots: list[dict[str, Any]] = []
    entries: dict[str, dict[str, Any]] = {}
    for span in stored:
        kind = str(span.get("observation_type") or span.get("span_kind") or "unknown")
        kind = kind.strip().lower()
        # The attempt's tokens and cost are those of its one model call.
        calls_model = kind == "llm"
        attrs = span.get("span_attributes")
        attrs = dict(attrs) if isinstance(attrs, dict) else {}
        attrs.setdefault(RUN_ID_ATTRIBUTE, str(item.run_id))
        attrs.setdefault(EXAMPLE_ATTRIBUTE, str(item.example_id))
        attrs.setdefault(TRIAL_ATTRIBUTE, item.trial_number)
        model = span.get("model") or attrs.get("llm.model_name")
        start = _iso(span.get("start_time")) or started
        latency_ms = span.get("latency_ms", span.get("duration_ms"))
        parent = span.get("parent_span_id")
        # A parent is listed before its children.
        above = entries.get(str(parent)) if parent else None
        entry: dict[str, Any] = {
            "observation_span": {
                "id": str(span["id"]),
                "project": recorded.get("project_id"),
                "project_version": None,
                "trace": trace_id,
                "parent_span_id": str(parent) if parent else None,
                "name": str(span.get("name") or DEFAULT_RECORDED_SPAN_NAME),
                "observation_type": kind,
                "start_time": start,
                "end_time": _end_time(start, latency_ms, _iso(span.get("end_time"))),
                "latency_ms": latency_ms,
                # What a stored answer that was only scored has for a model.
                "model": model if model not in _NO_MODEL else None,
                "input": (_sent_messages(item) if calls_model else None) or given,
                "output": answer,
                **(usage if calls_model else dict.fromkeys(usage)),
                "cost": item.cost if calls_model else None,
                "status": "ERROR" if failed else "OK",
                "status_message": str(message) if message else None,
                "tags": [],
                "metadata": {"source": RECORDED_TRACE_METADATA_KEY},
                "span_events": [],
                "span_attributes": attrs,
            },
            "children": [],
            "eval_scores": [],
            "annotations": [],
        }
        entries[str(span["id"])] = entry
        (roots if above is None else above["children"]).append(entry)
    return roots


def store_trace_id(recorded: str) -> str:
    """The span store's form of a recorded trace id. The SDK records the
    OpenTelemetry id (32 hex digits); the span store (fi-collector) keeps it
    as a dashed UUID string, the form the trace view and its links use."""
    recorded = str(recorded).strip()
    if _OTEL_TRACE_ID.fullmatch(recorded):
        return str(uuid.UUID(hex=recorded))
    return recorded


@dataclass(frozen=True)
class RunTracePage:
    traces: list[dict[str, Any]]
    not_joined: list[dict[str, Any]]
    items_with_trace: int
    limit: int
    offset: int
    has_more: bool


# (trace id, recorded root span id or None) of each page item -> what the span
# store holds of each: its served project, live span count and root span row
ReadTraces = Callable[[list[tuple[str, str | None]]], dict[str, "TraceRoot"]]


def _attributes(row: dict[str, Any]) -> dict[str, Any]:
    from tracer.services.clickhouse.v2.span_reader import merge_span_attributes

    return merge_span_attributes(
        row.get("attrs_string"),
        row.get("attrs_number"),
        row.get("attrs_bool"),
        row.get("span_attributes"),
    )


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _default_reader(project_ids: list[str]) -> ReadTraces:
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
    from tracer.services.clickhouse.v2.trace_root_reads import read_trace_roots

    analytics = V2AnalyticsQueryService()

    def read(wanted: list[tuple[str, str | None]]) -> dict[str, TraceRoot]:
        return read_trace_roots(
            analytics=analytics, project_ids=project_ids, wanted=wanted
        )

    return read


def list_run_traces(
    run: ExperimentRun,
    *,
    project_ids: Iterable[str],
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    read_traces: ReadTraces | None = None,
) -> RunTracePage:
    """A page of the run's items that recorded a trace (dataset row order), read
    from the span store in one bounded read for the page; each listed only
    when its root span carries this run's id. ``read_traces`` (tests) maps
    the page's (trace id, recorded root span id) pairs to what is stored."""
    limit = max(1, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))
    project_ids = [str(p) for p in project_ids]
    items = (
        ExperimentRunItem.no_workspace_objects.filter(run_id=run.id, deleted=False)
        .exclude(trace_id__isnull=True)
        .exclude(trace_id="")
    )
    total = items.count()
    page = list(
        run_items_in_dataset_order(items, run.dataset_version_id)[
            offset : offset + limit
        ]
    )
    if read_traces is not None:
        reader = read_traces
    elif project_ids:
        reader = _default_reader(project_ids)
    else:  # no project in scope: nothing can be read, so nothing is listed
        reader = lambda _wanted: {}  # noqa: E731
    wanted = [
        (store_trace_id(item.trace_id), item.root_span_id or None) for item in page
    ]
    run_id = str(run.id)
    has_recorded_fallback = any(
        _recorded_trace_for_item(item, run_id=run_id, trace_id=trace_id) is not None
        for item, (trace_id, _) in zip(page, wanted, strict=True)
    )
    if wanted:
        from tracer.services.clickhouse.v2.trace_detail_reads import (
            TraceDetailReadUnavailable,
        )

        try:
            stored = reader(wanted)
        except TraceDetailReadUnavailable:
            if read_traces is None and has_recorded_fallback:
                stored = {}
            else:
                raise
    else:
        stored = {}
    source = (run.metadata or {}).get("trace_source")
    picked_from = (
        str(source.get("project_id") or "") if isinstance(source, dict) else ""
    )
    traces: list[dict[str, Any]] = []
    not_joined: list[dict[str, Any]] = []
    for item, (trace_id, _) in zip(page, wanted, strict=True):
        base = {
            "trace_id": trace_id,
            "root_span_id": item.root_span_id,
            "example_id": str(item.example_id),
            "trial_number": item.trial_number,
            "item_status": item.status,
            "latency_ms": item.latency_ms,
            "tokens": _tokens(item.token_usage),
            "cost_usd": item.cost,
        }
        found = stored.get(trace_id)
        root = found.root if found is not None else None
        if found is None or root is None:
            recorded = _recorded_trace_for_item(item, run_id=run_id, trace_id=trace_id)
            if recorded is not None:
                traces.append(
                    {
                        **base,
                        "root_span_id": item.root_span_id
                        or recorded.get("root_span_id"),
                        "trace_run_id": run_id,
                        "project_id": recorded.get("project_id") or None,
                        "root_span_name": recorded.get("root_span_name")
                        or DEFAULT_RECORDED_SPAN_NAME,
                        "start_time": _iso(recorded.get("start_time")),
                        "span_count": int(recorded.get("span_count") or 1),
                        "trace_example_id": (
                            str(recorded["example_id"])
                            if recorded.get("example_id")
                            else str(item.example_id)
                        ),
                        "trace_trial": recorded.get("trial_number", item.trial_number),
                        "source": RECORDED_TRACE_METADATA_KEY,
                    }
                )
                continue
            not_joined.append({**base, "reason": NOT_FOUND, "trace_run_id": None})
            continue
        attrs = _attributes(root)
        trace_run_id = attrs.get(RUN_ID_ATTRIBUTE)
        trace_run_id = str(trace_run_id) if trace_run_id not in (None, "") else None
        # The spans of a picked trace are older than the run and can't name it.
        picked = bool(picked_from) and str(found.project_id or "") == picked_from
        if trace_run_id != run_id and not picked:
            not_joined.append(
                {
                    **base,
                    "reason": OTHER_RUN if trace_run_id else NO_RUN_ID,
                    "trace_run_id": trace_run_id,
                }
            )
            continue
        traces.append(
            {
                **base,
                "trace_run_id": trace_run_id,
                "project_id": found.project_id or None,
                "root_span_name": root.get("name"),
                "start_time": _iso(root.get("start_time")),
                "span_count": found.span_count,
                "trace_example_id": (
                    str(attrs[EXAMPLE_ATTRIBUTE])
                    if attrs.get(EXAMPLE_ATTRIBUTE)
                    else None
                ),
                "trace_trial": attrs.get(TRIAL_ATTRIBUTE),
            }
        )
    return RunTracePage(
        traces=traces,
        not_joined=not_joined,
        items_with_trace=total,
        limit=limit,
        offset=offset,
        has_more=offset + len(page) < total,
    )
