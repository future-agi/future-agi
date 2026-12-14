"""Score traces a person already sent to Observe as an experiment run.

The run reads the ROOT spans of one Observe project (bounded, inside the
caller's project scope), matches each span to a dataset-version item by a
span attribute (default ``example_id``: the item's example id, or its stored
external id), records the span's output as that item's result of an
external-kind run, and scores the recorded rows with the run's evaluators the
way any recorded external run is scored (``admit_external_run_evaluation``).

Nothing is guessed: a span whose key names no item is counted and listed as
unmatched. Two spans for one item become trials 1..n, ordered by start time.
A preview reads and matches only; it creates nothing.

The span read is injectable (``read_spans``) so tests use a fake reader.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import (
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.experiment_run_ingestion import (
    ExternalRunResultInput,
    ingest_external_run_results,
)
from model_hub.services.experiment_run_writes import RunWriteError

MAX_SPANS = 5000
BATCH_SIZE = 100
UNMATCHED_LISTED = 50
DEFAULT_MATCH_KEY = "example_id"
SOURCE_KIND = "traces"

# (project id, window start, window end, attribute filters, limit) -> root span rows
ReadSpans = Callable[..., list[dict[str, Any]]]


class TooManySpans(ValueError):
    """More than ``MAX_SPANS`` root spans match the read."""


@dataclass(frozen=True)
class SpanFilter:
    column: str
    op: str
    value: Any


@dataclass
class MatchResult:
    matched: list[tuple[DatasetVersionItem, int, dict[str, Any]]] = field(
        default_factory=list
    )  # (item, trial number, span)
    unmatched: list[dict[str, Any]] = field(default_factory=list)
    spans_read: int = 0
    duplicates: int = 0

    def counts(self) -> dict[str, Any]:
        return {
            "matched": len(self.matched),
            "unmatched": len(self.unmatched),
            "unmatched_span_ids": [
                str(span["id"]) for span in self.unmatched[:UNMATCHED_LISTED]
            ],
            "spans_read": self.spans_read,
            "duplicates": self.duplicates,
        }


def _default_read_spans(
    *,
    project_id: str,
    start: datetime | None,
    end: datetime | None,
    filters: Sequence[SpanFilter],
    limit: int,
) -> list[dict[str, Any]]:
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    try:
        from tracer.services.clickhouse.v2.trace_run_reads import (
            AttributeEquals,
            read_project_root_spans,
        )
    except ImportError:
        from model_hub._compat.trace_run_reads import (
            AttributeEquals,
            read_project_root_spans,
        )

    return read_project_root_spans(
        analytics=V2AnalyticsQueryService(),
        project_id=project_id,
        start=start,
        end=end,
        filters=tuple(AttributeEquals(f.column, str(f.value)) for f in filters),
        limit=limit,
    )


def _attributes(row: dict[str, Any]) -> dict[str, Any]:
    from tracer.services.clickhouse.v2.span_reader import merge_span_attributes

    return merge_span_attributes(
        row.get("attrs_string"),
        row.get("attrs_number"),
        row.get("attrs_bool"),
        row.get("span_attributes"),
    )


def _key_value(row: dict[str, Any], match_key: str) -> str | None:
    attrs = _attributes(row)
    for name in (match_key, f"metadata.{match_key}"):
        value = attrs.get(name)
        if value is not None and str(value).strip() != "":
            return str(value).strip()
    return None


def _start_sort(row: dict[str, Any]) -> tuple[str, str]:
    start = row.get("start_time")
    text = start.isoformat() if hasattr(start, "isoformat") else str(start or "")
    return text, str(row.get("id") or "")


def match_spans(
    version: DatasetVersion, spans: Iterable[dict[str, Any]], match_key: str
) -> MatchResult:
    """Match each span to an item of the version by its key; never guess."""
    items = list(
        DatasetVersionItem.no_workspace_objects.filter(
            dataset_version=version, deleted=False
        )
    )
    by_example = {str(item.example_id): item for item in items}
    by_external = {item.external_id: item for item in items if item.external_id}
    result = MatchResult()
    per_item: dict[str, list[dict[str, Any]]] = {}
    for span in sorted(spans, key=_start_sort):
        result.spans_read += 1
        value = _key_value(span, match_key)
        item = None
        if value is not None:
            try:
                item = by_example.get(str(uuid.UUID(value)))
            except ValueError:
                item = None
            if item is None:
                item = by_external.get(value)
        if item is None:
            result.unmatched.append(span)
            continue
        per_item.setdefault(str(item.example_id), []).append(span)
    for key, matched in per_item.items():
        for trial, span in enumerate(matched, start=1):
            result.matched.append((by_example[key], trial, span))
        result.duplicates += len(matched) - 1
    result.matched.sort(key=lambda m: (str(m[0].example_id), m[1]))
    return result


def read_and_match(
    *,
    version: DatasetVersion,
    project_id: str,
    match_key: str,
    start: datetime | None,
    end: datetime | None,
    filters: Sequence[SpanFilter],
    read_spans: ReadSpans | None = None,
) -> MatchResult:
    reader = read_spans or _default_read_spans
    spans = reader(
        project_id=str(project_id),
        start=start,
        end=end,
        filters=list(filters),
        limit=MAX_SPANS + 1,
    )
    if len(spans) > MAX_SPANS:
        raise TooManySpans(
            f"More than {MAX_SPANS} root spans match; narrow the time window "
            "or add a filter."
        )
    return match_spans(version, spans, match_key)


def _json_or_text(raw: Any) -> Any:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _usage(span: dict[str, Any]) -> dict[str, int] | None:
    usage = {
        name: int(span[name])
        for name in ("prompt_tokens", "completion_tokens", "total_tokens")
        if span.get(name)
    }
    return usage or None


def _result(
    item: DatasetVersionItem, trial: int, span: dict[str, Any]
) -> ExternalRunResultInput:
    failed = str(span.get("status") or "").upper() == "ERROR"
    latency = span.get("latency_ms")
    return ExternalRunResultInput(
        example_id=item.example_id,
        trial_number=trial,
        receipt_key=f"span:{span['trace_id']}:{span['id']}"[:255],
        status="failed" if failed else "completed",
        output=None if failed else _json_or_text(span.get("output")),
        error=(
            {"message": span.get("status_message") or "span ended in error"}
            if failed
            else None
        ),
        trace_id=str(span["trace_id"]),
        root_span_id=str(span["id"]),
        latency_ms=float(latency) if latency is not None else None,
        token_usage=_usage(span),
    )


def _mapping_for(metric: UserEvalMetric, item: ExperimentRunItem) -> dict[str, str]:
    """Evaluator input name -> a stored path of the recorded item."""
    config = metric.config if isinstance(metric.config, dict) else {}
    configured = config.get("mapping")
    if not isinstance(configured, dict) or not configured:
        keys = (metric.template.config or {}).get("required_keys") or []
        configured = {key: key for key in keys}
    mapping: dict[str, str] = {}
    for name, column in configured.items():
        column = str(column)
        for root in ("input", "expected", "output"):
            value = getattr(item, root)
            if isinstance(value, dict) and column in value:
                mapping[str(name)] = f"{root}.{column}"
                break
        else:
            mapping[str(name)] = "output"
    return mapping or {"output": "output"}


def _score(
    *,
    run: ExperimentRun,
    actor,
    metrics: Sequence[UserEvalMetric],
    items: Sequence[ExperimentRunItem],
) -> list[dict[str, Any]]:
    from model_hub.services.external_run_evaluations import (
        admit_external_run_evaluation,
    )

    completed = [item for item in items if item.status == "completed"]
    scoring: list[dict[str, Any]] = []
    for metric in metrics:
        if not completed:
            break
        mapping = _mapping_for(metric, completed[0])
        for start in range(0, len(completed), BATCH_SIZE):
            chunk = completed[start : start + BATCH_SIZE]
            child_id = uuid.uuid5(run.id, f"{metric.id}:{start // BATCH_SIZE}")
            entry: dict[str, Any] = {"metric_id": str(metric.id)}
            try:
                child = admit_external_run_evaluation(
                    parent=run,
                    actor=actor,
                    run_id=child_id,
                    evaluator_metric_id=metric.id,
                    item_ids=[item.id for item in chunk],
                    mapping=mapping,
                )
                entry["run_id"] = str(child.id)
            except RunWriteError as exc:
                entry["error"] = str(exc)
            scoring.append(entry)
    return scoring


def create_trace_run(
    *,
    version: DatasetVersion,
    actor,
    project_id: str,
    match: MatchResult,
    match_key: str,
    window: dict[str, Any] | None,
    filters: Sequence[SpanFilter],
    metrics: Sequence[UserEvalMetric],
    experiment: ExperimentsTable | None,
    run_id: uuid.UUID | None,
) -> tuple[ExperimentRun, list[dict[str, Any]]]:
    """Create the external-kind run, record each matched span, score the rows."""
    if not match.matched:
        raise RunWriteError("No span matched a dataset row; nothing to run")
    run = create_experiment_run(
        run_id=run_id or uuid.uuid4(),
        dataset_version=version,
        created_by=actor,
        task_kind="external",
        expected_items=[(item.example_id, trial) for item, trial, _ in match.matched],
        experiment=experiment,
        evaluator_metrics=list(metrics),
        model_config={"source": SOURCE_KIND, "project_id": str(project_id)},
        metadata={
            "trace_source": {
                "project_id": str(project_id),
                "match_key": match_key,
                "window": window,
                "filters": [
                    {"column": f.column, "op": f.op, "value": f.value} for f in filters
                ],
            }
        },
    )
    results = [_result(item, trial, span) for item, trial, span in match.matched]
    for start in range(0, len(results), BATCH_SIZE):
        ingest_external_run_results(
            run_id=run.id,
            organization_id=version.organization_id,
            workspace_id=version.workspace_id,
            results=results[start : start + BATCH_SIZE],
        )
    run = ExperimentRun.no_workspace_objects.select_related(
        "dataset_version__dataset"
    ).get(id=run.id)
    recorded = list(
        ExperimentRunItem.no_workspace_objects.filter(run=run, deleted=False).order_by(
            "example_id", "trial_number"
        )
    )
    scoring = _score(run=run, actor=actor, metrics=metrics, items=recorded)
    return run, scoring
