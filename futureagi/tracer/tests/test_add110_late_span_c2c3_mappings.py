"""ADD110 C2/C3 RED-first contracts; base 1aaf8b2d, storage bound in census.

Run only in the isolated PG + CH25 harness. No evaluator/provider is called.
A late input must produce the specific typed skip, never empty text or a sibling.
The proposed not_assessed_count surface is absent on base, even for clean rows:
its presence/zero contracts are RED; the separate completed-score invariant is GREEN.
"""

import json
from datetime import UTC, datetime, timedelta
from itertools import product
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db.models import BooleanField, Case, Q, Value, When
from rest_framework.test import APIRequestFactory

from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.observation_span import EvalEntryStatus, EvalLogger, ObservationSpan
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.selectors.eval_tasks.row_resolver import (
    iter_desired_rows,
    resolve_desired_rows,
)
from tracer.services.clickhouse.v2.eval_loader import eval_read_source
from tracer.services.eval_tasks.entries import (
    claim_pending_batch,
    materialize_pending,
    persist_eval_result,
)
from tracer.services.eval_tasks.reaper import reap_stale_running
from tracer.services.eval_tasks.run_entry import run_entry
from tracer.services.eval_tiles import build_eval_rollup, count_mode_cell
from tracer.tests._ch_seed import (
    _get_ch_client,
    seed_ch_spans,
    seed_ch_trace_sessions,
    seed_ch_traces,
)
from tracer.utils import eval as eval_utils

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.integration,
    pytest.mark.usefixtures("ch_seed"),
]

LATE_KEY = "fi.trial.after_deadline"
MARKERS = {
    "bool-true": True,
    "string-true": "true",
    "false": False,
    "absent": None,
    "upper-true": "True",
    "string-one": "1",
    "number-one": 1,
    "null": None,
    "padded-true": " true ",
}
ROUTES = (
    "trace-pg-direct",
    "trace-pg-wrapper",
    "trace-ch-direct",
    "trace-ch-wrapper",
    "trace-ch-only",
    "session-pg-direct",
    "session-pg-wrapper",
    "session-ch-direct",
    "session-ch-wrapper",
    "session-ch-only",
)
SELECTORS = ("1", "first", "last")
TAILS = ("output", "span_attributes.answer")
HEAVY_ROUTES = (
    "trace-pg-direct",
    "trace-ch-wrapper",
    "trace-ch-only",
    "session-pg-direct",
    "session-ch-wrapper",
    "session-ch-only",
)
PG_ROUTES = (
    "trace-pg-direct",
    "trace-pg-wrapper",
    "session-pg-direct",
    "session-pg-wrapper",
)
NONCARRIERS = ("metadata", "resource", "events", "input", "eval_attributes", "nested")
SCOPES = ("trace", "session")
CH_LATE_SQL = (
    "((mapContains(attrs_bool, %(late_key)s) "
    "AND attrs_bool[%(late_key)s] = %(late_bool_one)s) "
    "OR (mapContains(attrs_string, %(late_key)s) "
    "AND attrs_string[%(late_key)s] = %(late_string_true)s))"
)


def _cases(*axes):
    return [pytest.param(*case, id="-".join(case)) for case in product(*axes)]


def _is_late(marker):
    value = MARKERS[marker]
    return value is True or (isinstance(value, str) and value == "true")


def _late_q():
    # Exact JSON types: number 1 is not boolean true; dots are one JSON key.
    return Q(**{f"span_attributes__{LATE_KEY}__exact": True}) | Q(
        **{f"span_attributes__{LATE_KEY}__exact": "true"}
    )


