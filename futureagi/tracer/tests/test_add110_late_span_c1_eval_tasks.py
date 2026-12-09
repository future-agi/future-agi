"""ADD110 C1B RED-first integration contracts, pinned to 1aaf8b2d.

Authoring only: no database tests were run when this packet was produced.
Run in the existing isolated PG + final-v2-CH harness. Only external evaluation,
billing and workflow dispatch are stubbed; selection, mapping, hydration,
materialization, claims, reaping, terminal writes and rollups are production code.

Storage recipe: ADD110-STORAGE/STORAGE.json, SHA-256
8d126c15253d1a9046f8a1f2f75a4db70c53387d3c5d14d66a2c4b1ccb2b633c.
No credential-shaped test values are needed. Literal marker spelling is the
binding public contract, not a secret. Exact case IDs also drive EXPECTATIONS.
"""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db.models import BooleanField, Case, Q, Value, When
from django.utils import timezone

from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.observation_span import EvalEntryStatus, EvalLogger, ObservationSpan
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.selectors.eval_tasks import row_resolver
from tracer.services.clickhouse.v2 import eval_loader, get_reader
from tracer.services.eval_tasks.entries import claim_pending_batch, materialize_pending
from tracer.services.eval_tasks.reaper import reap_stale_running
from tracer.services.eval_tasks.reconciler import reconcile
from tracer.services.eval_tasks.run_entry import run_entry
from tracer.tests._ch_seed import seed_ch_spans, seed_ch_trace, seed_ch_trace_sessions
from tracer.utils import eval as eval_utils

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

MARKER = "fi.trial.after_deadline"
CORE_CASES = [
    "bool_true",
    "string_true",
    "absent",
    "bool_false",
    "capital_true",
    "string_one",
    "number_one",
]
STORAGE_CASES = [
    "bool_true",
    "string_true",
    "absent",
    "bool_false",
    "null",
    "number_zero",
    "number_one",
    "number_two",
    "string_one",
    "capital_true",
    "upper_true",
    "padded_true",
    "string_false",
    "empty_list",
    "true_list",
    "empty_object",
    "nested_object",
]
CASE_VALUES = {
    "bool_true": True,
    "string_true": "true",
    "bool_false": False,
    "null": None,
    "number_zero": 0,
    "number_one": 1,
    "number_two": 2,
    "string_one": "1",
    "capital_true": "True",
    "upper_true": "TRUE",
    "padded_true": " true ",
    "string_false": "false",
    "empty_list": [],
    "true_list": [True],
    "empty_object": {},
    "nested_object": {"nested": True},
}
SELECTIONS = [
    "historical",
    "historical_workflow",
    "continuous_full",
    "continuous_delta",
    "compatibility",
]
STORES = ["postgres", "clickhouse"]
QUEUES = ["already_claimed", "pending", "reaped", "telemetry_retry"]
TARGETS = ["trace", "session"]
PLACEMENTS = [
    "metadata",
    "resource",
    "event",
    "input",
    "output",
    "deprecated",
    "deprecated_empty",
    "nested",
    "root_only",
]

# Exact positive is-late fragment from STORAGE.json. It is an independent
# fixture oracle, NOT prepended to the production selector under test.
CH_LATE_SQL = (
    "((mapContains(attrs_bool, %(late_key)s) "
    "AND attrs_bool[%(late_key)s] = %(late_bool_one)s) "
    "OR (mapContains(attrs_string, %(late_key)s) "
    "AND attrs_string[%(late_key)s] = %(late_string_true)s))"
)


def _late(case):
    # Explicit expected labels, not Python equality against True (1 == True).
    return case in {"bool_true", "string_true"}


def _attributes(case, payload):
    attrs = {"input.value": payload, "output.value": "add110 result"}
    if case != "absent":
        attrs[MARKER] = deepcopy(CASE_VALUES[case])
    return attrs


