"""Recording visibility gate for annotation queue analytics and score panels.

Applies the same recording visibility rules as ``SourceRecordingGate`` to
score values, score notes, score value history, and span notes without reading
full span rows from ClickHouse:

- ``observation_span`` and ``trace`` targets resolve their ``(project_id,
  trace_id)`` via denormalized score/queue-item columns and lean ClickHouse
  scope projections (``scope_by_ids`` / ``root_ids_by_trace_ids``), then decide
  visibility in batch via ``read_trace_evidence(..., missing="strict")``,
  Postgres trace-row metadata, and ``TracePageRecordingGate``.
- ``call_execution`` targets decide visibility in batch via
  ``withheld_linked_call_ids`` (organization-scoped, deleted calls included).
- Non-gated source types (``dataset_row``, ``prototype_run``,
  ``trace_session``) pass through unchanged.

Every unresolved source, aged-out/missing trace, missing/cross-org call, or
unavailable ClickHouse/Postgres lookup fails closed (omits URLs and quoted
recordings) without breaking the analytics or score read response.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import structlog
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError
from clickhouse_driver.errors import Error as ClickHouseError
from django.db.utils import ProgrammingError

from model_hub.models.choices import QueueItemSourceType
from model_hub.utils.annotation_queue_helpers import SOURCE_RECORDING_LIST_WALL_MS
from simulate.utils import recording_visibility
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services import simulation_recordings
from tracer.services.clickhouse import v2 as ch_v2
from tracer.services.clickhouse.read_budget import ReadDeadline, ReadDeadlineExceeded
from tracer.services.clickhouse.v2.query_builders.trace_detail import (
    _without_quoted_recordings,
)
from tracer.services.simulation_recordings import (
    RecordingLookupUnavailable,
    TraceEvidenceUnavailable,
    TraceKey,
)

logger = structlog.get_logger(__name__)

_EMPTY_IDS = frozenset({"", "NULL", "00000000-0000-0000-0000-000000000000"})

_GATED_SOURCE_TYPES = frozenset(
    {
        QueueItemSourceType.OBSERVATION_SPAN.value,
        QueueItemSourceType.TRACE.value,
        QueueItemSourceType.CALL_EXECUTION.value,
    }
)


@dataclass(frozen=True)
class ScoreTarget:
    """Source identity used to decide recording visibility for a score or note."""

    source_type: str | None
    observation_span_id: str | None = None
    trace_id: str | None = None
    call_execution_id: str | None = None
    project_id: str | None = None


def _norm_id(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text in _EMPTY_IDS:
        return None
    return text


def _as_uuid(value: Any) -> uuid.UUID | None:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _scrub_value(value: Any, extra_urls: frozenset[str]) -> Any:
    """Return ``value`` with every URL and quoted recording removed."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    urls = frozenset(extra_urls | recording_visibility.recording_urls_in(value))
    cleaned = recording_visibility.without_urls(value)
    return _without_quoted_recordings(cleaned, urls)