def _assert_stored_marker(world, marker):
    """Execute the bound storage predicates, not a SQL-text presence check."""
    scoped = ObservationSpan.objects.filter(trace=world.trace, project=world.project)
    if world.ch_only:
        assert not scoped.exists()
    else:
        expected = {world.child.id} if _is_late(marker) else set()
        assert set(scoped.filter(_late_q()).values_list("id", flat=True)) == expected
        retained = scoped.annotate(
            _add110_late=Case(
                When(_late_q(), then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
        ).filter(_add110_late=False)
        assert (
            set(retained.values_list("id", flat=True))
            == {span.id for span in world.spans} - expected
        )
    client = _get_ch_client()
    try:
        rows = client.query(
            "SELECT id, " + CH_LATE_SQL + " AS late FROM spans FINAL "
            "WHERE project_id = %(project)s AND trace_id = %(trace)s",
            parameters={
                "project": str(world.project.id),
                "trace": str(world.trace.id),
                "late_key": LATE_KEY,
                "late_bool_one": 1,
                "late_string_true": "true",
            },
        ).result_rows
    finally:
        client.close()
    assert {str(row[0]) for row in rows} == {span.id for span in world.spans}
    assert {str(row[0]) for row in rows if row[1]} == (
        {world.child.id} if _is_late(marker) else set()
    )


@pytest.fixture
def make_world(project):
    def make(
        marker="absent",
        selector="1",
        *,
        ch_only=False,
        noncarrier=None,
        deprecated_marker=None,
    ):
        now = datetime.now(UTC) - timedelta(minutes=2)
        session = TraceSession.objects.create(project=project, name="add110-session")
        trace = Trace.objects.create(
            project=project, session=session, name="add110-trace", output="trace-value"
        )
        offsets = {
            "1": {"root": 0, "child": 1, "sibling": 2},
            # Deliberate clock skew exercises first without removing the root.
            "first": {"child": 0, "root": 1, "sibling": 2},
            "last": {"root": 0, "sibling": 1, "child": 2},
        }[selector]
        root_id = uuid4().hex[:16]
        spans = []
        for role in ("root", "child", "sibling"):
            text = f"{role}-value"
            attrs = {"answer": text, "llm": {"messages": [{"content": text}]}}
            if role == "child" and marker != "absent":
                attrs[LATE_KEY] = MARKERS[marker]
            fields = {
                "id": root_id if role == "root" else uuid4().hex[:16],
                "project": project,
                "trace": trace,
                "name": role,
                "observation_type": "llm",
                "parent_span_id": None if role == "root" else root_id,
                "start_time": now + timedelta(seconds=offsets[role]),
                "end_time": now + timedelta(seconds=offsets[role] + 1),
                "output": text,
                "input": "plain-input",
                "span_attributes": attrs,
                "eval_attributes": dict(attrs),
                "resource_attributes": {},
                "metadata": {},
            }
            if role == "child" and noncarrier:
                fields["eval_attributes"] = {}
                if noncarrier == "metadata":
                    fields["metadata"] = {LATE_KEY: True}
                elif noncarrier == "resource":
                    fields["resource_attributes"] = {LATE_KEY: True}
                elif noncarrier == "events":
                    fields["span_events"] = [{"attributes": {LATE_KEY: True}}]
                elif noncarrier == "input":
                    fields["input"] = {LATE_KEY: True}
                elif noncarrier == "eval_attributes":
                    fields["eval_attributes"] = {LATE_KEY: True}
                elif noncarrier == "nested":
                    attrs["fi"] = {"trial": {"after_deadline": True}}
            if role == "child" and deprecated_marker is not None:
                assert marker == "absent"
                fields["span_attributes"] = {}
                fields["eval_attributes"] = {LATE_KEY: MARKERS[deprecated_marker]}
            span = (
                ObservationSpan(**fields)
                if ch_only
                else ObservationSpan.objects.create(**fields)
            )
            # auto_now_add is overridden only on the CH seed projection.
            span.created_at = now
            span.updated_at = now
            spans.append(span)
        seed_ch_spans(spans, version_from_created_at=True)
        seed_ch_traces([trace])
        seed_ch_trace_sessions([session])
        ordered = sorted(spans, key=lambda span: (span.start_time, span.id))
        world = SimpleNamespace(
            project=project,
            session=session,
            trace=trace,
            root=spans[0],
            child=spans[1],
            sibling=spans[2],
            spans=spans,
            selector=selector,
            sibling_index=str(ordered.index(spans[2])),
            root_index=str(ordered.index(spans[0])),
            ch_only=ch_only,
            now=now,
        )
        _assert_stored_marker(world, marker)
        return world

    return make


def _path(scope, selector, tail, trace_selector="0"):
    prefix = f"traces.{trace_selector}." if scope == "session" else ""
    return f"{prefix}spans.{selector}.{tail}"


def _resolve(route, world, template, path, *, witnesses=None):
    scope, backend, mode = route.split("-")
    subject = world.trace if scope == "trace" else world.session
    resolver = getattr(
        eval_utils,
        f"_process_{scope}_mapping"
        if mode == "direct"
        else f"resolve_{scope}_mapping_lean_first",
    )
    kwargs = {"filter_witnesses": witnesses} if witnesses is not None else {}
    with eval_read_source("postgres" if backend == "pg" else "clickhouse"):
        return resolver({"answer": path}, subject, template.id, **kwargs)


def _assert_not_assessed(call):
    try:
        result = call()
    except Exception as exc:
        # Neither arbitrary ValueError nor any OTHER typed skip is acceptable.
        assert getattr(exc, "skipped_reason", None) == LATE_KEY, (
            f"Expected the late-span typed reason, got {type(exc).__name__}"
        )
    else:
        pytest.fail(f"Late child was assessed or silently substituted: {result!r}")


def _check_mapping(route, world, template, marker, tail, *, path=None):
    scope = route.split("-", 1)[0]
    clean_path = _path(scope, world.sibling_index, tail)
    assert _resolve(route, world, template, clean_path) == {"answer": "sibling-value"}
    root_path = _path(scope, world.root_index, "output")
    assert _resolve(route, world, template, root_path) == {"answer": "root-value"}
    selected_path = path or _path(scope, world.selector, tail)
    if _is_late(marker):
        _assert_not_assessed(lambda: _resolve(route, world, template, selected_path))
    else:
        assert _resolve(route, world, template, selected_path) == {
            "answer": "child-value"
        }
    # A rejection must not leave context state that poisons a separate input.
    assert _resolve(route, world, template, clean_path) == {"answer": "sibling-value"}


@pytest.mark.parametrize(
    ("route", "selector", "tail", "marker"),
    _cases(ROUTES, SELECTORS, TAILS, MARKERS),
)
def test_mapping_late_child_contract(
    route, selector, tail, marker, make_world, eval_template
):
    world = make_world(marker, selector, ch_only=route.endswith("-only"))
    _check_mapping(route, world, eval_template, marker, tail)


@pytest.mark.parametrize(("route", "marker"), _cases(HEAVY_ROUTES, MARKERS))
def test_heavy_custom_mapping_contract(route, marker, make_world, eval_template):
    eval_template.config = {"custom_eval": True}
    eval_template.save(update_fields=["config"])
    world = make_world(marker, ch_only=route.endswith("-only"))
    _check_mapping(route, world, eval_template, marker, "llm.messages.0.content")


@pytest.mark.parametrize(("route", "carrier"), _cases(ROUTES, NONCARRIERS))
def test_noncarrier_marker_does_not_exclude(route, carrier, make_world, eval_template):
    world = make_world(ch_only=route.endswith("-only"), noncarrier=carrier)
    _check_mapping(route, world, eval_template, "absent", "output")


@pytest.mark.parametrize(
    ("route", "marker"), _cases(PG_ROUTES, ("bool-true", "string-true"))
)
def test_empty_canonical_deprecated_marker_does_not_exclude(
    route, marker, make_world, eval_template
):
    world = make_world(deprecated_marker=marker)
    world.child.refresh_from_db()
    assert world.child.span_attributes == {}
    assert world.child.eval_attributes == {LATE_KEY: MARKERS[marker]}
    # No fabricated canonical answer: output is a real public model column.
    _check_mapping(route, world, eval_template, "absent", "output")


@pytest.mark.parametrize(("route", "marker"), _cases(HEAVY_ROUTES, MARKERS))
def test_whole_attribute_bag_contract(route, marker, make_world, eval_template):
    world = make_world(marker, ch_only=route.endswith("-only"))
    path = _path(route.split("-", 1)[0], "1", "span_attributes")
    if _is_late(marker):
        _assert_not_assessed(lambda: _resolve(route, world, eval_template, path))
    else:
        result = _resolve(route, world, eval_template, path)
        assert json.loads(result["answer"])["answer"] == "child-value"


@pytest.mark.parametrize(
    ("route", "marker"), _cases(ROUTES, ("bool-true", "string-true"))
)
def test_nonspan_mapping_survives_late_child(route, marker, make_world, eval_template):
    world = make_world(marker, ch_only=route.endswith("-only"))
    expected = "add110-trace" if route.startswith("trace-") else "add110-session"
    assert _resolve(route, world, eval_template, "name") == {"answer": expected}


@pytest.mark.parametrize(
    ("binding", "marker"), _cases(("explicit", "unique-key"), MARKERS)
)
def test_filter_witness_contract(binding, marker, make_world, eval_template):
    world = make_world(marker, ch_only=True)
    witness = {
        "project_id": str(world.project.id),
        "trace_id": str(world.trace.id),
        "span_id": str(world.child.id),
        "start_time": world.child.start_time.isoformat(),
        "filter_ordinal": 0,
        "column_id": "answer",
    }
    # Numeric 2 ordinarily selects the clean sibling, NOT the witnessed child.
    path = (
        "filter_spans.0.span_attributes.answer"
        if binding == "explicit"
        else "spans.2.span_attributes.answer"
    )

    def resolve():
        return _resolve(
            "trace-ch-wrapper", world, eval_template, path, witnesses=[witness]
        )

    if _is_late(marker):
        _assert_not_assessed(resolve)
    else:
        assert resolve() == {"answer": "child-value"}
    assert _resolve("trace-ch-wrapper", world, eval_template, "spans.2.output") == {
        "answer": "sibling-value"
    }


@pytest.mark.parametrize(
    ("backend", "trace_selector", "marker"),
    _cases(("pg", "ch"), ("0", "first", "last"), MARKERS),
)
def test_session_trace_selector_contract(
    backend, trace_selector, marker, make_world, eval_template
):
    world = make_world(marker)
    other = Trace.objects.create(
        project=world.project, session=world.session, name="clean-trace"
    )
    other_time = world.now + timedelta(seconds=-20 if trace_selector == "last" else 20)
    span = ObservationSpan.objects.create(
        id=uuid4().hex[:16],
        project=world.project,
        trace=other,
        name="other-root",
        observation_type="llm",
        parent_span_id=None,
        start_time=other_time,
        end_time=other_time + timedelta(seconds=1),
        span_attributes={},
        output="other-trace-value",
    )
    span.created_at = world.now
    seed_ch_spans([span])
    seed_ch_traces([other])
    route = f"session-{backend}-wrapper"
    selected = _path("session", "1", "output", trace_selector)
    if _is_late(marker):
        _assert_not_assessed(lambda: _resolve(route, world, eval_template, selected))
    else:
        assert _resolve(route, world, eval_template, selected) == {
            "answer": "child-value"
        }
    other_selector = "0" if trace_selector == "last" else "1"
    assert _resolve(
        route, world, eval_template, _path("session", "0", "output", other_selector)
    ) == {"answer": "other-trace-value"}


def _replace_ch_marker(world, marker):
    world.child.span_attributes.pop(LATE_KEY, None)
    if marker != "absent":
        world.child.span_attributes[LATE_KEY] = MARKERS[marker]
    world.child.eval_attributes = dict(world.child.span_attributes)
    world.child.created_at = world.now + timedelta(seconds=10)
    seed_ch_spans([world.child], version_from_created_at=True)
    _assert_stored_marker(world, marker)


@pytest.mark.parametrize(
    ("scope", "transition"), _cases(SCOPES, ("becomes-late", "becomes-clean"))
)
def test_latest_physical_version_controls_mapping(
    scope, transition, make_world, eval_template
):
    initial = "absent" if transition == "becomes-late" else "bool-true"
    current = "bool-true" if transition == "becomes-late" else "false"
    world = make_world(initial, ch_only=True)
    _replace_ch_marker(world, current)
    _check_mapping(f"{scope}-ch-only", world, eval_template, current, "output")


@pytest.mark.parametrize(
    ("scope", "run_kind", "marker"),
    _cases(SCOPES, ("historical", "continuous"), MARKERS),
)
def test_historical_and_continuous_selection_then_mapping(
    scope, run_kind, marker, make_world, eval_template
):
    world = make_world(marker)
    task = EvalTask.objects.create(
        project=world.project,
        name="add110-candidate",
        filters={},
        sampling_rate=100.0,
        spans_limit=100,
        row_type=RowType.TRACES if scope == "trace" else RowType.SESSIONS,
        run_type=RunType.HISTORICAL if run_kind == "historical" else RunType.CONTINUOUS,
        status=EvalTaskStatus.PENDING,
    )
    EvalTask.objects.filter(id=task.id).update(
        created_at=world.now - timedelta(minutes=1)
    )
    task.refresh_from_db()
    ids = {str(row_id) for batch in iter_desired_rows(task) for row_id in batch}
    target = world.trace if scope == "trace" else world.session
    assert str(target.id) in ids, "Do not exclude a whole target for one late child"
    _check_mapping(f"{scope}-ch-wrapper", world, eval_template, marker, "output")


def _requeue_abandoned_claim(task, entry, world, *, drop_witness=False):
    claimed = claim_pending_batch(task, 1)
    assert [item.id for item in claimed] == [entry.id]
    updates = {"updated_at": world.now - timedelta(minutes=1)}
    if drop_witness:
        updates["output_metadata"] = {"unrelated": "preserve-me"}
    EvalLogger.objects.filter(id=entry.id).update(**updates)
    assert reap_stale_running(task, older_than_seconds=1, max_attempts=3) == (1, 0)
    entry.refresh_from_db()
    assert entry.status == EvalEntryStatus.PENDING and entry.attempts == 1


def _run_claimed_contract(task, entry, scope, marker, monkeypatch):
    calls = []

    def engine(**kwargs):
        calls.append(kwargs["run_params"])
        # Exercise the production result writer's selection metadata preservation.
        persist_eval_result(
            {
                "error": False,
                "output_bool": True,
                "output_metadata": {"source": "test-engine"},
            }
        )

    monkeypatch.setattr(eval_utils, f"_execute_evaluation_for_{scope}", engine)
    monkeypatch.setattr(
        "tracer.services.eval_tasks.run_entry._reseed_eval_clustering",
        lambda *args: None,
    )
    claimed = claim_pending_batch(task, 1)
    assert [item.id for item in claimed] == [entry.id]
    status = run_entry(claimed[0])
    entry.refresh_from_db()
    if _is_late(marker):
        assert calls == [], "Late data reached the evaluator after queue/retry"
        assert status == entry.status == EvalEntryStatus.SKIPPED
        assert entry.skipped_reason == LATE_KEY and not entry.error
        assert entry.output_bool is None and entry.output_float is None
        assert entry.output_str is None
    else:
        assert calls == [{"answer": "child-value"}]
        assert status == entry.status == EvalEntryStatus.COMPLETED
        assert entry.output_bool is True and not entry.error
        assert not entry.skipped_reason


@pytest.mark.parametrize(
    ("scope", "attempt", "marker"),
    _cases(SCOPES, ("queued", "retried"), MARKERS),
)
def test_queued_and_retried_entry_contract(
    scope, attempt, marker, make_world, custom_eval_config, eval_task, monkeypatch
):
    world = make_world("absent", ch_only=True)
    custom_eval_config.mapping = {"answer": _path(scope, "1", "output")}
    custom_eval_config.save(update_fields=["mapping"])
    eval_task.row_type = RowType.TRACES if scope == "trace" else RowType.SESSIONS
    eval_task.save(update_fields=["row_type"])
    target = world.trace if scope == "trace" else world.session
    assert materialize_pending(eval_task, [str(target.id)]) == 1
    entry = EvalLogger.objects.get(eval_task_id=str(eval_task.id))
    if attempt == "retried":
        _requeue_abandoned_claim(eval_task, entry, world)
    # Current marker arrives AFTER materialization, before worker claim/reclaim.
    _replace_ch_marker(world, marker)
    _run_claimed_contract(eval_task, entry, scope, marker, monkeypatch)
    assert _resolve(
        f"{scope}-ch-wrapper",
        world,
        custom_eval_config.eval_template,
        _path(scope, world.sibling_index, "output"),
    ) == {"answer": "sibling-value"}


@pytest.mark.parametrize(
    ("binding", "run_kind", "attempt", "marker"),
    _cases(
        ("explicit", "unique-key"),
        ("historical", "continuous"),
        ("queued", "retried"),
        MARKERS,
    ),
)
def test_materialized_filter_witness_reentry_contract(
    binding,
    run_kind,
    attempt,
    marker,
    make_world,
    custom_eval_config,
    eval_task,
    monkeypatch,
):
    world = make_world("absent", ch_only=True)
    path = (
        "filter_spans.0.span_attributes.answer"
        if binding == "explicit"
        else "spans.2.span_attributes.answer"
    )
    custom_eval_config.mapping = {"answer": path}
    custom_eval_config.save(update_fields=["mapping"])
    eval_task.row_type = RowType.TRACES
    eval_task.run_type = (
        RunType.HISTORICAL if run_kind == "historical" else RunType.CONTINUOUS
    )
    eval_task.sampling_rate = 100.0
    eval_task.filters = {
        "filters": [
            {
                "column_id": "answer",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "text",
                    "filter_op": "in",
                    "filter_value": ["child-value"],
                },
            }
        ]
    }
    eval_task.save(update_fields=["row_type", "run_type", "sampling_rate", "filters"])
    EvalTask.objects.filter(id=eval_task.id).update(
        created_at=world.now - timedelta(minutes=1)
    )
    eval_task.refresh_from_db()
    # Real query/classifier selects the child; no handcrafted witness is supplied.
    selected = resolve_desired_rows(eval_task)
    assert set(selected.matched_ids) == {str(world.trace.id)}
    assert len(selected.trace_filter_witnesses) == 1
    witness = selected.trace_filter_witnesses[0]
    assert witness.span_id == world.child.id
    assert witness.project_id == str(world.project.id)
    assert witness.trace_id == str(world.trace.id)
    witness_time = witness.start_time
    if witness_time.tzinfo is None:
        witness_time = witness_time.replace(tzinfo=UTC)
    assert witness_time.astimezone(UTC) == world.child.start_time
    assert witness.filter_ordinal == 0 and witness.column_id == "answer"
    assert witness.col_type == "SPAN_ATTRIBUTE"
    assert (
        materialize_pending(
            eval_task,
            selected.matched_ids,
            trace_filter_witnesses=selected.trace_filter_witnesses,
        )
        == 1
    )
    entry = EvalLogger.objects.get(eval_task_id=str(eval_task.id))
    expected_witness = {
        "filter_ordinal": 0,
        "column_id": "answer",
        "col_type": "SPAN_ATTRIBUTE",
        "project_id": str(world.project.id),
        "trace_id": str(world.trace.id),
        "span_id": world.child.id,
        "start_time": witness.start_time.isoformat(),
    }
    assert entry.output_metadata["_task_selection"]["filter_witnesses"] == [
        expected_witness
    ]
    _replace_ch_marker(world, marker)
    if attempt == "retried":
        _requeue_abandoned_claim(eval_task, entry, world, drop_witness=True)
        assert "_task_selection" not in entry.output_metadata
        # Existing pending entry conflicts on INSERT; the refresh must restore it.
        materialize_pending(
            eval_task,
            selected.matched_ids,
            trace_filter_witnesses=selected.trace_filter_witnesses,
        )
        assert EvalLogger.objects.filter(eval_task_id=str(eval_task.id)).count() == 1
        entry.refresh_from_db()
        assert entry.output_metadata["unrelated"] == "preserve-me"
        assert entry.output_metadata["_task_selection"]["filter_witnesses"] == [
            expected_witness
        ]
    # Prove an unbound numeric mapping would evaluate the wrong, clean sibling.
    assert _resolve(
        "trace-ch-wrapper",
        world,
        custom_eval_config.eval_template,
        "spans.2.span_attributes.answer",
    ) == {"answer": "sibling-value"}
    _run_claimed_contract(eval_task, entry, "trace", marker, monkeypatch)
    assert entry.output_metadata["_task_selection"]["filter_witnesses"] == [
        expected_witness
    ]
    assert _resolve(
        "trace-ch-wrapper", world, custom_eval_config.eval_template, "spans.2.output"
    ) == {"answer": "sibling-value"}


@pytest.mark.parametrize(
    ("backend", "merge_mode", "marker"),
    _cases(("pg", "ch"), ("plain", "override"), MARKERS),
)
def test_session_live_preview_contract(
    backend, merge_mode, marker, make_world, eval_template, monkeypatch
):
    from model_hub.views import separate_evals

    world = make_world(marker, ch_only=backend == "ch")
    calls = []

    def engine(runtime_config, mapping, template, organization, **kwargs):
        assert template.id == eval_template.id
        assert organization.id == world.project.organization_id
        calls.append(dict(mapping))
        return {"mapping": dict(mapping)}

    monkeypatch.setattr(separate_evals, "run_eval_func", engine)
    # Entitlement is outside this mapping caller contract; never stub the mapper.
    monkeypatch.setattr(
        "tfc.ee_gates.turing_oss_gate_for_template", lambda *args, **kwargs: None
    )
    view = separate_evals.EvalPlayGroundAPIView()

    def preview(selector, *, override):
        mapping = {"independent": "literal-clean"}
        if override:
            mapping["answer"] = "override-value"
        raw = APIRequestFactory().post(
            "/add110-preview/",
            {
                "template_id": str(eval_template.id),
                "session_id": str(world.session.id),
                "model": "",
                "config": {},
                "session_context": {},
                "mapping_paths": {"answer": _path("session", selector, "output")},
                "mapping": mapping,
            },
            format="json",
        )
        request = view.initialize_request(raw)
        request.organization = world.project.organization
        request.workspace = world.project.workspace
        with eval_read_source("postgres" if backend == "pg" else "clickhouse"):
            return view.post(request)

    # Exercise the same caller's clean dispatch before and after the candidate.
    clean = preview(world.sibling_index, override=False)
    clean_mapping = {"answer": "sibling-value", "independent": "literal-clean"}
    assert clean.status_code == 200 and calls == [clean_mapping]
    assert clean.data["result"] == {"mapping": clean_mapping}
    calls.clear()
    response = preview("1", override=merge_mode == "override")
    if _is_late(marker):
        assert calls == [], "Preview dispatched a late mapping to the evaluator"
        assert response.status_code == 400
        assert LATE_KEY in json.dumps(response.data), "Do not accept unrelated errors"
    else:
        expected = {
            "answer": "override-value" if merge_mode == "override" else "child-value",
            "independent": "literal-clean",
        }
        assert response.status_code == 200 and calls == [expected]
        assert response.data["result"] == {"mapping": expected}
    calls.clear()
    clean = preview(world.sibling_index, override=False)
    assert clean.status_code == 200 and calls == [clean_mapping]


@pytest.mark.parametrize(("scope", "marker"), _cases(SCOPES, MARKERS))
def test_picker_generated_mapping_contract(scope, marker, make_world, eval_template):
    from tracer.views.observation_span import ObservationSpanView

    world = make_world(marker, ch_only=True)
    view = ObservationSpanView()
    if scope == "trace":
        paths = view._build_trace_attribute_paths(
            str(world.project.id), ["answer"], max_spans=3
        )
    else:
        paths = view._build_session_attribute_paths(
            str(world.project.id), ["answer"], max_traces=1, max_spans=3
        )
    selected_path = _path(scope, "1", "answer")
    assert selected_path in paths
    assert _path(scope, "2", "answer") in paths
    _check_mapping(
        f"{scope}-ch-wrapper",
        world,
        eval_template,
        marker,
        "answer",
        path=selected_path,
    )


def _rollup_rows(scope, *, skipped):
    rows = [
        {
            "id": "clean-result",
            "span_id": "clean",
            "eval_config_id": "config",
            "target_type": scope,
            "status": "completed",
            "output_bool": True,
            "error": False,
            "created_at": "2026-01-01T00:00:00Z",
        }
    ]
    if skipped:
        rows.append(
            {
                "id": "late-result",
                "span_id": "late",
                "eval_config_id": "config",
                "target_type": scope,
                "status": "skipped",
                "output_bool": None,
                "error": False,
                "skipped_reason": LATE_KEY,
                "created_at": "2026-01-01T00:00:01Z",
            }
        )
    return rows


def _rollup(surface, *, skipped):
    rows = _rollup_rows(
        "session" if surface == "session-count" else "trace", skipped=skipped
    )
    if surface == "trace-detail":
        result = build_eval_rollup(
            rows, {"config": {"output_type": "Pass/Fail"}}, "root"
        )
        projection = result["root"]["evals"][0]
        return projection, projection["aggregate"]
    counts = count_mode_cell(rows, "Pass/Fail", [], {})
    assert isinstance(counts, dict)
    return counts, counts


@pytest.mark.parametrize("surface", ("trace-detail", "trace-count", "session-count"))
def test_rollup_exposes_not_assessed_count(surface):
    projection, counts = _rollup(surface, skipped=True)
    if surface != "trace-detail":
        assert counts == {"pass": 1, "fail": 0}
        rows = _rollup_rows(
            "session" if surface == "session-count" else "trace", skipped=True
        )
        projection = build_eval_rollup(
            rows, {"config": {"output_type": "Pass/Fail"}}, "root"
        )["root"]["evals"][0]
    assert "not_assessed_count" in projection
    assert projection["not_assessed_count"] == 1
    assert counts["pass"] == 1 and counts["fail"] == 0


@pytest.mark.parametrize("surface", ("trace-detail", "trace-count", "session-count"))
def test_rollup_completed_control(surface):
    projection, counts = _rollup(surface, skipped=False)
    if surface != "trace-detail":
        assert counts == {"pass": 1, "fail": 0}
        rows = _rollup_rows(
            "session" if surface == "session-count" else "trace", skipped=False
        )
        projection = build_eval_rollup(
            rows, {"config": {"output_type": "Pass/Fail"}}, "root"
        )["root"]["evals"][0]
    # Deliberately RED on base: no default-zero masking of an absent API field.
    assert "not_assessed_count" in projection
    assert projection["not_assessed_count"] == 0
    assert counts["pass"] == 1 and counts["fail"] == 0


@pytest.mark.parametrize("surface", ("trace-detail", "trace-count", "session-count"))
def test_rollup_completed_score_invariant(surface):
    _, counts = _rollup(surface, skipped=False)
    assert counts["pass"] == 1 and counts["fail"] == 0
