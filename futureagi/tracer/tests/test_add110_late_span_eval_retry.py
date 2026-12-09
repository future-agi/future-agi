# Retry controls use real ORM entries, mapping, result writes and worker fences.
# Only telemetry hydration, the evaluator and billing are replaced locally.
# This file is importable on the base: no new late_span symbol is imported.

import importlib
import uuid
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.utils import timezone

from tracer.models.eval_task import RowType
from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalTargetType,
    ObservationSpan,
)
from tracer.models.trace_session import TraceSession
from tracer.selectors.eval_tasks.row_resolver import ResolvedRowSet
from tracer.services.clickhouse.v2 import eval_loader
from tracer.services.eval_tasks.config_hash import resolved_config_hash
from tracer.services.eval_tasks.entries import (
    claim_pending_batch,
    running_entry_epoch,
    writing_onto_entry,
)
from tracer.services.eval_tasks.reaper import reap_stale_running
from tracer.services.eval_tasks.reconciler import _requeue_and_drop
from tracer.services.eval_tasks.run_entry import RECLAIMED, run_entry
from tracer.utils import eval as eval_module

pytestmark = pytest.mark.django_db

LATE_KEY = "fi.trial.after_deadline"  # synthetic test value (fi-security e126d4a6)
SKIP_REASON = "fi.trial.after_deadline"  # synthetic test value (fi-security e126d4a6)
ERROR = "ERROR"  # synthetic test value (fi-security e126d4a6)
MESSAGE = "synthetic evaluator failure"  # synthetic test value (fi-security e126d4a6)
INPUT = "synthetic evaluation input"  # synthetic test value (fi-security e126d4a6)
KEY = "input"  # synthetic test value (fi-security e126d4a6)
SELECTION = "_task_selection"  # synthetic test value (fi-security e126d4a6)
TARGET_IDS = (
    "span",  # synthetic test value (fi-security e126d4a6)
    "trace",  # synthetic test value (fi-security e126d4a6)
    "session",  # synthetic test value (fi-security e126d4a6)
)
MAPPINGS = {
    EvalTargetType.SPAN: KEY,
    EvalTargetType.TRACE: "spans.first.input",  # synthetic test value (fi-security e126d4a6)
    EvalTargetType.SESSION: (
        "traces.first.spans.first.input"  # synthetic test value (fi-security e126d4a6)
    ),
}
PAYLOAD_FIELDS = (
    "output_str",  # synthetic test value (fi-security e126d4a6)
    "output_bool",  # synthetic test value (fi-security e126d4a6)
    "output_float",  # synthetic test value (fi-security e126d4a6)
    "output_str_list",  # synthetic test value (fi-security e126d4a6)
    "output_metadata",  # synthetic test value (fi-security e126d4a6)
    "results_tags",  # synthetic test value (fi-security e126d4a6)
    "eval_tags",  # synthetic test value (fi-security e126d4a6)
    "results_explanation",  # synthetic test value (fi-security e126d4a6)
    "eval_explanation",  # synthetic test value (fi-security e126d4a6)
    "error",  # synthetic test value (fi-security e126d4a6)
    "error_message",  # synthetic test value (fi-security e126d4a6)
    "skipped_reason",  # synthetic test value (fi-security e126d4a6)
)


class SimulatedWorkerCrash(BaseException):
    pass