def _family(
    project,
    case,
    *,
    store="clickhouse",
    root_case="absent",
    root_observation_type="llm",
    project_version=None,
):
    """Real root + child + sibling, with valid project/trace/session ownership.

    CH-only vehicles deliberately have no PG ObservationSpan rows. PG variants
    use direct JSONField writes, never the legacy string-normalizing OTLP parser.
    All CH seeds go through the neighbouring tests' production adapter helper.
    """
    session = TraceSession.objects.create(project=project, name="add110-session")
    trace = Trace.objects.create(
        project=project,
        project_version=project_version,
        session=session,
        name="add110-trace",
        input="add110 trace input",
        output="add110 trace output",
    )
    stamp = timezone.now() - timedelta(minutes=2)
    start = stamp - timedelta(minutes=3)
    spans = []
    for index, (name, span_case, tokens) in enumerate(
        [("root", root_case, 10), ("child", case, 70), ("sibling", "absent", 20)]
    ):
        payload = f"add110 {name} payload"
        attrs = _attributes(span_case, payload)
        fields = {
            "id": uuid4().hex[:16],
            "project": project,
            "project_version": project_version,
            "trace": trace,
            "parent_span_id": None if index == 0 else spans[0].id,
            "name": name,
            "observation_type": root_observation_type if index == 0 else "llm",
            "start_time": start + timedelta(seconds=index),
            "end_time": start + timedelta(seconds=index + 1),
            "input": payload,
            "output": "add110 result",
            "span_attributes": attrs,
            "eval_attributes": deepcopy(attrs),
            "metadata": {},
            "resource_attributes": {},
            "span_events": [],
            "prompt_tokens": tokens,
            "completion_tokens": 0,
            "total_tokens": tokens,
            "status": "OK",
        }
        span = (
            ObservationSpan.objects.create(**fields)
            if store == "postgres"
            else ObservationSpan(**fields)
        )
        # The explicit version must precede the frozen selection ceiling.
        span.created_at = stamp
        span.updated_at = stamp
        spans.append(span)
    seed_ch_trace(trace)
    seed_ch_trace_sessions([session])
    seed_ch_spans(spans, version_from_created_at=True)
    return SimpleNamespace(
        project=project,
        session=session,
        trace=trace,
        root=spans[0],
        child=spans[1],
        sibling=spans[2],
        stamp=stamp,
        store=store,
    )


def _replace_child(family, case):
    """Replace the same physical CH key, not a new start-time identity."""
    child = family.child
    child.span_attributes = _attributes(case, "add110 child payload")
    child.eval_attributes = deepcopy(child.span_attributes)
    if family.store == "postgres":
        child.save(update_fields=["span_attributes", "eval_attributes"])
    child.created_at = family.stamp + timedelta(seconds=30)
    child.updated_at = child.created_at
    seed_ch_spans([child], version_from_created_at=True)


def _task(family, selection="historical", *, row_type=RowType.SPANS, config=None):
    continuous = selection.startswith("continuous")
    limit = 10_000 if selection == "historical_workflow" else 100
    if selection == "compatibility":
        # This is a valid persisted model value, not an invalid test vehicle.
        limit = None
    task = EvalTask.objects.create(
        project=family.project,
        name="add110-c1",
        filters={},
        sampling_rate=100.0,
        spans_limit=limit,
        row_type=row_type,
        run_type=RunType.CONTINUOUS if continuous else RunType.HISTORICAL,
        status=EvalTaskStatus.PENDING,
        start_time=family.stamp - timedelta(minutes=1),
    )
    if selection == "continuous_delta":
        task.continuous_cursor = family.stamp - timedelta(seconds=1)
        task.save(update_fields=["continuous_cursor"])
    if config is not None:
        task.evals.add(config)
    return task


def _selected(task):
    # Assert returned production membership, not SQL-text token presence.
    resolved = row_resolver.resolve_desired_rows(task, ceiling=timezone.now())
    return set(resolved.matched_ids)


def _expected_ids(family, case):
    ids = {family.root.id, family.sibling.id}
    if not _late(case):
        ids.add(family.child.id)
    return ids


def _loaded(family, store):
    with eval_loader.eval_read_source(store):
        return eval_loader.get_observation_span(
            family.child.id, project_id=family.project.id
        )


def _assert_marked_skip(call):
    """Reject with a structured lifecycle reason, not a generic input error."""
    with pytest.raises(ValueError) as caught:
        call()
    assert getattr(caught.value, "skipped_reason", None) == MARKER


