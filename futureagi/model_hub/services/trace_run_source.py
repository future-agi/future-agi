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
import re
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from model_hub.models.choices import SourceChoices
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Column
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import (
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.services.dataset_table_format import stored_column_role
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.experiment_run_ingestion import (
    ExternalRunResultInput,
    ingest_external_run_results,
)
from model_hub.services.experiment_run_writes import RunWriteError
from model_hub.services.recorded_evaluators import recorded_version

MAX_SPANS = 5000
BATCH_SIZE = 100
# The ingestion takes 1 MiB for one result and 2 MiB for a batch, encoded.
MAX_OUTPUT_BYTES = 500_000
MAX_BATCH_BYTES = 1_000_000
UNMATCHED_LISTED = 50
DEFAULT_MATCH_KEY = "example_id"
SOURCE_KIND = "traces"

#: Columns that hold what a dataset's prompts and evaluations answered.
_GENERATED = (SourceChoices.RUN_PROMPT.value, SourceChoices.EVALUATION.value)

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
    from tracer.services.clickhouse.v2.trace_run_reads import (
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
    text = start.isoformat() if hasattr(start, "isoformat") else str(start or "")  # type: ignore[union-attr]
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
    error = None
    if str(span.get("status") or "").upper() == "ERROR":
        error = {"message": span.get("status_message") or "span ended in error"}
    elif len(str(span.get("output") or "").encode()) > MAX_OUTPUT_BYTES:
        error = {"message": "The trace's output is too large to score."}
    latency = span.get("latency_ms")
    return ExternalRunResultInput(
        example_id=item.example_id,
        trial_number=trial,
        receipt_key=f"span:{span['trace_id']}:{span['id']}"[:255],
        status="failed" if error else "completed",
        # As text, like a dataset cell: an evaluation compares str() of what it
        # gets, and Python writes parsed JSON, true and 12.50 differently.
        output=None if error else span.get("output") or None,
        error=error,
        trace_id=str(span["trace_id"]),
        root_span_id=str(span["id"]),
        latency_ms=float(latency) if latency is not None else None,
        token_usage=_usage(span),  # type: ignore[arg-type]
    )


def _batches(
    results: Sequence[ExternalRunResultInput],
) -> Iterable[list[ExternalRunResultInput]]:
    """Batches the ingestion accepts: by number, and by size with room for the rest."""
    batch: list[ExternalRunResultInput] = []
    size = 0
    for result in results:
        added = len(json.dumps(result.output).encode())
        if batch and (len(batch) == BATCH_SIZE or size + added > MAX_BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(result)
        size += added
    if batch:
        yield batch


#: Settings that hold a judge's prompt: its {{names}} are the evaluation's inputs.
_PROMPT_SETTINGS = ("rule_prompt", "criteria", "instructions")


def _names_columns(settings: Any) -> bool:
    """Whether a setting holds a {{column}} that the engine fills in from the row.

    The same settings as EvaluationRunner.update_config_list_values; a recorded
    trace has no dataset row to read them from.
    """
    if not isinstance(settings, dict):
        return False
    return any(
        isinstance(text, str) and re.search(r"\{\{.*?\}\}", text)
        for name, value in settings.items()
        if name not in _PROMPT_SETTINGS
        for text in (value if isinstance(value, list) else [value])
    )


@dataclass
class ScoringPlan:
    """What each picked evaluation reads of a trace and its row, or why it can't."""

    mappings: dict[str, dict[str, str]] = field(default_factory=dict)
    refused: dict[str, str] = field(default_factory=dict)

    def refusals(self) -> list[dict[str, Any]]:
        return [
            {"metric_id": metric_id, "error": error}
            for metric_id, error in self.refused.items()
        ]


def scoring_plan(
    metrics: Sequence[UserEvalMetric],
    version: DatasetVersion,
    match: MatchResult,
) -> ScoringPlan:
    """Decide every evaluation's inputs before anything is created or charged."""
    plan = ScoringPlan()
    references = _References(version, [item for item, _, _ in match.matched])
    for metric in metrics:
        try:
            plan.mappings[str(metric.id)] = references.mapping_of(metric)
        except RunWriteError as exc:
            plan.refused[str(metric.id)] = str(exc)
    return plan


class _References:
    """Turns an evaluation's dataset columns into paths of a recorded trace.

    The trace stands in for what the dataset holds as its output: the evaluator
    input named ``output``, a generated column, or a column marked as output (the
    rule of evalFromDatasetDefault in the app). Every other column is the row's.
    It stands in for one column only: two would be the same text, compared with
    itself.
    """

    def __init__(self, version: DatasetVersion, items: Sequence[DatasetVersionItem]):
        from model_hub.services.external_run_evaluations import version_columns

        dataset = version.dataset
        config = dataset.column_config
        config = config if isinstance(config, dict) else {}
        self.columns: dict[str, str] = {}  # id or name -> id
        self.names: dict[str, str] = {}
        self.outputs: set[str] = set()
        for column in Column.no_workspace_objects.filter(
            dataset=dataset, deleted=False
        ).order_by("-created_at", "-id"):
            key = str(column.id)
            # The earliest of several columns with one name, as a dataset run reads.
            self.columns[column.name] = self.columns[key] = key
            self.names[key] = column.name
            if (
                column.source in _GENERATED
                or stored_column_role(column.source, config.get(key)) == "output"
            ):
                self.outputs.add(key)
        self.inputs = [item.input for item in items]
        self.expected = [item.expected for item in items]
        # Rows saved from the table hold their cells by column id, an uploaded
        # version what its author named them.
        by_column = all(
            isinstance(row, dict) and isinstance(row.get("values"), dict)
            for row in self.inputs
        )
        self.table = version_columns(version) if by_column else frozenset()

    def mapping_of(self, metric: UserEvalMetric) -> dict[str, str]:
        from model_hub.services.external_run_evaluations import stored_refusal

        version = recorded_version(
            metric, metric.dataset.organization_id, metric.dataset.workspace_id
        )
        refusal = stored_refusal(metric.template, version.config_snapshot)
        if refusal:
            raise RunWriteError(refusal)
        config = metric.config if isinstance(metric.config, dict) else {}
        if _names_columns(config.get("config")):
            raise RunWriteError("Its settings read dataset columns by themselves.")
        configured = config.get("mapping")
        if not isinstance(configured, dict) or not configured:
            keys = (metric.template.config or {}).get("required_keys") or []
            configured = {key: key for key in keys}
        mapping: dict[str, str] = {}
        answers: set[str] = set()  # The columns that the trace stands in for.
        for name, value in configured.items():
            if value in (None, ""):
                continue
            path = mapping[str(name)] = self.path_of(str(name), value)
            if path.split(".")[0] == "output":
                reference, _ = self.split(value)
                answers.add(self.columns.get(reference, reference.lower()))
        if not answers:
            raise RunWriteError(
                "None of its inputs reads an output, so it can't score a trace. Map "
                "one to an output column in the dataset's evaluations."
            )
        if len(answers) > 1:
            raise RunWriteError(
                "Its inputs read more than one output column. A trace has one output, "
                "so it would be compared with itself."
            )
        return mapping

    def split(self, value: Any) -> tuple[str, str | None]:
        """The column, by id or name, and the JSON path that an input names."""
        from model_hub.views.eval_runner import _extract_column_id_and_path

        reference = str(value)
        if reference in self.columns:
            return reference, None
        return _extract_column_id_and_path(reference)  # type: ignore[no-any-return]  # untyped helper

    def path_of(self, name: str, value: Any) -> str:
        if str(value).lower() == "output":
            return "output"
        reference, path = self.split(value)
        # items[0].name is items.0.name in a stored path.
        rest = [part for part in re.split(r"[.\[\]]+", path or "") if part]
        column = self.columns.get(reference)
        if name == "output" or column in self.outputs:
            return ".".join(["output", *rest])
        if column is not None and column in self.table:
            return ".".join(["input", "values", column, *rest])
        # An uploaded version: a name every matched row holds.
        key = self.names.get(column or "", reference)
        for root, held in (("input", self.inputs), ("expected", self.expected)):
            if held and all(isinstance(row, dict) and key in row for row in held):
                return ".".join([root, key, *rest])
        raise RunWriteError(
            f"Its input {name} reads {self.names.get(column or '', 'a value')}, which "
            "the matched rows of this dataset version don't hold."
        )


def _score(
    *,
    run: ExperimentRun,
    actor,
    metrics: Sequence[UserEvalMetric],
    items: Sequence[ExperimentRunItem],
    plan: ScoringPlan,
) -> list[dict[str, Any]]:
    """Queue one scoring run per evaluation, over every answered trace."""
    from model_hub.services.external_run_evaluations import (
        _value,
        admit_external_run_evaluation,
        version_columns,
    )

    columns = version_columns(run.dataset_version)

    def readable(item, mapping):
        try:
            for path in mapping.values():
                _value(item, path, columns)
        except RunWriteError:
            return False
        return True

    completed = [item for item in items if item.status == "completed"]
    scoring = plan.refusals()
    for metric in metrics:
        mapping = plan.mappings.get(str(metric.id))
        if mapping is None:
            continue
        entry: dict[str, Any] = {"metric_id": str(metric.id)}
        scoring.append(entry)
        if not completed:
            entry["error"] = "Every matched trace ended in an error."
            continue
        # A path into JSON that one answer does not have must not stop the others.
        scored = [item.id for item in completed if readable(item, mapping)]
        skipped = len(completed) - len(scored)
        if skipped:
            entry["error"] = (
                f"{skipped} of {len(completed)} traces don't hold a value that it "
                "reads, so they are not scored."
            )
        if not scored:
            continue
        try:
            child = admit_external_run_evaluation(
                parent=run,
                actor=actor,
                run_id=uuid.uuid5(run.id, str(metric.id)),
                evaluator_metric_id=metric.id,
                item_ids=scored,
                mapping=mapping,
                max_items=MAX_SPANS,
            )
            entry["run_id"] = str(child.id)
        except RunWriteError as exc:
            entry["error"] = str(exc)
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
    """Create the external-kind run, record each matched span, score the rows.

    The run holds the outputs. Each evaluation's scores are a run of their own, so
    this one names no evaluator: a column for one would never be filled.
    """
    if not match.matched:
        raise RunWriteError("No span matched a dataset row; nothing to run")
    plan = scoring_plan(metrics, version, match)
    if metrics and not plan.mappings:
        names = {str(metric.id): metric.name for metric in metrics}
        raise RunWriteError(
            " ".join(f"{names[key]}: {why}" for key, why in plan.refused.items())
        )
    run = create_experiment_run(
        run_id=run_id or uuid.uuid4(),
        dataset_version=version,
        created_by=actor,
        task_kind="external",
        expected_items=[(item.example_id, trial) for item, trial, _ in match.matched],
        experiment=experiment,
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
    for batch in _batches(results):
        ingest_external_run_results(
            run_id=run.id,
            organization_id=version.organization_id,  # type: ignore[arg-type]
            workspace_id=version.workspace_id,
            results=batch,
        )
    run = ExperimentRun.no_workspace_objects.select_related(
        "dataset_version__dataset"
    ).get(id=run.id)
    recorded = list(
        ExperimentRunItem.no_workspace_objects.filter(run=run, deleted=False).order_by(
            "example_id", "trial_number"
        )
    )
    scoring = _score(run=run, actor=actor, metrics=metrics, items=recorded, plan=plan)
    return run, scoring