@pytest.fixture(
    params=(EvalTargetType.SPAN, EvalTargetType.TRACE, EvalTargetType.SESSION),
    ids=TARGET_IDS,
)
def retry_case(
    request,
    monkeypatch,
    project,
    trace,
    custom_eval_config,
    eval_task,
    stub_cost_log,
):
    target = request.param
    now = timezone.now()
    span = ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],  # synthetic test value (fi-security e126d4a6)
        project=project,
        trace=trace,
        name="synthetic retry child",  # synthetic test value (fi-security e126d4a6)
        observation_type="llm",  # synthetic test value (fi-security e126d4a6)
        start_time=now,
        end_time=now,
        span_attributes={KEY: INPUT},
    )
    session = TraceSession.objects.create(
        project=project,
        name="synthetic retry session",  # synthetic test value (fi-security e126d4a6)
    )
    custom_eval_config.mapping = {KEY: MAPPINGS[target]}
    custom_eval_config.save(
        update_fields=["mapping"]  # synthetic test value (fi-security e126d4a6)
    )
    eval_task.row_type = {
        EvalTargetType.SPAN: RowType.SPANS,
        EvalTargetType.TRACE: RowType.TRACES,
        EvalTargetType.SESSION: RowType.SESSIONS,
    }[target]
    eval_task.save(
        update_fields=["row_type"]  # synthetic test value (fi-security e126d4a6)
    )
    project_id = str(project.id)
    trace_id = str(trace.id)
    span_fk, trace_fk = span, trace
    session_fk = None  # synthetic test value (fi-security e126d4a6)
    if target == EvalTargetType.SESSION:
        span_fk = None  # synthetic test value (fi-security e126d4a6)
        trace_fk = None  # synthetic test value (fi-security e126d4a6)
        session_fk = session
    selection = {
        "filter_witnesses": [  # synthetic test value (fi-security e126d4a6)
            {
                "filter_ordinal": 0,  # synthetic test value (fi-security e126d4a6)
                "column_id": KEY,  # synthetic test value (fi-security e126d4a6)
                "col_type": "span",  # synthetic test value (fi-security e126d4a6)
                "project_id": project_id,  # synthetic test value (fi-security e126d4a6)
                "trace_id": trace_id,  # synthetic test value (fi-security e126d4a6)
                "span_id": str(span.id),  # synthetic test value (fi-security e126d4a6)
                "start_time": now.isoformat(),  # synthetic test value (fi-security e126d4a6)
            }
        ],
    }
    entry = EvalLogger.objects.create(
        target_type=target,
        observation_span=span_fk,
        trace=trace_fk,
        trace_session=session_fk,
        custom_eval_config=custom_eval_config,
        eval_task_id=str(eval_task.id),
        status=EvalEntryStatus.PENDING,
        config_hash=resolved_config_hash(custom_eval_config),
        output_metadata={SELECTION: selection},
        # A failed attempt can retain older quality output too.
        output_bool=False,  # synthetic test value (fi-security e126d4a6)
        output_float=0.25,  # synthetic test value (fi-security e126d4a6)
        output_str_list=[
            "synthetic choice"  # synthetic test value (fi-security e126d4a6)
        ],
        results_tags=[
            "synthetic result"  # synthetic test value (fi-security e126d4a6)
        ],
        eval_tags=["synthetic tag"],  # synthetic test value (fi-security e126d4a6)
    )

    def current_span(*args, **kwargs):
        return ObservationSpan.objects.get(id=span.id)

    def current_spans(*args, **kwargs):
        return [current_span()]

    monkeypatch.setattr(
        eval_loader,
        "get_observation_span",  # synthetic test value (fi-security e126d4a6)
        current_span,
    )
    monkeypatch.setattr(
        eval_loader,
        "filter_observation_spans_by_trace",  # synthetic test value (fi-security e126d4a6)
        current_spans,
    )
    monkeypatch.setattr(
        eval_loader,
        "get_trace",  # synthetic test value (fi-security e126d4a6)
        lambda *args, **kwargs: trace,
    )
    monkeypatch.setattr(
        eval_loader,
        "get_trace_session",  # synthetic test value (fi-security e126d4a6)
        lambda *args, **kwargs: session,
    )
    monkeypatch.setattr(
        eval_module,
        "_session_traces_ch",  # synthetic test value (fi-security e126d4a6)
        lambda *args, **kwargs: [trace],
    )
    engine = Mock(side_effect=RuntimeError(MESSAGE))
    monkeypatch.setattr(
        "evaluations.engine.run_eval",  # synthetic test value (fi-security e126d4a6)
        engine,
    )
    monkeypatch.setattr(
        "evaluations.engine.runner.run_eval",  # synthetic test value (fi-security e126d4a6)
        engine,
    )
    return SimpleNamespace(
        task=eval_task,
        config=custom_eval_config,
        span=span,
        trace=trace,
        session=session,
        entry=entry,
        engine=engine,
        selection=deepcopy(selection),
    )


def _claim(case):
    entries = claim_pending_batch(
        case.task,
        1,  # synthetic test value (fi-security e126d4a6)
    )
    [entry] = entries
    assert entry.id == case.entry.id
    return entry


def _identity(entry):
    return (
        entry.id,
        entry.target_type,
        entry.observation_span_id,
        entry.trace_id,
        entry.trace_session_id,
        entry.custom_eval_config_id,
        entry.eval_task_id,
        entry.created_at,
    )


GENERATION = "_execution_generation"  # synthetic test value (fi-security e126d4a6)


