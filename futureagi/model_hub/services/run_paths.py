"""Read-only path aggregates from persisted attempts and authorized span trees."""

import hashlib
from collections import Counter
from math import floor, isfinite
from time import monotonic
from typing import NoReturn

from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentRunItem
from model_hub.services.experiment_run_traces import _attributes, store_trace_id
from model_hub.services.experiment_run_writes import RunWriteError, _planned
from model_hub.services.persisted_run_comparison import _bindings
from model_hub.services.result_row_order import in_dataset_order
from model_hub.services.results_catalog import ResultsReadError, bounded_list
from model_hub.services.results_grid import assessed_scores
from model_hub.services.results_root_causes import pass_rule_keys
from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailReadUnavailable

MAX_SPANS = 100000
READ_SECONDS = 15
START, END = "__start__", "__end__"
RECORDED_TRACE_METADATA_KEY = "recorded_trace"
DEFAULT_RECORDED_SPAN_NAME = "native.prompt.trial"


class _NotJoined(TraceDetailReadUnavailable):
    """This attempt's trace is absent from the readable store, or its root does
    not prove it belongs to the attempt. Retrying cannot change that, so the
    attempt is left out like an attempt without a trace (``scored`` still
    counts it, ``attempts`` does not), as the Traces tab lists it not joined.
    Escaping the read, it still maps to the 503 of its base class."""

    def __init__(self) -> None:
        super().__init__("run_paths_not_joined")


def _unavailable() -> NoReturn:
    raise TraceDetailReadUnavailable("run_paths_incomplete")


def _not_joined() -> NoReturn:
    raise _NotJoined()


def _is_otel_enabled() -> bool:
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


def _recorded_trace_for_item(item, *, run_id: str, trace_id: str):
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
    recorded_example_id = recorded.get("example_id")
    if recorded_example_id is not None and str(recorded_example_id) != str(
        item.example_id
    ):
        return None
    recorded_trial = recorded.get("trial_number")
    if (
        recorded_trial is not None
        and recorded_trial != item.trial_number
        and str(recorded_trial) != str(item.trial_number)
    ):
        return None
    return recorded


def _recorded_trace_spans(item):
    """Build span-store-compatible span dicts from ``metadata['recorded_trace']``."""
    if not item.trace_id:
        return None
    canonical_tid = store_trace_id(item.trace_id)
    recorded = _recorded_trace_for_item(
        item, run_id=str(item.run_id), trace_id=canonical_tid
    )
    if recorded is None:
        return None

    recorded_spans = recorded.get("spans")
    if isinstance(recorded_spans, list) and recorded_spans:
        normalized = []
        for raw_span in recorded_spans:
            if not isinstance(raw_span, dict) or not raw_span.get("id"):
                return None
            span = dict(raw_span)
            raw_obs = span.get("observation_type")
            if isinstance(raw_obs, str) and raw_obs.strip():
                span["observation_type"] = raw_obs.strip().lower()
            # Native prompt trials record a span's time as ``duration_ms``.
            if span.get("latency_ms") is None:
                span["latency_ms"] = span.get("duration_ms")
            normalized.append(span)
        return normalized

    raw_sid = recorded.get("root_span_id") or item.root_span_id
    if raw_sid:
        root_span_id = str(raw_sid).strip()
    else:
        seed = f"{item.run_id}:{item.example_id}:{int(item.trial_number)}"
        root_span_id = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]

    root_span_name = str(recorded.get("root_span_name") or DEFAULT_RECORDED_SPAN_NAME)
    start_time = recorded.get("start_time")
    if start_time is None:
        start_time = getattr(item, "created_at", None)
    start_iso = (
        start_time.isoformat()
        if hasattr(start_time, "isoformat")
        else (str(start_time) if start_time is not None else "")
    )
    raw_obs_type = recorded.get("observation_type")
    obs_type = (
        str(raw_obs_type).strip().lower()
        if isinstance(raw_obs_type, str) and raw_obs_type.strip()
        else "llm"
    )
    latency_ms = (
        recorded.get("latency_ms")
        if recorded.get("latency_ms") is not None
        else item.latency_ms
    )
    total_tokens = recorded.get("total_tokens")
    if total_tokens is None and isinstance(item.token_usage, dict):
        total_tokens = item.token_usage.get("total_tokens")
    cost = recorded.get("cost") if recorded.get("cost") is not None else item.cost
    raw_attrs = recorded.get("attributes")
    span_attrs = dict(raw_attrs) if isinstance(raw_attrs, dict) else {}
    span_attrs.setdefault("fi.experiment.run_id", str(item.run_id))
    span_attrs.setdefault("fi.experiment.example_id", str(item.example_id))
    span_attrs.setdefault("fi.experiment.trial", item.trial_number)
    return [
        {
            "id": root_span_id,
            "parent_span_id": None,
            "name": root_span_name,
            "observation_type": obs_type,
            "start_time": start_iso,
            "latency_ms": latency_ms,
            "total_tokens": total_tokens,
            "cost": cost,
            "span_attributes": span_attrs,
        }
    ]