class ScoreRecordingGate:
    """Request-scoped batch gate for queue analytics and score read panels."""

    def __init__(
        self,
        organization: Any,
        *,
        memo: dict[Any, Any] | None = None,
        wall_ms: int = SOURCE_RECORDING_LIST_WALL_MS,
        project_ids: Iterable[str] | None = None,
        span_scopes: Mapping[str, Any] | None = None,
    ) -> None:
        self._organization = organization
        self._memo: dict[Any, Any] = {} if memo is None else memo
        self._wall_ms = wall_ms
        self._deadline: ReadDeadline | None = None
        self._pinned_project_ids: list[str] | None = (
            [str(pid) for pid in project_ids] if project_ids is not None else None
        )
        self._org_project_ids: list[str] | None = None
        self._span_scopes: dict[str, Any] = {
            str(span_id): scope for span_id, scope in (span_scopes or {}).items()
        }
        self._scoped_span_scopes: dict[tuple[str, str], Any] = {}
        self._trace_projects: dict[str, str | None] = {}
        for scope in self._span_scopes.values():
            if scope is None:
                continue
            scope_pid = _norm_id(getattr(scope, "project_id", None))
            scope_tid = _norm_id(getattr(scope, "trace_id", None))
            if scope_pid and scope_tid:
                self._trace_projects.setdefault(scope_tid, scope_pid)
        self._trace_rows: dict[TraceKey, Any] = {}
        self._trace_withheld: dict[TraceKey, bool] = {}
        self._trace_urls: dict[TraceKey, frozenset[str]] = {}
        self._call_withheld: dict[str, bool] = {}
        self._call_urls: dict[str, frozenset[str]] = {}

    @classmethod
    def for_request(
        cls,
        request: Any,
        *,
        wall_ms: int = SOURCE_RECORDING_LIST_WALL_MS,
        project_ids: Iterable[str] | None = None,
        span_scopes: Mapping[str, Any] | None = None,
    ) -> ScoreRecordingGate:
        return cls(
            simulation_recordings.request_organization(request),
            memo=simulation_recordings.request_recording_memo(request),
            wall_ms=wall_ms,
            project_ids=project_ids,
            span_scopes=span_scopes,
        )

    @staticmethod
    def target_for_score(score: Any) -> ScoreTarget:
        queue_item = (
            getattr(score, "queue_item", None)
            if getattr(score, "queue_item_id", None)
            else None
        )
        return ScoreTarget(
            source_type=(
                _norm_id(getattr(score, "source_type", None))
                or _norm_id(getattr(queue_item, "source_type", None))
            ),
            observation_span_id=(
                _norm_id(getattr(score, "observation_span_id", None))
                or _norm_id(getattr(queue_item, "observation_span_id", None))
            ),
            trace_id=(
                _norm_id(getattr(score, "trace_id", None))
                or _norm_id(getattr(queue_item, "trace_id", None))
            ),
            call_execution_id=(
                _norm_id(getattr(score, "call_execution_id", None))
                or _norm_id(getattr(queue_item, "call_execution_id", None))
            ),
            project_id=(
                _norm_id(getattr(score, "tracer_project_id", None))
                or _norm_id(getattr(queue_item, "project_id", None))
            ),
        )

    @staticmethod
    def target_for_row(row: Mapping[str, Any]) -> ScoreTarget:
        return ScoreTarget(
            source_type=(
                _norm_id(row.get("source_type"))
                or _norm_id(row.get("queue_item__source_type"))
            ),
            observation_span_id=(
                _norm_id(row.get("observation_span_id"))
                or _norm_id(row.get("queue_item__observation_span_id"))
            ),
            trace_id=(
                _norm_id(row.get("trace_id"))
                or _norm_id(row.get("queue_item__trace_id"))
            ),
            call_execution_id=(
                _norm_id(row.get("call_execution_id"))
                or _norm_id(row.get("queue_item__call_execution_id"))
            ),
            project_id=(
                _norm_id(row.get("tracer_project_id"))
                or _norm_id(row.get("queue_item__project_id"))
            ),
        )

    @staticmethod
    def target_for_queue_item(queue_item: Any) -> ScoreTarget:
        if queue_item is None:
            return ScoreTarget(source_type=QueueItemSourceType.OBSERVATION_SPAN.value)
        return ScoreTarget(
            source_type=_norm_id(getattr(queue_item, "source_type", None)),
            observation_span_id=_norm_id(
                getattr(queue_item, "observation_span_id", None)
            ),
            trace_id=_norm_id(getattr(queue_item, "trace_id", None)),
            call_execution_id=_norm_id(getattr(queue_item, "call_execution_id", None)),
            project_id=_norm_id(getattr(queue_item, "project_id", None)),
        )

    @staticmethod
    def target_for_span(
        span_id: str,
        *,
        project_id: Any = None,
        trace_id: Any = None,
    ) -> ScoreTarget:
        return ScoreTarget(
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=_norm_id(span_id),
            trace_id=_norm_id(trace_id),
            project_id=_norm_id(project_id),
        )

    def _read_deadline(self) -> ReadDeadline:
        if self._deadline is None:
            self._deadline = ReadDeadline.start(self._wall_ms)
        return self._deadline

    def _scope_project_ids(self) -> list[str]:
        if self._pinned_project_ids is not None:
            return self._pinned_project_ids
        if self._org_project_ids is None:
            if self._organization is None:
                self._org_project_ids = []
            else:
                try:
                    with simulation_recordings.recording_lookups():
                        rows = Project.no_workspace_objects.filter(
                            organization=self._organization
                        ).values_list("id", flat=True)
                        self._org_project_ids = [str(pid) for pid in rows]
                except RecordingLookupUnavailable as exc:
                    logger.warning(
                        "score_recording_projects_unavailable",
                        error_type=type(exc).__name__,
                    )
                    self._org_project_ids = []
        return self._org_project_ids

    def _prime_span_scopes(self, targets: Sequence[ScoreTarget]) -> None:
        missing_unscoped: list[str] = []
        missing_by_project: dict[str, list[str]] = {}
        for target in targets:
            if target.source_type != QueueItemSourceType.OBSERVATION_SPAN.value:
                continue
            span_id = target.observation_span_id
            if not span_id or (target.project_id and target.trace_id):
                continue
            if span_id not in self._span_scopes:
                missing_unscoped.append(span_id)
                continue
            if target.project_id and not target.trace_id:
                existing = self._span_scopes[span_id]
                existing_pid = (
                    _norm_id(getattr(existing, "project_id", None))
                    if existing is not None
                    else None
                )
                pair = (span_id, target.project_id)
                if (
                    existing_pid != target.project_id
                    and pair not in self._scoped_span_scopes
                ):
                    missing_by_project.setdefault(target.project_id, []).append(span_id)

        unique_unscoped = list(dict.fromkeys(missing_unscoped))
        if unique_unscoped:
            scope_pids = self._scope_project_ids()
            found: dict[str, Any] = {}
            if scope_pids:
                try:
                    with ch_v2.get_reader() as reader:
                        found = dict(
                            reader.scope_by_ids(unique_unscoped, project_ids=scope_pids)
                        )
                except (
                    ClickHouseError,
                    DatabaseError,
                    OperationalError,
                    OSError,
                    ReadDeadlineExceeded,
                    RuntimeError,
                ) as exc:
                    logger.warning(
                        "score_recording_span_scope_unavailable",
                        error_type=type(exc).__name__,
                    )
            for span_id in unique_unscoped:
                scope = found.get(span_id)
                self._span_scopes[span_id] = scope
                if scope is not None:
                    scope_pid = _norm_id(getattr(scope, "project_id", None))
                    scope_tid = _norm_id(getattr(scope, "trace_id", None))
                    if scope_pid and scope_tid:
                        self._trace_projects.setdefault(scope_tid, scope_pid)

        for project_id, span_ids in missing_by_project.items():
            unique_ids = list(dict.fromkeys(span_ids))
            found_scoped: dict[str, Any] = {}
            try:
                with ch_v2.get_reader() as reader:
                    found_scoped = dict(
                        reader.scope_by_ids(unique_ids, project_ids=[project_id])
                    )
            except (
                ClickHouseError,
                DatabaseError,
                OperationalError,
                OSError,
                ReadDeadlineExceeded,
                RuntimeError,
            ) as exc:
                logger.warning(
                    "score_recording_span_scope_unavailable",
                    error_type=type(exc).__name__,
                )
            for span_id in unique_ids:
                self._scoped_span_scopes[(span_id, project_id)] = found_scoped.get(
                    span_id
                )

    def _prime_trace_projects(self, targets: Sequence[ScoreTarget]) -> None:
        missing = list(
            dict.fromkeys(
                target.trace_id
                for target in targets
                if target.source_type == QueueItemSourceType.TRACE.value
                and target.trace_id
                and not target.project_id
                and target.trace_id not in self._trace_projects
            )
        )
        if not missing:
            return
        scope_pids = self._scope_project_ids()
        found: dict[str, tuple[str, str | None]] = {}
        # Never pass an empty list to root_ids_by_trace_ids (empty skips scoping).
        if scope_pids:
            try:
                with ch_v2.get_reader() as reader:
                    found = dict(
                        reader.root_ids_by_trace_ids(missing, project_ids=scope_pids)
                    )
            except (
                ClickHouseError,
                DatabaseError,
                OperationalError,
                OSError,
                ReadDeadlineExceeded,
                RuntimeError,
            ) as exc:
                logger.warning(
                    "score_recording_trace_scope_unavailable",
                    error_type=type(exc).__name__,
                )
        for trace_id in missing:
            root = found.get(trace_id)
            self._trace_projects[trace_id] = _norm_id(root[1]) if root else None

    def _resolved_trace_key(self, target: ScoreTarget) -> TraceKey | None:
        if target.source_type == QueueItemSourceType.OBSERVATION_SPAN.value:
            project_id = target.project_id
            trace_id = target.trace_id
            span_id = target.observation_span_id
            if span_id and (not project_id or not trace_id):
                scope = self._span_scopes.get(span_id)
                if project_id and not trace_id:
                    existing_pid = (
                        _norm_id(getattr(scope, "project_id", None))
                        if scope is not None
                        else None
                    )
                    if existing_pid != project_id:
                        scope = self._scoped_span_scopes.get((span_id, project_id))
                if scope is not None:
                    project_id = project_id or _norm_id(
                        getattr(scope, "project_id", None)
                    )
                    trace_id = trace_id or _norm_id(getattr(scope, "trace_id", None))
            if not project_id or not trace_id:
                return None
            return simulation_recordings.trace_evidence_key(project_id, trace_id)
        if target.source_type == QueueItemSourceType.TRACE.value:
            trace_id = target.trace_id
            if not trace_id:
                return None
            project_id = target.project_id or self._trace_projects.get(trace_id)
            if not project_id:
                return None
            return simulation_recordings.trace_evidence_key(project_id, trace_id)
        return None

    def _needs_scope_resolution(self, target: ScoreTarget) -> bool:
        if target.source_type == QueueItemSourceType.OBSERVATION_SPAN.value:
            span_id = target.observation_span_id
            if not span_id or (target.project_id and target.trace_id):
                return False
            if span_id not in self._span_scopes:
                return True
            if target.project_id and not target.trace_id:
                existing = self._span_scopes[span_id]
                existing_pid = (
                    _norm_id(getattr(existing, "project_id", None))
                    if existing is not None
                    else None
                )
                return (
                    existing_pid != target.project_id
                    and (span_id, target.project_id) not in self._scoped_span_scopes
                )
            return False
        if target.source_type == QueueItemSourceType.TRACE.value:
            return bool(
                target.trace_id
                and not target.project_id
                and target.trace_id not in self._trace_projects
            )
        return False

    def _prime_trace_rows(self, keys: Sequence[TraceKey]) -> None:
        wanted: dict[TraceKey, tuple[uuid.UUID, uuid.UUID]] = {}
        for key in keys:
            if key in self._trace_rows:
                continue
            project_uuid = _as_uuid(key[0])
            trace_uuid = _as_uuid(key[1])
            if project_uuid is None or trace_uuid is None:
                self._trace_rows[key] = None
            else:
                wanted[key] = (project_uuid, trace_uuid)
        if not wanted:
            return
        found: dict[tuple[str, str], Any] = {}
        rows = Trace.no_workspace_objects.filter(
            id__in={trace_uuid for _, trace_uuid in wanted.values()},
            project_id__in={project_uuid for project_uuid, _ in wanted.values()},
        ).values_list("project_id", "id", "metadata")
        with simulation_recordings.recording_lookups():
            try:
                for project_id, trace_id, metadata in rows:
                    found[(str(project_id), str(trace_id))] = metadata
            except ProgrammingError:
                found = {}
        for key, (project_uuid, trace_uuid) in wanted.items():
            self._trace_rows[key] = found.get((str(project_uuid), str(trace_uuid)))

    def _evaluate_trace_keys(self, keys: Sequence[TraceKey]) -> None:
        todo = list(dict.fromkeys(k for k in keys if k not in self._trace_withheld))
        if not todo:
            return
        try:
            self._prime_trace_rows(todo)
            evidence = simulation_recordings.read_trace_evidence(
                todo,
                execute=simulation_recordings.evidence_execute,
                deadline=self._read_deadline(),
                missing="strict",
                memo=self._memo,
            )
            attributes: list[dict[str, Any]] = [{} for _ in todo]
            metadata = [self._trace_rows.get(key) for key in todo]
            gate = simulation_recordings.TracePageRecordingGate(
                self._organization,
                attributes,
                todo,
                span_metadata=metadata,
                evidence=evidence,
                memo=self._memo,
            )
        except (
            RecordingLookupUnavailable,
            TraceEvidenceUnavailable,
            ReadDeadlineExceeded,
        ) as exc:
            logger.warning(
                "score_recording_trace_unavailable",
                error_type=type(exc).__name__,
            )
            for key in todo:
                self._trace_withheld[key] = True
                self._trace_urls[key] = frozenset(
                    recording_visibility.recording_urls_in(self._trace_rows.get(key))
                )
            return

        withheld_call_ids_by_key: dict[TraceKey, set[str]] = {}
        all_call_ids: set[str] = set()
        for key in todo:
            is_withheld = bool(gate.withholds_trace(key))
            self._trace_withheld[key] = is_withheld
            if not is_withheld:
                self._trace_urls[key] = frozenset()
                continue
            self._trace_urls[key] = frozenset(
                recording_visibility.recording_urls_in(self._trace_rows.get(key))
            )
            if key in evidence.strict or self._organization is None:
                continue
            key_calls: set[str] = set()
            for element in evidence.elements.get(key, ()):
                key_calls.update(element.links)
            meta_links, _ = simulation_recordings.span_call_links(
                {}, metadata=self._trace_rows.get(key)
            )
            key_calls.update(meta_links)
            if key_calls:
                withheld_call_ids_by_key[key] = key_calls
                all_call_ids.update(key_calls)

        if all_call_ids and self._organization is not None:
            try:
                with simulation_recordings.recording_lookups():
                    by_call = recording_visibility.linked_call_recording_urls(
                        all_call_ids, self._organization, self._memo
                    )
            except RecordingLookupUnavailable as exc:
                logger.warning(
                    "score_recording_trace_urls_unavailable",
                    error_type=type(exc).__name__,
                )
                return
            for key, key_calls in withheld_call_ids_by_key.items():
                merged = set(self._trace_urls[key])
                for cid in key_calls:
                    merged.update(str(url) for url in by_call.get(cid, frozenset()))
                self._trace_urls[key] = frozenset(merged)

    def _evaluate_call_ids(self, call_ids: Sequence[str]) -> None:
        todo = list(
            dict.fromkeys(cid for cid in call_ids if cid not in self._call_withheld)
        )
        if not todo:
            return
        try:
            with simulation_recordings.recording_lookups():
                withheld = recording_visibility.withheld_linked_call_ids(
                    todo, self._organization, self._memo
                )
        except RecordingLookupUnavailable as exc:
            logger.warning(
                "score_recording_call_unavailable",
                error_type=type(exc).__name__,
            )
            for cid in todo:
                self._call_withheld[cid] = True
                self._call_urls.setdefault(cid, frozenset())
            return

        withheld_list: list[str] = []
        for cid in todo:
            is_withheld = cid in withheld
            self._call_withheld[cid] = is_withheld
            if is_withheld:
                withheld_list.append(cid)
            else:
                self._call_urls[cid] = frozenset()

        if withheld_list and self._organization is not None:
            try:
                with simulation_recordings.recording_lookups():
                    by_call = recording_visibility.linked_call_recording_urls(
                        withheld_list, self._organization, self._memo
                    )
            except RecordingLookupUnavailable as exc:
                logger.warning(
                    "score_recording_call_urls_unavailable",
                    error_type=type(exc).__name__,
                )
                for cid in withheld_list:
                    self._call_urls.setdefault(cid, frozenset())
                return
            for cid in withheld_list:
                self._call_urls[cid] = frozenset(
                    str(url) for url in by_call.get(cid, frozenset())
                )

    def prime_targets(self, targets: Iterable[ScoreTarget]) -> None:
        """Resolve and evaluate recording visibility for ``targets`` in batch."""
        gated = [t for t in targets if t.source_type in _GATED_SOURCE_TYPES]
        if not gated or self._organization is None:
            return
        self._prime_span_scopes(gated)
        self._prime_trace_projects(gated)

        trace_keys: list[TraceKey] = []
        call_ids: list[str] = []
        for target in gated:
            if target.source_type == QueueItemSourceType.CALL_EXECUTION.value:
                if (
                    target.call_execution_id
                    and _as_uuid(target.call_execution_id) is not None
                ):
                    canonical = recording_visibility.canonical_call_id(
                        target.call_execution_id
                    )
                    if canonical is not None:
                        call_ids.append(canonical)
            else:
                key = self._resolved_trace_key(target)
                if key is not None:
                    trace_keys.append(key)

        if trace_keys:
            self._evaluate_trace_keys(trace_keys)
        if call_ids:
            self._evaluate_call_ids(call_ids)

    def _decision(self, target: ScoreTarget) -> tuple[bool, frozenset[str]]:
        if target.source_type not in _GATED_SOURCE_TYPES:
            return False, frozenset()
        if self._organization is None:
            return True, frozenset()
        if target.source_type == QueueItemSourceType.CALL_EXECUTION.value:
            if (
                not target.call_execution_id
                or _as_uuid(target.call_execution_id) is None
            ):
                return True, frozenset()
            canonical = recording_visibility.canonical_call_id(target.call_execution_id)
            if canonical is None:
                return True, frozenset()
            if canonical not in self._call_withheld:
                self._evaluate_call_ids([canonical])
            is_withheld = self._call_withheld.get(canonical, True)
            urls = (
                self._call_urls.get(canonical, frozenset())
                if is_withheld
                else frozenset()
            )
            return is_withheld, urls

        if self._needs_scope_resolution(target):
            self.prime_targets([target])
        key = self._resolved_trace_key(target)
        if key is None:
            return True, frozenset()
        if key not in self._trace_withheld:
            self._evaluate_trace_keys([key])
        is_withheld = self._trace_withheld.get(key, True)
        urls = self._trace_urls.get(key, frozenset()) if is_withheld else frozenset()
        return is_withheld, urls

    def serve_value(self, target: ScoreTarget, value: Any) -> Any:
        withheld, urls = self._decision(target)
        return _scrub_value(value, urls) if withheld else value

    def serve_text(self, target: ScoreTarget, text: Any) -> Any:
        return self.serve_value(target, text)

    def serve_queue_fields(self, item: Any, payload: dict, *fields: str) -> None:
        """Apply one recording decision to the free-text fields of a response."""
        target = self.target_for_queue_item(item)
        for name in fields:
            if name in payload:
                payload[name] = self.serve_value(target, payload[name])

    def serve_serialized_score(
        self, target: ScoreTarget, serialized: Mapping[str, Any]
    ) -> dict[str, Any]:
        withheld, urls = self._decision(target)
        served: dict[str, Any] = dict(serialized)
        if not withheld:
            return served
        if "value" in served:
            served["value"] = _scrub_value(served["value"], urls)
        if "notes" in served:
            served["notes"] = _scrub_value(served["notes"], urls)
        if "value_history" in served:
            served["value_history"] = _scrub_value(served["value_history"], urls)
        return served

    def serve_serialized_scores(
        self,
        targets: Sequence[ScoreTarget],
        serialized_scores: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        return [
            self.serve_serialized_score(target, serialized)
            for target, serialized in zip(targets, serialized_scores, strict=True)
        ]

    def serve_score(self, score: Any, serialized: Mapping[str, Any]) -> dict[str, Any]:
        target = self.target_for_score(score)
        self.prime_targets([target])
        return self.serve_serialized_score(target, serialized)

    def serve_scores(
        self,
        scores: Sequence[Any],
        serialized_scores: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        targets = [self.target_for_score(score) for score in scores]
        self.prime_targets(targets)
        return self.serve_serialized_scores(targets, serialized_scores)

    def label_distribution(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        targets = [self.target_for_row(row) for row in rows]
        self.prime_targets(targets)
        label_dist: dict[str, dict[str, Any]] = {}
        for row, target in zip(rows, targets, strict=True):
            lid = str(row["label__id"])
            if lid not in label_dist:
                label_dist[lid] = {
                    "name": row["label__name"],
                    "type": row["label__type"],
                    "values": {},
                }
            served_value = self.serve_value(target, row["value"])
            val_key = (
                str(served_value) if not isinstance(served_value, str) else served_value
            )
            values_map: dict[str, int] = label_dist[lid]["values"]
            values_map[val_key] = values_map.get(val_key, 0) + 1
        return label_dist