def _without_generation(metadata):
    """t45 mints a fresh execution-generation fence on every claim
    (services/eval_tasks/entries.py); it is bookkeeping, not eval payload."""
    metadata = dict(metadata or {})
    generation = metadata.pop(GENERATION, None)
    assert generation is None or (isinstance(generation, str) and generation)
    return metadata


def _payload(entry):
    payload = {field: deepcopy(getattr(entry, field)) for field in PAYLOAD_FIELDS}
    payload["output_metadata"] = _without_generation(payload["output_metadata"])
    return payload


def _mark_late(case):
    ObservationSpan.objects.filter(id=case.span.id).update(
        span_attributes={
            KEY: INPUT,
            LATE_KEY: True,  # synthetic test value (fi-security e126d4a6)
        }
    )


def _first_error(case):
    assert run_entry(_claim(case)) == EvalEntryStatus.ERRORED
    case.engine.assert_called_once()
    case.entry.refresh_from_db()
    assert case.entry.output_str == ERROR
    assert case.entry.error is True  # synthetic test value (fi-security e126d4a6)
    assert case.entry.error_message
    assert case.entry.output_metadata[SELECTION] == case.selection


def _config_requeue(case):
    old_hash = case.entry.config_hash
    case.config.config = {
        **case.config.config,
        "threshold": 0.35,  # synthetic test value (fi-security e126d4a6)
    }
    case.config.save(
        update_fields=["config"]  # synthetic test value (fi-security e126d4a6)
    )
    assert resolved_config_hash(case.config) != old_hash
    identity = {
        EvalTargetType.SPAN: str(case.span.id),
        EvalTargetType.TRACE: str(case.trace.id),
        EvalTargetType.SESSION: str(case.session.id),
    }[case.entry.target_type]
    # Invoke the real reconcile transition with an already-resolved row set;
    # this test is about retries, not CH membership/materialization.
    resolved = ResolvedRowSet(
        candidate_ids=(identity,),
        matched_ids=(identity,),
        full_state=True,  # synthetic test value (fi-security e126d4a6)
    )
    assert _requeue_and_drop(case.task, resolved=resolved) == (
        1,  # synthetic test value (fi-security e126d4a6)
        0,  # synthetic test value (fi-security e126d4a6)
    )
    case.entry.refresh_from_db()
    assert case.entry.status == EvalEntryStatus.PENDING
    assert case.entry.output_str == ERROR


def _assert_skipped(case, identity, attempts):
    entry = case.entry
    entry.refresh_from_db()
    assert _identity(entry) == identity
    assert entry.attempts == attempts
    assert entry.config_hash == resolved_config_hash(case.config)
    assert entry.status == EvalEntryStatus.SKIPPED
    assert entry.skipped_reason == SKIP_REASON
    assert entry.error is False  # synthetic test value (fi-security e126d4a6)
    assert entry.error_message is None  # synthetic test value (fi-security e126d4a6)
    assert entry.output_str is None  # synthetic test value (fi-security e126d4a6)
    assert entry.output_bool is None  # synthetic test value (fi-security e126d4a6)
    assert entry.output_float is None  # synthetic test value (fi-security e126d4a6)
    assert entry.output_str_list == []
    assert entry.results_tags == []
    assert entry.eval_tags == []
    assert entry.eval_explanation is None  # synthetic test value (fi-security e126d4a6)
    assert entry.results_explanation == {}
    assert _without_generation(entry.output_metadata) == {SELECTION: case.selection}
    assert eval_module.eval_result_state(entry) == (
        "skipped"  # synthetic test value (fi-security e126d4a6)
    )
    scores = eval_module.score_evals([entry])
    assert scores["avg_score"] is None  # synthetic test value (fi-security e126d4a6)
    groups = scores["eval_response_data"]  # synthetic test value (fi-security e126d4a6)
    for counts in (scores, groups[str(case.config.id)]):
        assert counts["error_count"] == 0  # synthetic test value (fi-security e126d4a6)
        assert (
            counts["skipped_count"] == 1  # synthetic test value (fi-security e126d4a6)
        )
        assert (
            counts["unscored_count"] == 1  # synthetic test value (fi-security e126d4a6)
        )
    rows = EvalLogger.objects.filter(eval_task_id=str(case.task.id))
    assert rows.count() == 1  # synthetic test value (fi-security e126d4a6)