def _number(value):
    if type(value) in (int, float) and isfinite(value) and value >= 0:
        return value
    return 0


def _reader(project_ids, deadline):
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        TraceDetailNotFound,
        read_trace_detail,
    )

    if not project_ids:
        _unavailable()
    analytics = V2AnalyticsQueryService()

    def read(trace_id):
        remaining = int((deadline - monotonic()) * 1000)
        if remaining < 25 or not project_ids:
            _unavailable()
        try:
            detail = read_trace_detail(
                analytics=analytics,
                project_ids=project_ids,
                trace_id=trace_id,
                include_annotations=False,
                deadline_ms=remaining,
            )
        except TraceDetailNotFound:
            _not_joined()
        if str(detail.project_id) not in project_ids:
            _unavailable()
        return detail.spans

    return read


def _outcome(item, bindings):
    error = item.error if isinstance(item.error, dict) else {}
    if item.status not in {"completed", "failed"}:
        return None
    if item.status == "failed" or item.error is not None:
        return None if error.get("kind") in {"infra", "infrastructure"} else (True, [])
    scores = assessed_scores(item.score_refs, bindings)
    failed = [key for key, score in scores.items() if score["passed"] is False]
    rules = pass_rule_keys(bindings)
    if failed:
        return True, failed
    if bindings and (not rules or any(scores[key]["passed"] is None for key in rules)):
        return None  # Unknown is not a successful, scored attempt.
    return False, []


def _trace_steps(item, spans):
    """Prove the root join, then select only descendants of that root."""
    spans = sorted(spans, key=lambda s: (str(s.get("start_time", "")), str(s["id"])))
    by_id = {str(span["id"]): span for span in spans}
    if len(by_id) != len(spans):
        _unavailable()  # Physical span versions may reuse an id: never guess.
    roots = [s for s in spans if not s.get("parent_span_id")]
    root = (
        by_id.get(item.root_span_id)
        if item.root_span_id
        else (roots[0] if len(roots) == 1 else None)
    )
    if root is None:
        _not_joined()
    attrs = _attributes(root)
    if str(attrs.get("fi.experiment.run_id")) != str(item.run_id):
        _not_joined()
    for key, wanted in (
        ("fi.experiment.example_id", item.example_id),
        ("fi.experiment.trial", item.trial_number),
    ):
        value = attrs.get(key)
        if value is not None and value != wanted and str(value) != str(wanted):
            _not_joined()
    root_id = str(root["id"])

    def belongs(span):
        seen = set()
        while span and str(span["id"]) not in seen:
            ident = str(span["id"])
            seen.add(ident)
            if ident == root_id:
                return True
            span = by_id.get(str(span.get("parent_span_id", "")))
        return False

    tree = []
    for span in spans:
        if not belongs(span):
            continue
        attrs = _attributes(span)
        for key, wanted in (
            ("fi.experiment.run_id", item.run_id),
            ("fi.experiment.example_id", item.example_id),
            ("fi.experiment.trial", item.trial_number),
        ):
            value = attrs.get(key)
            if value is not None and value != wanted and str(value) != str(wanted):
                _unavailable()
        graph_id = attrs.get("graph.node.id")
        tree.append(
            {
                "id": str(span["id"]),
                "parent": str(span.get("parent_span_id") or ""),
                "name": str(span.get("name") or "Unnamed span"),
                "graph_id": str(graph_id) if graph_id else None,
                "type": {"generation": "llm", "retrieval": "retriever"}.get(
                    span.get("observation_type"),
                    span.get("observation_type") or "llm",
                ),
                "ms": _number(span.get("latency_ms")),
                "tokens": _number(span.get("total_tokens")),
                "cost": _number(span.get("cost")),
            }
        )
    top = [s["id"] for s in tree if s["parent"] == root_id]
    if not top and root.get("name") != "experiment.trial":
        top = [root_id]
    return tree, top