def _configure(config, target="span", *, unrelated=False):
    path = {
        "span": "input",
        "trace": "spans.1.input",
        "session": "traces.0.spans.1.input",
    }[target]
    if unrelated:
        path = "name"
    config.mapping = {"input": path}
    config.save(update_fields=["mapping"])


def _claimed(task):
    entries = claim_pending_batch(task, 100)
    assert len(entries) == 1
    return entries[0]


def _terminal_assertions(status, entry, case, requests):
    entry.refresh_from_db()
    assert entry.config_hash
    assert not entry.error
    if _late(case):
        assert status == EvalEntryStatus.SKIPPED
        assert entry.status == EvalEntryStatus.SKIPPED
        assert entry.skipped_reason == MARKER
        assert requests == []
        assert eval_utils.eval_quality_value(entry) is None
    else:
        assert status == EvalEntryStatus.COMPLETED, entry.error_message
        assert entry.status == EvalEntryStatus.COMPLETED
        assert not entry.skipped_reason
        assert len(requests) == 1
        assert eval_utils.eval_quality_value(entry) == 100
    assert EvalLogger.objects.filter(eval_task_id=entry.eval_task_id).count() == 1
    _assert_result_counts([entry], int(_late(case)))


def _assert_result_counts(logs, expected_not_assessed):
    """Existing public keys expose not-assessed counts, including explicit zero."""
    response = eval_utils.score_evals(logs)
    not_assessed_count = response["unscored_count"]
    assert not_assessed_count == expected_not_assessed
    assert response["skipped_count"] == expected_not_assessed
    assert response["count"] == len(logs)
    assert response["scored_count"] == len(logs) - expected_not_assessed
    assert response["error_count"] == 0
    if expected_not_assessed == 0:
        assert not_assessed_count == 0
        assert response["skipped_count"] == 0
    for config_id, per_config in response["eval_response_data"].items():
        config_logs = [
            row for row in logs if str(row.custom_eval_config_id) == config_id
        ]
        expected = sum(row.skipped_reason == MARKER for row in config_logs)
        not_assessed_count = per_config["unscored_count"]
        assert not_assessed_count == expected
        assert per_config["skipped_count"] == expected
        if expected == 0:
            assert not_assessed_count == 0
            assert per_config["skipped_count"] == 0


def _inline_assertions(rows, case, requests):
    assert rows.count() == 1
    row = rows.get()
    assert not row.error, row.error_message
    if _late(case):
        assert row.skipped_reason == MARKER
        assert requests == []
        assert eval_utils.eval_result_state(row) == "skipped"
        assert eval_utils.eval_quality_value(row) is None
    else:
        assert not row.skipped_reason
        assert len(requests) == 1
        assert eval_utils.eval_result_state(row) == "completed"
        assert eval_utils.eval_quality_value(row) == 100
    _assert_result_counts([row], int(_late(case)))