def test_errored_then_late_config_requeue(retry_case):
    case = retry_case
    identity = _identity(case.entry)
    _first_error(case)
    _mark_late(case)
    _config_requeue(case)
    case.engine.reset_mock()
    assert run_entry(_claim(case)) == EvalEntryStatus.SKIPPED
    case.engine.assert_not_called()
    _assert_skipped(case, identity, 0)  # synthetic test value (fi-security e126d4a6)


def test_post_write_crash_then_late_reaper(retry_case):
    case = retry_case
    identity = _identity(case.entry)
    worker = importlib.import_module(
        "tracer.services.eval_tasks.run_entry"  # synthetic test value (fi-security e126d4a6)
    )
    # The real evaluator error payload lands, then the worker dies before
    # status/hash terminalization. BaseException models process loss.
    with (
        patch.object(
            worker,
            "mark_terminal",  # synthetic test value (fi-security e126d4a6)
            side_effect=SimulatedWorkerCrash,
        ),
        pytest.raises(SimulatedWorkerCrash),
    ):
        run_entry(_claim(case))
    case.engine.assert_called_once()
    case.entry.refresh_from_db()
    assert case.entry.status == EvalEntryStatus.RUNNING
    assert case.entry.output_str == ERROR
    assert case.entry.error is True  # synthetic test value (fi-security e126d4a6)
    _mark_late(case)
    EvalLogger.objects.filter(id=case.entry.id).update(
        updated_at=timezone.now()
        - timedelta(hours=1)  # synthetic test value (fi-security e126d4a6)
    )
    assert reap_stale_running(
        case.task,
        older_than_seconds=1,  # synthetic test value (fi-security e126d4a6)
        max_attempts=3,  # synthetic test value (fi-security e126d4a6)
    ) == (
        1,  # synthetic test value (fi-security e126d4a6)
        0,  # synthetic test value (fi-security e126d4a6)
    )
    case.engine.reset_mock()
    assert run_entry(_claim(case)) == EvalEntryStatus.SKIPPED
    case.engine.assert_not_called()
    _assert_skipped(case, identity, 1)  # synthetic test value (fi-security e126d4a6)


def test_eligible_errored_retry_preserves_error_payload(retry_case):
    case = retry_case
    identity = _identity(case.entry)
    _first_error(case)
    before = _payload(case.entry)
    _config_requeue(case)
    case.engine.reset_mock()
    assert run_entry(_claim(case)) == EvalEntryStatus.ERRORED
    case.engine.assert_called_once()
    case.entry.refresh_from_db()
    assert _identity(case.entry) == identity
    assert _payload(case.entry) == before
    assert eval_module.eval_result_state(case.entry) == (
        "error"  # synthetic test value (fi-security e126d4a6)
    )


def test_late_skip_cannot_clear_a_reclaimed_workers_result(retry_case):
    case = retry_case
    _first_error(case)
    _config_requeue(case)
    _mark_late(case)
    _claim(case)
    before = _payload(case.entry)
    newer_epoch = timezone.now() + timedelta(
        seconds=1  # synthetic test value (fi-security e126d4a6)
    )
    boundary = (
        "_process_mapping"  # synthetic test value (fi-security e126d4a6)
        if case.entry.target_type == EvalTargetType.SPAN
        else "_resolve_span_path"  # synthetic test value (fi-security e126d4a6)
    )
    real_boundary = getattr(eval_module, boundary)

    def reclaim_then_check(*args, **kwargs):
        EvalLogger.objects.filter(id=case.entry.id).update(updated_at=newer_epoch)
        return real_boundary(*args, **kwargs)

    # A reclaimer wins after the worker opens its epoch but before rejection.
    with patch.object(
        eval_module,
        boundary,
        side_effect=reclaim_then_check,
    ):
        assert run_entry(case.entry) == RECLAIMED
    case.entry.refresh_from_db()
    assert case.entry.status == EvalEntryStatus.RUNNING
    assert case.entry.updated_at == newer_epoch
    assert _payload(case.entry) == before