def _visits(item, tree, top, graph_nodes, failures):
    selected = (
        [s for s in tree if s["graph_id"]]
        if graph_nodes
        else [s for s in tree if s["id"] in top]
    )
    visits = [
        {**s, "name": s["graph_id"] if graph_nodes else s["name"], "checks": set()}
        for s in selected
    ]
    by_id = {s["id"]: s for s in tree}
    chosen = {v["id"]: v for v in visits}
    end = set(failures)
    if not end:
        return visits, end
    for ref in item.score_refs:
        key = str(ref.get("metric_id"))
        if key not in end:
            continue
        if ref.get("trace_id") and store_trace_id(ref["trace_id"]) != store_trace_id(
            item.trace_id
        ):
            continue
        span_id, seen = str(ref.get("span_id") or ""), set()
        while span_id in by_id and span_id not in seen:
            seen.add(span_id)
            if span_id in chosen:
                chosen[span_id]["checks"].add(key)
                end.remove(key)
                break
            span_id = by_id[span_id]["parent"]
    return visits, end


def _node(name, kind):
    return {
        "id": name,
        "name": name,
        "type": kind,
        "span_count": 0,
        "avg_latency_ms": 0,
        "total_tokens": 0,
        "total_cost": 0,
        "error_count": 0,
        "trace_count": 0,
        "failing_checks": {},
    }