@pytest.mark.parametrize("case", STORAGE_CASES)
def test_storage_predicate_parity(project, case):
    """Independent seed proof: exact ORM + CH SQL + hydrated strict types."""
    family = _family(project, case, store="postgres")
    scoped = ObservationSpan.objects.filter(
        project=project, trace=family.trace, id=family.child.id
    )
    late_q = Q(**{"span_attributes__fi.trial.after_deadline__exact": True}) | Q(
        **{"span_attributes__fi.trial.after_deadline__exact": "true"}
    )
    assert scoped.filter(late_q).exists() is _late(case)
    kept = scoped.annotate(
        _add110_late=Case(
            When(late_q, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        )
    ).filter(_add110_late=False)
    assert kept.exists() is (not _late(case))

    # FINAL resolves the physical version first. Scope is not provided by the
    # predicate; it is explicitly supplied by this oracle query.
    with get_reader() as reader:
        rows = reader._client.query(
            f"SELECT {CH_LATE_SQL}, attrs_bool, attrs_string, attrs_number "
            "FROM spans FINAL WHERE project_id = %(pid)s "
            "AND trace_id = %(tid)s AND id = %(sid)s AND is_deleted = 0",
            parameters={
                "late_key": MARKER,
                "late_bool_one": 1,
                "late_string_true": "true",
                "pid": str(project.id),
                "tid": str(family.trace.id),
                "sid": family.child.id,
            },
        ).result_rows
    assert len(rows) == 1
    is_late, bool_map, string_map, number_map = rows[0]
    assert bool(is_late) is _late(case)
    loaded = _loaded(family, "clickhouse")
    value = loaded.span_attributes.get(MARKER)
    strict_late = value is True or (isinstance(value, str) and value == "true")
    assert strict_late is _late(case)
    if case == "bool_true":
        assert bool_map[MARKER] == 1
        assert MARKER not in string_map and MARKER not in number_map
        assert value is True
    elif case == "string_true":
        assert string_map[MARKER] == "true"
        assert MARKER not in bool_map and MARKER not in number_map
        assert type(value) is str
    elif case == "number_one":
        assert number_map[MARKER] == 1
        assert MARKER not in bool_map and MARKER not in string_map
        assert type(value) in (int, float)
    elif case == "absent":
        assert MARKER not in loaded.span_attributes


@pytest.mark.parametrize("selection", SELECTIONS)
@pytest.mark.parametrize("case", CORE_CASES)
def test_selection(project, selection, case):
    family = _family(project, case)
    task = _task(family, selection)
    assert not ObservationSpan.objects.filter(id=family.child.id).exists()
    assert _selected(task) == _expected_ids(family, case)


@pytest.mark.parametrize("selection", ["historical", "continuous_full"])
@pytest.mark.parametrize("case", CORE_CASES)
def test_voice_selection(project, selection, case):
    # observation_type belongs to the RMT key: llm -> conversation is NOT a
    # replacement. Seed the final root type and case exactly once.
    family = _family(
        project, "absent", root_case=case, root_observation_type="conversation"
    )
    root = family.root
    with get_reader() as reader:
        rows = reader._client.query(
            f"SELECT observation_type, {CH_LATE_SQL} FROM spans FINAL "
            "WHERE project_id = %(pid)s AND trace_id = %(tid)s "
            "AND id = %(sid)s AND is_deleted = 0",
            parameters={
                "late_key": MARKER,
                "late_bool_one": 1,
                "late_string_true": "true",
                "pid": str(project.id),
                "tid": str(family.trace.id),
                "sid": root.id,
            },
        ).result_rows
    assert len(rows) == 1
    assert rows[0][0] == "conversation"
    assert bool(rows[0][1]) is _late(case)
    task = _task(family, selection, row_type=RowType.VOICE_CALLS)
    assert _selected(task) == (set() if _late(case) else {root.id})


@pytest.mark.parametrize(
    "selection", ["historical", "continuous_full", "continuous_delta"]
)
@pytest.mark.parametrize("case", CORE_CASES)
def test_latest_selection(project, selection, case):
    # A late old version must not poison an eligible replacement; an eligible
    # old version must not resurrect a now-late row through predicate pushdown.
    family = _family(project, "absent" if _late(case) else "bool_true")
    _replace_child(family, case)
    value = _loaded(family, "clickhouse").span_attributes.get(MARKER)
    observed_late = value is True or (isinstance(value, str) and value == "true")
    assert observed_late is _late(case)
    task = _task(family, selection)
    assert _selected(task) == _expected_ids(family, case)


@pytest.mark.parametrize("selection", ["historical", "continuous_full"])
@pytest.mark.parametrize("entrypoint", ["materialize", "reconcile"])
@pytest.mark.parametrize("case", CORE_CASES)
def test_materialization(project, custom_eval_config, selection, entrypoint, case):
    family = _family(project, case)
    task = _task(family, selection, config=custom_eval_config)
    if entrypoint == "materialize":
        materialize_pending(task)
    else:
        reconcile(task)
    entries = EvalLogger.objects.filter(eval_task_id=str(task.id))
    assert set(entries.values_list("observation_span_id", flat=True)) == _expected_ids(
        family, case
    )
    assert set(entries.values_list("status", flat=True)) == {EvalEntryStatus.PENDING}


@pytest.mark.parametrize("selection", ["historical", "continuous_full"])
@pytest.mark.parametrize("case", CORE_CASES)
def test_reconcile_reentry(project, custom_eval_config, selection, case):
    family = _family(project, "absent")
    task = _task(family, selection, config=custom_eval_config)
    first = reconcile(task)
    assert first.created == 3
    original = dict(
        EvalLogger.objects.filter(eval_task_id=str(task.id)).values_list(
            "observation_span_id", "id"
        )
    )
    assert set(original) == _expected_ids(family, "absent")
    _replace_child(family, case)
    if selection == "continuous_full":
        # The second pass is a delta with a floor BETWEEN the old/new versions.
        # This proves changed-child candidacy without a clock sleep or mock.
        task.continuous_cursor = family.stamp + timedelta(seconds=15)
        task.save(update_fields=["continuous_cursor"])
    second = reconcile(task)
    assert second.created == 0
    assert second.requeued == 0
    assert second.dropped == int(_late(case))
    entries = EvalLogger.objects.filter(eval_task_id=str(task.id))
    assert dict(entries.values_list("observation_span_id", "id")) == {
        span_id: entry_id
        for span_id, entry_id in original.items()
        if span_id in _expected_ids(family, case)
    }
    assert set(entries.values_list("status", flat=True)) == {EvalEntryStatus.PENDING}


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("case", STORAGE_CASES)
def test_span_mapping(project, eval_template, store, case):
    family = _family(project, case, store=store)
    span = _loaded(family, store)

    def resolve():
        return eval_utils._process_mapping({"input": "input"}, span, eval_template.id)

    if _late(case):
        _assert_marked_skip(resolve)
    else:
        assert resolve() == {"input": "add110 child payload"}


@pytest.mark.parametrize("case", CORE_CASES)
def test_empty_mapping(project, eval_template, case):
    family = _family(project, case)
    span = _loaded(family, "clickhouse")

    def resolve():
        return eval_utils._process_mapping({}, span, eval_template.id)

    if _late(case):
        _assert_marked_skip(resolve)
    else:
        assert resolve() == {}


@pytest.mark.parametrize("store", STORES)
def test_missing_attribute_skip_is_distinct(project, eval_template, store):
    family = _family(project, "absent", store=store)
    span = _loaded(family, store)
    with pytest.raises(eval_utils.EvalSkippedMissingAttribute) as caught:
        eval_utils._process_mapping(
            {"input": "add110_missing_input"}, span, eval_template.id
        )
    reason = caught.value.skipped_reason
    assert reason == "missing_required_attribute: add110_missing_input"
    assert reason != MARKER


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("placement", PLACEMENTS)
def test_marker_placement(project, eval_template, store, placement):
    family = _family(project, "absent", store=store)
    child = family.child
    if placement == "metadata":
        child.metadata = {MARKER: True}
    elif placement == "resource":
        child.resource_attributes = {MARKER: True}
    elif placement == "event":
        child.span_events = [{"name": "add110", "attributes": {MARKER: True}}]
    elif placement == "input":
        child.input = {MARKER: True}
        child.span_attributes["input.value"] = {MARKER: True}
    elif placement == "output":
        child.output = {MARKER: True}
        child.span_attributes["output.value"] = {MARKER: True}
    elif placement in {"deprecated", "deprecated_empty"}:
        child.eval_attributes = {MARKER: True}
        if placement == "deprecated_empty":
            child.span_attributes = {}
    elif placement == "nested":
        child.span_attributes["fi"] = {"trial": {"after_deadline": True}}
    elif placement == "root_only":
        family.root.span_attributes[MARKER] = True
        family.root.created_at = family.stamp + timedelta(seconds=30)
        if store == "postgres":
            family.root.save(update_fields=["span_attributes"])
        seed_ch_spans([family.root], version_from_created_at=True)
    if store == "postgres":
        child.save(
            update_fields=[
                "metadata",
                "resource_attributes",
                "span_events",
                "input",
                "output",
                "span_attributes",
                "eval_attributes",
            ]
        )
    child.created_at = family.stamp + timedelta(seconds=30)
    seed_ch_spans([child], version_from_created_at=True)
    span = _loaded(family, store)
    assert MARKER not in span.span_attributes
    # Mapping a public field still reaches the real resolver even when payload
    # decoys contain the marker. Do not accidentally scan serialized free text.
    assert eval_utils._process_mapping({"input": "name"}, span, eval_template.id) == {
        "input": "child"
    }


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("case", CORE_CASES)
def test_mapped_child(project, eval_template, store, target, case):
    family = _family(project, case, store=store)
    mapping = {
        "input": "spans.1.input" if target == "trace" else "traces.0.spans.1.input"
    }

    def resolve():
        if target == "trace":
            return eval_utils.resolve_trace_mapping_lean_first(
                mapping, family.trace, eval_template.id
            )
        return eval_utils.resolve_session_mapping_lean_first(
            mapping, family.session, eval_template.id
        )

    with eval_loader.eval_read_source(store):
        if _late(case):
            # The sibling has a usable but DIFFERENT payload: replacing index 1
            # after deleting the child would be detectable as a false success.
            _assert_marked_skip(resolve)
        else:
            assert resolve() == {"input": "add110 child payload"}


@pytest.mark.parametrize("selection", ["historical", "continuous_full"])
@pytest.mark.parametrize("queue", QUEUES)
@pytest.mark.parametrize("case", CORE_CASES)
def test_queued_entry(
    project,
    custom_eval_config,
    stub_run_eval,
    stub_cost_log,
    monkeypatch,
    selection,
    queue,
    case,
):
    family = _family(project, "absent")
    _configure(custom_eval_config)
    task = _task(family, selection, config=custom_eval_config)
    # These IDs were selected BEFORE a new physical row carried the marker.
    assert materialize_pending(task, [family.child.id]) == 1
    entry = None if queue == "pending" else _claimed(task)
    if queue == "telemetry_retry":

        def interrupted_read(*args, **kwargs):
            raise eval_loader.EvalTelemetryReadError("synthetic retryable read")

        with monkeypatch.context() as patch:
            patch.setattr(eval_loader, "get_observation_span", interrupted_read)
            with pytest.raises(eval_loader.EvalTelemetryReadError):
                run_entry(entry)
        entry.refresh_from_db()
        assert entry.status == EvalEntryStatus.RUNNING
        assert stub_run_eval.requests == []
    elif queue == "reaped":
        EvalLogger.objects.filter(id=entry.id).update(
            updated_at=timezone.now() - timedelta(hours=3)
        )
        reaped = reap_stale_running(task, older_than_seconds=600, max_attempts=3)
        assert reaped == (1, 0)
        entry = _claimed(task)
        assert entry.attempts == 1
    _replace_child(family, case)
    if entry is None:
        entry = _claimed(task)
    _terminal_assertions(run_entry(entry), entry, case, stub_run_eval.requests)
    assert not ObservationSpan.objects.filter(id=family.child.id).exists()


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("case", CORE_CASES)
def test_queued_mapped_target(
    project, custom_eval_config, stub_run_eval, stub_cost_log, target, case
):
    family = _family(project, "absent")
    _configure(custom_eval_config, target)
    row_type = RowType.TRACES if target == "trace" else RowType.SESSIONS
    task = _task(family, row_type=row_type, config=custom_eval_config)
    target_id = str(family.trace.id if target == "trace" else family.session.id)
    assert materialize_pending(task, [target_id]) == 1
    entry = _claimed(task)
    _replace_child(family, case)
    _terminal_assertions(run_entry(entry), entry, case, stub_run_eval.requests)


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("case", ["bool_true", "string_true"])
def test_unrelated_child_does_not_block_target(
    project, custom_eval_config, stub_run_eval, stub_cost_log, target, case
):
    family = _family(project, case)
    _configure(custom_eval_config, target, unrelated=True)
    row_type = RowType.TRACES if target == "trace" else RowType.SESSIONS
    task = _task(family, row_type=row_type, config=custom_eval_config)
    target_id = str(family.trace.id if target == "trace" else family.session.id)
    assert materialize_pending(task, [target_id]) == 1
    entry = _claimed(task)
    # Target mapping reads name, not the late child's input.
    _terminal_assertions(run_entry(entry), entry, "absent", stub_run_eval.requests)


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("provided", ["load", "provided"])
@pytest.mark.parametrize("case", CORE_CASES)
def test_direct_execution(
    project, custom_eval_config, stub_run_eval, stub_cost_log, store, provided, case
):
    family = _family(project, case, store=store)
    supplied = _loaded(family, store) if provided == "provided" else None

    def execute():
        return eval_utils._execute_evaluation(
            observation_span_id=family.child.id,
            custom_eval_config_id=custom_eval_config.id,
            eval_task_id=None,
            type=eval_utils.OBSERVE,
            run_params={"input": "already mapped input"},
            observation_span=supplied,
            project_id=project.id,
        )

    with eval_loader.eval_read_source(store):
        if _late(case):
            _assert_marked_skip(execute)
            assert stub_run_eval.requests == []
        else:
            execute()
            assert len(stub_run_eval.requests) == 1
            logs = EvalLogger.objects.filter(observation_span_id=family.child.id)
            assert logs.count() == 1
            assert not logs.get().error
            assert not logs.get().skipped_reason
            _assert_result_counts(list(logs), 0)


@pytest.mark.parametrize("case", CORE_CASES)
def test_composite_execution(
    project, custom_eval_config, eval_template, monkeypatch, case
):
    family = _family(project, case)
    parent = EvalTemplate.objects.create(
        name="add110 composite",
        organization=project.organization,
        workspace=project.workspace,
        template_type="composite",
        aggregation_enabled=True,
        config={},
    )
    CompositeEvalChild.objects.create(parent=parent, child=eval_template, order=0)
    custom_eval_config.eval_template = parent
    custom_eval_config.save(update_fields=["eval_template"])
    calls = []

    def child_execution(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            aggregate_score=1.0, aggregate_pass=True, summary="pass", child_results=[]
        )

    monkeypatch.setattr(
        "model_hub.utils.composite_execution.execute_composite_children_sync",
        child_execution,
    )

    def execute():
        return eval_utils._execute_evaluation(
            observation_span_id=family.child.id,
            custom_eval_config_id=custom_eval_config.id,
            eval_task_id=None,
            type=eval_utils.OBSERVE,
            run_params={"input": "already mapped input"},
            project_id=project.id,
        )

    with eval_loader.eval_read_source("clickhouse"):
        if _late(case):
            _assert_marked_skip(execute)
            assert calls == []
        else:
            result = execute()
            assert len(calls) == 1
            assert str(result["trace"].id) == str(family.trace.id)
            assert not result.get("error", False)


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("case", CORE_CASES)
def test_inline_observe(
    project, custom_eval_config, stub_run_eval, stub_cost_log, store, case
):
    family = _family(project, case, store=store)
    _configure(custom_eval_config)
    # Avoid Temporal decorator connection management, exactly as inline_temporal
    # does in conftest. No task ID: legacy task-ID payloads redirect instead.
    with eval_loader.eval_read_source(store):
        eval_utils.evaluate_observation_span_observe._original_func(
            observation_span_id=family.child.id,
            custom_eval_config_id=custom_eval_config.id,
        )
    rows = EvalLogger.objects.filter(observation_span_id=family.child.id)
    _inline_assertions(rows, case, stub_run_eval.requests)


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("case", CORE_CASES)
def test_inline_mapped_target(
    project, custom_eval_config, stub_run_eval, stub_cost_log, store, target, case
):
    family = _family(project, case, store=store)
    _configure(custom_eval_config, target)
    with eval_loader.eval_read_source(store):
        if target == "trace":
            eval_utils.evaluate_trace_observe._original_func(
                trace_id=family.trace.id,
                custom_eval_config_id=custom_eval_config.id,
            )
        else:
            eval_utils.evaluate_trace_session_observe._original_func(
                session_id=family.session.id,
                custom_eval_config_id=custom_eval_config.id,
            )
    rows = EvalLogger.objects.filter(custom_eval_config=custom_eval_config)
    _inline_assertions(rows, case, stub_run_eval.requests)
    row = rows.get()
    assert row.target_type == target
    if target == "trace":
        assert row.trace_id == family.trace.id
        assert row.observation_span_id == family.root.id
    else:
        assert row.trace_session_id == family.session.id


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("entrypoint", ["wrapper", "tag_runner"])
@pytest.mark.parametrize("case", CORE_CASES)
def test_experiment_span_lifecycle(
    project,
    project_version,
    custom_eval_config,
    stub_run_eval,
    stub_cost_log,
    monkeypatch,
    store,
    entrypoint,
    case,
):
    family = _family(project, case, store=store, project_version=project_version)
    _configure(custom_eval_config)
    wrapper = eval_utils.evaluate_observation_span._original_func
    # Keep the real wrapper, not a guard mock. Only bypass the Temporal
    # decorator's connection management at the runner -> wrapper boundary.
    monkeypatch.setattr(eval_utils, "evaluate_observation_span", wrapper)
    with eval_loader.eval_read_source(store):
        if entrypoint == "wrapper":
            wrapper(
                observation_span_id=family.child.id,
                custom_eval_config_id=custom_eval_config.id,
            )
        else:
            eval_utils.eval_observation_span_runner._original_func(
                family.child.id,
                [
                    {
                        "type": "OBSERVATION_SPAN_TYPE",
                        "value": "llm",
                        "custom_eval_config_id": str(custom_eval_config.id),
                    }
                ],
            )
    rows = EvalLogger.objects.filter(
        observation_span_id=family.child.id, custom_eval_config=custom_eval_config
    )
    _inline_assertions(rows, case, stub_run_eval.requests)


@pytest.mark.parametrize("case", CORE_CASES)
def test_retired_payload_does_not_evaluate(
    project, custom_eval_config, stub_run_eval, monkeypatch, case
):
    family = _family(project, case)
    task = _task(family, config=custom_eval_config)
    bridged = []

    def bridge(eval_task):
        bridged.append(str(eval_task.id))
        return True

    monkeypatch.setattr("tracer.utils.eval_tasks._bridge_retired_dispatcher", bridge)
    eval_utils.evaluate_observation_span_observe._original_func(
        observation_span_id=family.child.id,
        custom_eval_config_id=custom_eval_config.id,
        eval_task_id=str(task.id),
    )
    assert bridged == [str(task.id)]
    assert stub_run_eval.requests == []
    assert not EvalLogger.objects.filter(eval_task_id=str(task.id)).exists()


@pytest.mark.parametrize("population", ["only_target", "with_sibling"])
@pytest.mark.parametrize("case", CORE_CASES)
def test_rollup_counts(
    project, custom_eval_config, stub_run_eval, stub_cost_log, population, case
):
    family = _family(project, case)
    _configure(custom_eval_config)
    task = _task(family, config=custom_eval_config)
    ids = [family.child.id]
    if population == "with_sibling":
        ids.append(family.sibling.id)
    assert materialize_pending(task, ids) == len(ids)
    entries = claim_pending_batch(task, 100)
    assert len(entries) == len(ids)
    for entry in entries:
        run_entry(entry)
    logs = list(EvalLogger.objects.filter(eval_task_id=str(task.id)))
    for row in logs:
        if row.observation_span_id == family.child.id and _late(case):
            assert row.skipped_reason == MARKER
            assert not row.error
        else:
            assert not row.skipped_reason
    _assert_result_counts(logs, int(_late(case)))
    response = eval_utils.score_evals(logs)
    skipped = int(_late(case))
    assessed = len(ids) - skipped
    # These are existing public count keys, not a fabricated new counter. Late
    # attempts must remain visible as unscored/skipped, never quality score zero.
    assert response["count"] == len(ids)
    assert response["unscored_count"] == skipped
    assert response["skipped_count"] == skipped
    assert response["scored_count"] == assessed
    assert response["error_count"] == 0
    assert response["failed_count"] == 0
    assert response["avg_score"] == (100 if assessed else None)
    assert len(stub_run_eval.requests) == assessed
    per_config = response["eval_response_data"][str(custom_eval_config.id)]
    assert per_config["unscored_count"] == skipped
    assert per_config["skipped_count"] == skipped


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(
    "case", ["absent", "bool_false", "capital_true", "string_one", "number_one"]
)
def test_eval_context_healthy(project, target, case):
    # Only preserve the agreed healthy behavior. The bound contract does not
    # define a new optional-context omission schema; CENSUS records the handoff.
    family = _family(project, case)
    if target == "trace":
        context = eval_utils.build_trace_context(family.trace)
        count_key = "span_count"
        inline = context["spans"]
    else:
        context = eval_utils.build_session_context(family.session)
        assert context is not None
        count_key = "total_spans"
        inline = [span for trace in context["traces"] for span in trace["spans"]]
    assert context[count_key] == 3
    assert context["total_tokens"] == 100
    assert {span["id"] for span in inline} == _expected_ids(family, case)