def test_direct_late_execution_clears_only_fenced_payload(retry_case):
    case = retry_case
    _first_error(case)
    _config_requeue(case)
    _mark_late(case)
    entry = _claim(case)
    identity = _identity(entry)
    before_epoch = entry.updated_at
    case.engine.reset_mock()
    with (
        running_entry_epoch(before_epoch),
        writing_onto_entry(entry.id, output_metadata=entry.output_metadata),
        pytest.raises(ValueError) as caught,
    ):
        eval_module._execute_evaluation(
            observation_span_id=case.span.id,
            custom_eval_config_id=case.config.id,
            eval_task_id=str(case.task.id),
            run_params={KEY: INPUT},
            type=eval_module.OBSERVE,
            observation_span=ObservationSpan.objects.get(id=case.span.id),
            project_id=case.task.project_id,
        )
    assert caught.value.skipped_reason == SKIP_REASON
    entry.refresh_from_db()
    assert _identity(entry) == identity
    assert entry.updated_at == before_epoch
    assert entry.status == EvalEntryStatus.RUNNING
    assert entry.output_str is None  # synthetic test value (fi-security e126d4a6)
    assert entry.output_bool is None  # synthetic test value (fi-security e126d4a6)
    assert entry.output_float is None  # synthetic test value (fi-security e126d4a6)
    assert entry.error_message is None  # synthetic test value (fi-security e126d4a6)
    assert _without_generation(entry.output_metadata) == {SELECTION: case.selection}
    case.engine.assert_not_called()


def test_plain_late_mapping_does_not_create_or_rewrite_rows(retry_case):
    case = retry_case
    _first_error(case)
    _mark_late(case)
    before = _payload(case.entry)
    with pytest.raises(ValueError) as caught:
        eval_module._process_mapping(
            {KEY: KEY},
            ObservationSpan.objects.get(id=case.span.id),
            case.config.eval_template_id,
        )
    assert caught.value.skipped_reason == SKIP_REASON
    case.entry.refresh_from_db()
    assert _payload(case.entry) == before
    rows = EvalLogger.objects.filter(eval_task_id=str(case.task.id))
    assert rows.count() == 1  # synthetic test value (fi-security e126d4a6)


class _UnreadableCanonicalSpan:
    id = INPUT
    eval_attributes = {LATE_KEY: True}

    @property
    def span_attributes(self):
        raise AttributeError(KEY)


@pytest.fixture
def composite_guard_case(monkeypatch):
    template = SimpleNamespace(config={}, template_type="composite")
    config = SimpleNamespace(eval_template=template)
    monkeypatch.setattr(
        eval_module.CustomEvalConfig.objects, "get", lambda **kwargs: config
    )
    composite = Mock(return_value=object())
    monkeypatch.setattr(eval_module, "_execute_composite_on_span", composite)
    load_span = Mock(side_effect=AssertionError(INPUT))
    monkeypatch.setattr(eval_loader, "get_observation_span", load_span)

    def execute(span):
        return eval_module._execute_evaluation(
            observation_span_id=span.id,
            custom_eval_config_id=KEY,
            eval_task_id=KEY,
            type=eval_module.OBSERVE,
            run_params={},
            observation_span=span,
            project_id=KEY,
        )

    return execute, composite, load_span


@pytest.mark.parametrize(
    "span",
    (
        SimpleNamespace(id=INPUT, eval_attributes={LATE_KEY: True}),
        SimpleNamespace(
            id=INPUT, span_attributes=None, eval_attributes={LATE_KEY: True}
        ),
        SimpleNamespace(id=INPUT, span_attributes={}, eval_attributes={LATE_KEY: True}),
        _UnreadableCanonicalSpan(),
    ),
    ids=("missing", "null", "empty", "unreadable"),
)
def test_span_shaped_guards_preserve_untagged_inputs(span, composite_guard_case):
    # A compatibility-only marker is never authoritative. Empty mapping/path
    # still reaches each guard, without requiring unrelated attribute hydration.
    execute, composite, load_span = composite_guard_case
    assert eval_module._process_mapping({}, span, KEY) == {}
    assert eval_module._resolve_span_path(span, "") is span
    assert execute(span) is composite.return_value
    composite.assert_called_once()
    assert composite.call_args.kwargs["observation_span"] is span
    assert composite.call_args.kwargs["project_id"] == KEY
    load_span.assert_not_called()


@pytest.mark.parametrize("marker", (True, "true"), ids=("boolean", "exact-string"))
def test_span_shaped_guards_still_reject_canonical_marker(marker, composite_guard_case):
    execute, composite, load_span = composite_guard_case
    span = SimpleNamespace(id=INPUT, span_attributes={LATE_KEY: marker})
    for check in (
        lambda: eval_module._process_mapping({}, span, KEY),
        lambda: eval_module._resolve_span_path(span, ""),
        lambda: execute(span),
    ):
        with pytest.raises(eval_module.EvalSkippedLateSpan) as caught:
            check()
        assert caught.value.skipped_reason == SKIP_REASON
    composite.assert_not_called()
    load_span.assert_not_called()