def _aggregate(run, attempts, graph_nodes, scored):
    paths, nodes, edges = {}, {}, {}  # type: ignore[var-annotated]
    end_checks = Counter()  # type: ignore[var-annotated]
    n = failed_total = 0
    for item, failed, checks, tree, top in attempts:
        visits, end = _visits(item, tree, top, graph_nodes, checks)
        if not visits:
            continue
        n += 1
        failed_total += int(failed)
        steps, step_checks = [], []  # type: ignore[var-annotated]
        seen_nodes, seen_edges, seen_checks = set(), set(), set()  # type: ignore[var-annotated]
        for visit in visits:
            name = visit["name"]
            if name in {START, END}:
                _unavailable()  # Real nodes cannot alias graph sentinels.
            if steps and steps[-1]["name"] == name:
                steps[-1]["repeat"] += 1
            else:
                steps.append({"name": name, "repeat": 1})
                step_checks.append(set())
            step_checks[-1].update(visit["checks"])
            node = nodes.setdefault(name, _node(name, visit["type"]))
            node["span_count"] += 1
            node["avg_latency_ms"] += visit["ms"]
            node["total_tokens"] += visit["tokens"]
            node["total_cost"] += visit["cost"]
            seen_nodes.add(name)
            seen_checks.update((name, check) for check in visit["checks"])
        ident = " → ".join(
            s["name"] + (f" ×{s['repeat']}" if s["repeat"] > 1 else "") for s in steps
        )
        # Tuple identity avoids combining different paths with delimiter names.
        identity = tuple((s["name"], s["repeat"]) for s in steps)
        path = paths.setdefault(
            identity,
            {
                "id": ident,
                "steps": steps,
                "attempts": 0,
                "failed": 0,
                "rows": {},
                "checks": [Counter() for _ in steps],
            },
        )
        path["attempts"] += 1
        path["failed"] += int(failed)
        row = str(item.example_id)
        path["rows"][row] = path["rows"].get(row, False) or failed
        for counts, names in zip(path["checks"], step_checks, strict=True):
            counts.update(names)
        for name in seen_nodes:
            nodes[name]["trace_count"] += 1
            nodes[name]["error_count"] += int(failed)
        for name, check in seen_checks:
            counts = nodes[name]["failing_checks"]
            counts[check] = counts.get(check, 0) + 1
        end_checks.update(end)
        sequence = [START, *[v["name"] for v in visits], END]
        # Adjacent pairs deliberately stop before the unmatched last element.
        for source, target in zip(sequence, sequence[1:], strict=False):
            edge = edges.setdefault(
                (source, target),
                {
                    "source": source,
                    "target": target,
                    "transition_count": 0,
                    "avg_latency_ms": 0,
                    "total_tokens": 0,
                    "total_cost": 0,
                    "error_count": 0,
                    "trace_count": 0,
                    "is_self_loop": source == target,
                },
            )
            edge["transition_count"] += 1
            seen_edges.add((source, target))
        for key in seen_edges:
            edges[key]["trace_count"] += 1
            edges[key]["error_count"] += int(failed)
    result_paths = []
    ordered = sorted(
        paths.values(),
        key=lambda p: (-p["attempts"], -p["failed"], p["id"]),
    )
    if len({p["id"] for p in ordered}) != len(ordered):
        _unavailable()  # The client compares by textual id: never merge a collision.
    for index, path in enumerate(ordered, 1):
        rows = sorted(path.pop("rows").items(), key=lambda row: (not row[1], row[0]))
        for step, checks in zip(path["steps"], path.pop("checks"), strict=True):
            if checks:
                step["failing_checks"] = dict(sorted(checks.items()))
        result_paths.append(
            {
                **path,
                "key": f"p{index}",
                "share": path["attempts"] / n,
                "fail_share": path["failed"] / path["attempts"],
                "example_rows": [row for row, _ in rows[:6]],
                "example_labels": [None for _ in rows[:6]],
                "example_count": len(rows),
            }
        )
    for node in nodes.values():
        if any(
            not isfinite(node[key])
            for key in (
                "avg_latency_ms",
                "total_tokens",
                "total_cost",
            )
        ):
            _unavailable()
        node["avg_latency_ms"] = floor(
            node["avg_latency_ms"] / node["span_count"] + 0.5
        )
        node["total_cost"] = round(node["total_cost"], 6)
    start, end = _node(START, "start"), _node(END, "end")
    start.update(name="Start", trace_count=n, error_count=failed_total)
    end.update(
        name="End",
        trace_count=n,
        error_count=failed_total,
        failing_checks=dict(sorted(end_checks.items())),
    )
    edge_list = list(edges.values())
    return {
        "run_id": str(run.id),
        "label": f"#{run.ordinal}" if run.ordinal else None,
        "scored": scored,
        "attempts": n,
        "failed": failed_total,
        "node_source": "graph_nodes" if graph_nodes else "span_names",
        "paths": result_paths,
        "graph": {
            "nodes": [start, *nodes.values(), end] if n else [],
            "edges": edge_list,
            "path_edges": edge_list,
        },
    }


def _named(checks, names):
    """Counts per evaluator name; the page prints the key it gets."""
    out = Counter()  # type: ignore[var-annotated]
    for key, count in checks.items():
        out[names.get(key) or "A check"] += count
    return dict(sorted(out.items()))


def _row_labels(run):
    """Each planned example as the results grid names it (build_rows): its
    external id, else its row's number in the dataset. Empty when the grid could
    not show the run either."""
    try:
        planned = {example_id for example_id, _ in _planned(run)}
    except RunWriteError:
        return {}
    examples = bounded_list(
        DatasetVersionItem.no_workspace_objects.filter(
            dataset_version_id=run.dataset_version_id,
            example_id__in=planned,
            deleted=False,
        ).only("example_id", "external_id", "metadata", "legacy_row", "created_at"),
        ("metadata",),
    )
    if len(examples) != len(planned):
        return {}
    return {
        str(example.example_id): example.external_id or str(place + 1)
        for example, place in in_dataset_order(run.dataset_version_id, examples)
    }


def _name_checks_and_rows(run, result, bindings):
    """Replace metric ids by evaluator names and fill the example rows' labels."""
    names = {
        str(pk): name
        for pk, name in UserEvalMetric._base_manager.filter(
            id__in=list(bindings)
        ).values_list("id", "name")
    }
    labels = _row_labels(run) if result["paths"] else {}
    for path in result["paths"]:
        path["example_labels"] = [labels.get(row) for row in path["example_rows"]]
        for step in path["steps"]:
            if "failing_checks" in step:
                step["failing_checks"] = _named(step["failing_checks"], names)
    for node in result["graph"]["nodes"]:
        node["failing_checks"] = _named(node["failing_checks"], names)


def run_paths(run, *, project_ids, deadline=None):
    deadline = deadline if deadline is not None else monotonic() + READ_SECONDS
    items = bounded_list(
        ExperimentRunItem.no_workspace_objects.filter(run=run, deleted=False)
        .only(
            "run_id",
            "example_id",
            "trial_number",
            "status",
            "trace_id",
            "root_span_id",
            "error",
            "score_refs",
            "latency_ms",
            "token_usage",
            "cost",
            "metadata",
            "created_at",
        )
        .order_by("example_id", "trial_number", "id"),
        ("error", "score_refs", "metadata", "token_usage"),
    )
    try:
        bindings = _bindings(run)
    except RunWriteError as exc:
        raise ResultsReadError("Stored evaluator bindings are malformed") from exc
    otel_enabled = _is_otel_enabled()
    attempts, scored, total_spans = [], 0, 0
    read = None
    reader_unavailable = False
    for item in items:
        if monotonic() >= deadline:
            _unavailable()
        outcome = _outcome(item, bindings)
        if outcome is None:
            continue
        scored += 1
        if not item.trace_id:
            continue
        recorded_spans = _recorded_trace_spans(item)
        spans = None
        if not otel_enabled and recorded_spans is not None:
            spans = recorded_spans
        else:
            if not reader_unavailable and read is None:
                try:
                    read = _reader(project_ids, deadline)
                except TraceDetailReadUnavailable:
                    if recorded_spans is not None:
                        reader_unavailable = True
                    else:
                        raise
            if read is not None:
                try:
                    spans = read(store_trace_id(item.trace_id))
                except _NotJoined:
                    spans = recorded_spans
                except TraceDetailReadUnavailable:
                    if recorded_spans is not None:
                        spans = recorded_spans
                    else:
                        raise
            elif recorded_spans is not None:
                spans = recorded_spans
            else:
                _unavailable()
        if spans is None:
            continue  # Not in the readable store: left out, as on the Traces tab.
        total_spans += len(spans)
        if total_spans > MAX_SPANS:
            _unavailable()
        try:
            tree, top = _trace_steps(item, spans)
        except _NotJoined:
            if spans is recorded_spans:
                raise  # Our own recorded metadata disagrees: fail closed.
            continue  # Another run's or an unprovable root: never shown as ours.
        attempts.append((item, *outcome, tree, top))
    # Mixed instrumentation must not silently drop the span-only attempts.
    traced = [a for a in attempts if a[4] or any(s["graph_id"] for s in a[3])]
    graph_nodes = bool(traced) and all(any(s["graph_id"] for s in a[3]) for a in traced)
    result = _aggregate(run, attempts, graph_nodes, scored)
    _name_checks_and_rows(run, result, bindings)
    if monotonic() >= deadline:
        _unavailable()
    return result
