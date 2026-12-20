"""Real CH25 integration: no mocked query compiler or membership selector.

Run on the test sidecar protected by conftest's target guard, never a live DB.
"""

import json
import uuid
from contextlib import contextmanager
from datetime import timedelta

import pytest
from django.utils import timezone
from structlog.testing import capture_logs

from tracer.models.eval_sampling import EvalSamplingMember
from tracer.models.eval_task import EvalTask, RunType
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.services.eval_tasks.reconciler import reconcile
from tracer.services.eval_tasks.sampling.policy import unit_hash
from tracer.services.eval_tasks.sampling.query import (
    SamplingQuery,
    sampling_clock,
    stream_query,
)
from tracer.services.eval_tasks.sampling.service import preview_policy, task_policy
from tracer.tests._ch_seed import _get_ch_client, delete_ch_spans, seed_ch_spans

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.fixture(autouse=True)
def immediate_closed_freeze(settings):
    # Most fixtures seed rows and freeze in the same second. The settle margin
    # is exercised explicitly by its own real-ClickHouse test below.
    settings.EVAL_SAMPLING_CLOSED_SETTLE_SECONDS = 0


def make_policy(**overrides):
    now = timezone.now()
    return {
        "version": 1,
        "sampling_unit": "session",
        "mode": "closed",
        "window": {
            "start": (now - timedelta(hours=1)).isoformat(),
            "end": (now - timedelta(minutes=1)).isoformat(),
        },
        "default": {"target_n": 2},
        **overrides,
    }


def seed_contact(
    project, session, attributes, *, traces=2, observation_type="llm", seed=True
):
    spans = []
    for _index in range(traces):
        trace = Trace.objects.create(
            project=project, session=session, name=f"trace-{uuid.uuid4()}"
        )
        root = uuid.uuid4().hex[:16]
        for identity, parent in ((root, None), (uuid.uuid4().hex[:16], root)):
            spans.append(
                ObservationSpan.objects.create(
                    id=identity,
                    project=project,
                    trace=trace,
                    parent_span_id=parent,
                    name="cohort-test",
                    observation_type=observation_type,
                    span_attributes=attributes,
                    start_time=timezone.now() - timedelta(minutes=5),
                )
            )
    if seed:
        seed_ch_spans(spans)
    return spans


def test_twenty_cells_overlap_exact_quotas_late_rows_and_row_filter(
    project, custom_eval_config, ch_seed
):
    sessions = {}
    spans_by_session = {}
    for locale in range(5):
        for category in range(4):
            for unit in range(2 if category == 3 else 3):
                session = TraceSession.objects.create(
                    project=project, name=f"{locale}-{category}-{unit}"
                )
                attributes = {
                    "locale": f"l{locale}",
                    "category": f"c{category}",
                    "positive": category == 3,
                }
                sessions[str(session.id)] = (session, attributes)
                spans_by_session[str(session.id)] = seed_contact(
                    project, session, attributes, seed=False
                )
    seed_ch_spans([span for spans in spans_by_session.values() for span in spans])
    policy = make_policy(
        group_by=[{"key": "locale"}, {"key": "category"}],
        strata=[
            {
                "name": "rare-positive",
                "filters": [{"key": "positive", "op": "in", "values": [True]}],
                "rate": 10,
                "rare_below": 2,
            },
            {"name": "representative-control", "filters": [], "target_n": 2},
        ],
        default={"target_n": 0},
    )
    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        filters={"observation_type": ["llm"]},
        sampling_policy=policy,
        spans_limit=1,
        sampling_rate=1,
    )
    task.evals.add(custom_eval_config)
    preview = preview_policy(task)
    assert len(preview["strata"]) == 20
    assert sum(cell["eligible_units"] for cell in preview["strata"]) == 55
    assert sum(cell["selected_units"] for cell in preview["strata"]) == 40
    assert sum(cell["selected_rows"] for cell in preview["strata"]) == 160
    assert preview["estimated_cost"] is None
    with capture_logs() as logs:
        reconcile(task)
    (line,) = [e for e in logs if e["event"] == "eval_task_continuous_pass"]
    assert (line["candidates"], line["matched"], line["created"]) == (160, 160, 160)
    members = list(EvalSamplingMember.objects.filter(cohort__task=task))
    assert len(members) == 40
    expected = {
        span.id
        for member in members
        for span in spans_by_session[member.unit_id.split(":", 1)[1]]
    }
    entries = list(EvalLogger.objects.filter(eval_task_id=str(task.id)))
    assert {entry.observation_span_id for entry in entries} == expected
    assert len(expected) == 160  # Legacy row limit/rate must not cut contacts.
    for member in members:
        expected_probability = 1 if "rare-positive" in member.stratum else 2 / 3
        assert member.inclusion_probability == pytest.approx(expected_probability)
    member = next(item for item in members if "rare-positive" in item.stratum)
    session, attributes = sessions[member.unit_id.split(":", 1)[1]]
    late = seed_contact(project, session, attributes, traces=1)
    filtered_out = seed_contact(
        project, session, attributes, traces=1, observation_type="embedding"
    )
    newcomer = TraceSession.objects.create(project=project, name="late-new-unit")
    unseen = seed_contact(project, newcomer, attributes, traces=1)
    reconcile(task)
    actual = set(
        EvalLogger.objects.filter(eval_task_id=str(task.id)).values_list(
            "observation_span_id", flat=True
        )
    )
    assert actual == expected | {span.id for span in late}
    assert not actual.intersection(span.id for span in [*filtered_out, *unseen])
    assert EvalSamplingMember.objects.filter(cohort__task=task).count() == 40


@pytest.mark.parametrize(
    "unit,table,column",
    [
        ("session", "trace_session_id_remap", "trace_session_id"),
        ("user", "end_user_id_remap", "end_user_id"),
    ],
)
def test_canonical_old_and_new_ids_are_one_sampling_unit(
    project, ch_seed, unit, table, column
):
    old_a, old_b, new = (uuid.uuid4() for _ in range(3))
    client = _get_ch_client()
    try:
        client.insert(
            table, [[old_a, new], [old_b, new]], column_names=["old_id", "new_id"]
        )
        now = timezone.now()
        seed_ch_spans(
            [
                {
                    "id": uuid.uuid4().hex[:16],
                    "trace_id": str(uuid.uuid4()),
                    "project_id": str(project.id),
                    "org_id": str(project.organization_id),
                    column: value,
                    "name": "remapped",
                    "observation_type": "llm",
                    "start_time": now - timedelta(minutes=5),
                    "created_at": now - timedelta(seconds=1),
                }
                for value in (old_a, old_b, new)
            ],
            client=client,
        )
    finally:
        client.close()
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={},
        sampling_policy=make_policy(sampling_unit=unit, default={"target_n": 1}),
    )
    policy, version = task_policy(task, now=timezone.now())
    members = [
        row
        for block in stream_query(
            *SamplingQuery(task, policy, version, sampling_clock()).members()
        )
        for row in block
    ]
    assert len(members) == 1
    assert members[0][0] == f"{unit}:{min(str(old_a), str(old_b))}"
    assert members[0][2] == 1
    preview = preview_policy(task)
    assert preview["strata"][0]["eligible_units"] == 1
    assert preview["strata"][0]["selected_rows"] == 3


@pytest.mark.parametrize("missing,expected_units", [("exclude", 1), ("row", 3)])
def test_custom_contact_missing_id_policy_is_explicit(
    project, ch_seed, missing, expected_units
):
    seed_contact(project, None, {"contact_id": "custom-contact"}, traces=1)
    seed_contact(project, None, {}, traces=1)
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={},
        sampling_policy=make_policy(
            sampling_unit="attribute",
            unit_attribute={"key": "contact_id"},
            missing_id=missing,
            default={"rate": 100},
        ),
    )
    preview = preview_policy(task)
    assert sum(cell["eligible_units"] for cell in preview["strata"]) == expected_units
    assert sum(cell["selected_rows"] for cell in preview["strata"]) == (
        2 if missing == "exclude" else 4
    )


def test_hash_order_in_clickhouse_matches_portable_reference(project, ch_seed):
    ids = []
    for index in range(8):
        session = TraceSession.objects.create(project=project, name=str(index))
        seed_contact(project, session, {}, traces=1)
        ids.append(f"session:{session.id}")
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={},
        sampling_policy=make_policy(default={"target_n": 3}),
    )
    policy, version = task_policy(task, now=timezone.now())
    selected = [
        row[0]
        for block in stream_query(
            *SamplingQuery(task, policy, version, sampling_clock()).members()
        )
        for row in block
    ]
    assert sorted(selected) == sorted(
        sorted(ids, key=lambda unit: unit_hash(version, unit))[:3]
    )


def test_live_contact_sampling_continues_beyond_preview_window(
    project, custom_eval_config, ch_seed
):
    from unittest.mock import patch

    initial = sampling_clock()
    first_session = TraceSession.objects.create(project=project, name="ongoing-first")
    first = seed_contact(project, first_session, {"vip": True})
    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        sampling_policy={
            "version": 1,
            "sampling_unit": "session",
            "mode": "live",
            "window": {"start": (initial - timedelta(days=1)).isoformat(), "end": None},
            "strata": [
                {
                    "name": "vip",
                    "filters": [{"key": "vip", "op": "in", "values": [True]}],
                    "rate": 100,
                }
            ],
            "default": {"rate": 0},
        },
        filters={},
    )
    task.evals.add(custom_eval_config)
    reconcile(task)
    original_cohort = EvalSamplingMember.objects.get(
        cohort__task=task, selected=True
    ).cohort_id
    assert set(
        EvalLogger.objects.filter(eval_task_id=str(task.id)).values_list(
            "observation_span_id", flat=True
        )
    ) == {span.id for span in first}
    future = sampling_clock() + timedelta(days=40)
    new_session = TraceSession.objects.create(project=project, name="ongoing-future")
    rejected_session = TraceSession.objects.create(
        project=project, name="ongoing-rejected"
    )
    later = []
    expected = {span.id for span in first}
    for session, vip, is_late in [
        (first_session, False, True),
        (new_session, True, False),
        (rejected_session, False, False),
    ]:
        spans = seed_contact(project, session, {"vip": vip}, traces=1, seed=False)
        for span in spans:
            span.created_at = future - timedelta(seconds=1)
            span.updated_at = span.created_at
            if not is_late:
                span.start_time = future - timedelta(minutes=5)
        later.extend(spans)
        if session != rejected_session:
            expected.update(span.id for span in spans)
    seed_ch_spans(later, version_from_created_at=True)
    # The fixture plants future arrival/event timestamps, then advances only
    # the sampler's clock. All discovery/classification/materialization SQL is real.
    with patch(
        "tracer.services.eval_tasks.sampling.service.sampling_clock",
        return_value=future,
    ):
        reconcile(task)
    entries = list(EvalLogger.objects.filter(eval_task_id=str(task.id)))
    assert {entry.observation_span_id for entry in entries} == expected
    assert len(entries) == 8
    assert {
        entry.output_metadata["_task_selection"]["sampling"]["cohort_id"]
        for entry in entries
    } == {str(original_cohort)}
    assert all(
        entry.output_metadata["_task_selection"]["sampling"]["window"]["end"] is None
        for entry in entries
    )
    assert EvalSamplingMember.objects.filter(cohort__task=task).count() == 3


@pytest.mark.parametrize("attribute", ["locale", "has_eval"])
def test_population_filters_use_latest_values_not_stale_versions(
    project, ch_seed, attribute
):
    from unittest.mock import patch

    from tracer.selectors.eval_tasks import row_resolver

    excluded = TraceSession.objects.create(project=project, name="corrected-locale")
    included = TraceSession.objects.create(project=project, name="current-locale")
    old = seed_contact(project, excluded, {attribute: "en"}, traces=1)
    seed_contact(project, included, {attribute: "en"}, traces=1)
    for span in old:
        span.span_attributes = {attribute: "fr"}
        span.updated_at = timezone.now()
    seed_ch_spans(old)
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={
            "filters": [
                {
                    "column_id": attribute,
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "text",
                        "filter_op": "in",
                        "filter_value": ["en"],
                    },
                }
            ]
        },
        sampling_policy=make_policy(default={"target_n": 1}),
    )
    with patch.object(row_resolver, "project_eval_config_ids", return_value=()) as ids:
        preview = preview_policy(task)
    ids.assert_not_called()
    assert sum(cell["eligible_units"] for cell in preview["strata"]) == 1
    assert sum(cell["selected_rows"] for cell in preview["strata"]) == 2
    policy, version = task_policy(task, now=sampling_clock())
    members = [
        row
        for block in stream_query(
            *SamplingQuery(task, policy, version, sampling_clock()).members()
        )
        for row in block
    ]
    assert members[0][0] == f"session:{included.id}"
    assert members[0][2] == 1


@contextmanager
def _retained_span_revisions():
    client = _get_ch_client()
    try:
        client.command("SYSTEM STOP MERGES spans")
        try:
            yield client
        finally:
            client.command("SYSTEM START MERGES spans")
    finally:
        client.close()


def test_closed_watermark_precedes_physical_winner_election(project, ch_seed):
    snapshot = sampling_clock().replace(microsecond=0)
    before = snapshot - timedelta(seconds=1)
    cutoff_ns = int(snapshot.timestamp()) * 1_000_000_000
    old_clock = (before, before, cutoff_ns - 1000)
    event = snapshot - timedelta(minutes=5)
    trace_id = str(uuid.uuid4())
    ids = [uuid.uuid4().hex[:16] for _ in range(3)]
    original, revised = uuid.uuid4(), uuid.uuid4()
    columns = [
        "project_id",
        "trace_id",
        "id",
        "start_time",
        "trace_session_id",
        "created_at",
        "updated_at",
        "_version",
    ]
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={},
        sampling_policy=make_policy(
            default={"rate": 100},
            window={"start": event.isoformat(), "end": before.isoformat()},
        ),
    )
    policy, version = task_policy(task, now=snapshot)

    def rows(at):
        query = SamplingQuery(task, policy, version, at)
        return {(row[0], row[1]) for row in _rows(query.rows())}

    with _retained_span_revisions() as client:
        client.insert(
            "spans",
            [(project.id, trace_id, span, event, original, *old_clock) for span in ids],
            column_names=columns,
        )
        expected = {(span, f"session:{original}") for span in ids}
        assert rows(snapshot) == expected
        # In each pair only one of the three arrival clocks crosses the cutoff.
        # Equality is already too late, including for the nanosecond version.
        clocks = [
            (before, before, cutoff_ns),
            (before, snapshot, cutoff_ns - 1),
            (snapshot, before, cutoff_ns - 1),
        ]
        client.insert(
            "spans",
            [
                (project.id, trace_id, span, event, revised, *clock)
                for span, clock in zip(ids, clocks, strict=True)
            ],
            column_names=columns,
        )
        assert rows(snapshot) == expected
        frozen = _rows(SamplingQuery(task, policy, version, snapshot).members())
        assert [row[0] for row in frozen] == [f"session:{original}"]
        assert rows(snapshot + timedelta(seconds=1)) == {
            (span, f"session:{revised}") for span in ids
        }


def test_closed_annotation_uses_root_role_at_cutoff(project, ch_seed):
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={
            "filters": [
                {
                    "column_id": "has_annotation",
                    "filter_config": {
                        "filter_type": "boolean",
                        "filter_op": "equals",
                        "filter_value": True,
                    },
                }
            ]
        },
        sampling_policy=make_policy(sampling_unit="span", default={"rate": 100}),
    )
    with _retained_span_revisions() as client:
        root, child = seed_contact(project, None, {}, traces=1)
        score_id = uuid.uuid4()
        client.insert(
            "model_hub_score",
            [(score_id, project.id, root.trace_id, uuid.uuid4(), root.created_at)],
            column_names=[
                "id",
                "tracer_project_id",
                "trace_id",
                "label_id",
                "created_at",
            ],
        )
        try:
            cutoff = sampling_clock()
            policy, version = task_policy(task, now=cutoff)

            def matched(at):
                query = SamplingQuery(task, policy, version, at)
                return {row[0] for row in _rows(query.rows())}

            assert matched(cutoff) == {root.id}
            child.parent_span_id = None
            seed_ch_spans([child], client=client)
            # The Score never changed. Only the later snapshot sees two roots.
            assert matched(cutoff) == {root.id}
            assert matched(sampling_clock()) == {root.id, child.id}
        finally:
            client.command(
                "ALTER TABLE model_hub_score DELETE WHERE id = {id:UUID} SETTINGS mutations_sync=2",
                parameters={"id": str(score_id)},
            )


@contextmanager
def _annotation_writer(project):
    client = _get_ch_client()
    label = uuid.uuid4()

    def annotate(*, trace=None, span=None, session=None):
        now = sampling_clock()
        client.insert(
            "model_hub_score",
            [(uuid.uuid4(), project.id, trace, span, session, label, now, now, now)],
            column_names=[
                "id",
                "tracer_project_id",
                "trace_id",
                "observation_span_id",
                "trace_session_id",
                "label_id",
                "created_at",
                "updated_at",
                "_peerdb_synced_at",
            ],
        )

    try:
        yield annotate
    finally:
        client.command(
            "ALTER TABLE model_hub_score DELETE WHERE label_id = {label:UUID} "
            "SETTINGS mutations_sync=2",
            parameters={"label": str(label)},
        )
        client.close()


def _closed_annotated_task(project, config, row_type, *other_filters, **policy):
    task = EvalTask.objects.create(
        project=project,
        row_type=row_type,
        run_type=RunType.CONTINUOUS,
        filters={
            "filters": [
                {
                    "column_id": column,
                    "filter_config": {
                        "filter_type": "boolean",
                        "filter_op": "equals",
                        "filter_value": True,
                    },
                }
                for column in ("has_annotation", *other_filters)
            ]
        },
        sampling_policy=make_policy(**policy),
    )
    task.evals.add(config)
    return task


@pytest.mark.parametrize("changed_role", ["root", "child"])
def test_closed_annotation_admits_only_its_target_and_preserves_terminal_peer(
    project, custom_eval_config, ch_seed, changed_role
):
    from tracer.models.observation_span import EvalEntryStatus

    session = TraceSession.objects.create(project=project, name="selected")
    root, child = seed_contact(project, session, {}, traces=1)
    task = _closed_annotated_task(project, custom_eval_config, "spans")
    entries = EvalLogger.objects.filter(eval_task_id=str(task.id))
    target, peer = (root, child) if changed_role == "root" else (child, root)
    with _annotation_writer(project) as annotate:
        annotate(trace=peer.trace_id, span=peer.id if peer.parent_span_id else None)
        assert reconcile(task).created == 1
        terminal = entries.get(observation_span_id=peer.id)
        entries.filter(pk=terminal.pk).update(
            status=EvalEntryStatus.ERRORED,
            error=True,
            error_message="Input unavailable",
            updated_at=root.start_time,
        )
        EvalTask.objects.filter(pk=task.pk).update(continuous_cursor=sampling_clock())
        annotate(
            trace=target.trace_id, span=target.id if target.parent_span_id else None
        )
        result = reconcile(task)
        assert (result.created, result.requeued) == (1, 0)
        target_entry = entries.get(observation_span_id=target.id)
        assert target_entry.status == EvalEntryStatus.PENDING
        terminal.refresh_from_db()
        assert (terminal.status, terminal.error_message) == (
            EvalEntryStatus.ERRORED,
            "Input unavailable",
        )
        assert EvalSamplingMember.objects.filter(cohort__task=task).count() == 1


def test_newly_annotated_span_requires_a_project_eval(
    project,
    observe_project,
    custom_eval_config,
    ch_seed,
    ch_eval_logger_table,
    settings,
):
    from tracer.models.custom_eval_config import CustomEvalConfig

    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    foreign = CustomEvalConfig.objects.create(
        project=observe_project,
        eval_template=custom_eval_config.eval_template,
    )
    session = TraceSession.objects.create(project=project, name="selected")
    root, child = seed_contact(project, session, {}, traces=1)
    task = _closed_annotated_task(project, custom_eval_config, "spans", "has_eval")
    entries = EvalLogger.objects.filter(eval_task_id=str(task.id))
    with _get_ch_client() as client, _annotation_writer(project) as annotate:

        def add_eval(span, config):
            client.insert(
                "tracer_eval_logger",
                [(uuid.uuid4(), span.trace_id, span.id, config.pk, span.created_at)],
                column_names=[
                    "id",
                    "trace_id",
                    "observation_span_id",
                    "custom_eval_config_id",
                    "created_at",
                ],
            )

        try:
            add_eval(root, custom_eval_config)
            add_eval(child, foreign)
            annotate(trace=root.trace_id)
            assert reconcile(task).created == 1
            assert entries.get().observation_span_id == root.id

            cursor = EvalTask.objects.filter(pk=task.pk)
            cursor.update(continuous_cursor=sampling_clock())
            annotate(trace=child.trace_id, span=child.id)
            assert reconcile(task).created == 0
            assert not entries.filter(observation_span_id=child.id).exists()

            cursor.update(continuous_cursor=sampling_clock())
            add_eval(child, custom_eval_config)
            annotate(trace=child.trace_id, span=child.id)
            assert reconcile(task).created == 1
            assert entries.filter(observation_span_id=child.id).exists()
        finally:
            client.command(
                "ALTER TABLE tracer_eval_logger DELETE WHERE trace_id = {trace:UUID} "
                "SETTINGS mutations_sync=2",
                parameters={"trace": str(root.trace_id)},
            )


@pytest.mark.parametrize("scope", ["session", "trace", "span"])
def test_closed_trace_score_revisits_only_its_trace(
    project, custom_eval_config, ch_seed, scope
):
    from tracer.models.observation_span import EvalEntryStatus

    session = TraceSession.objects.create(project=project, name="selected")
    peer, _, target, child = seed_contact(project, session, {}, traces=2)
    task = _closed_annotated_task(project, custom_eval_config, "traces")
    entries = EvalLogger.objects.filter(eval_task_id=str(task.id))
    with _annotation_writer(project) as annotate:
        annotate(trace=peer.trace_id)
        assert reconcile(task).created == 1
        terminal = entries.get(trace_id=peer.trace_id)
        entries.filter(pk=terminal.pk).update(
            status=EvalEntryStatus.ERRORED,
            error=True,
            error_message="Input unavailable",
            updated_at=peer.start_time,
        )
        EvalTask.objects.filter(pk=task.pk).update(continuous_cursor=sampling_clock())
        if scope == "session":
            annotate(session=session.pk)
        elif scope == "trace":
            annotate(trace=target.trace_id, span=peer.id)
        else:
            annotate(span=child.id)
        result = reconcile(task)
        assert result.requeued == 0
        assert entries.filter(trace_id=target.trace_id).exists() == (scope != "session")
        terminal.refresh_from_db()
        assert (terminal.status, terminal.error_message) == (
            EvalEntryStatus.ERRORED,
            "Input unavailable",
        )


def test_closed_inline_annotation_admits_session_identified_by_root(
    project, custom_eval_config, ch_seed
):
    sessions = [
        TraceSession.objects.create(project=project, name=name)
        for name in ("selected", "newly-annotated")
    ]
    roots = [
        seed_contact(project, session, {"contact": "same"}, traces=1, seed=False)[0]
        for session in sessions
    ]
    child = uuid.uuid4().hex[:16]
    seed_ch_spans(
        [
            *roots,
            {
                "project_id": str(project.id),
                "org_id": str(project.organization_id),
                "trace_id": str(roots[1].trace_id),
                "id": child,
                "parent_span_id": roots[1].id,
                "trace_session_id": None,
                "start_time": roots[1].start_time,
                "created_at": roots[1].created_at,
            },
        ]
    )
    task = _closed_annotated_task(
        project,
        custom_eval_config,
        "sessions",
        sampling_unit="attribute",
        unit_attribute={"key": "contact"},
    )
    entries = EvalLogger.objects.filter(eval_task_id=str(task.id))
    with _annotation_writer(project) as annotate:
        annotate(trace=roots[0].trace_id)
        assert reconcile(task).created == 1
        assert entries.get().trace_session_id == sessions[0].pk
        EvalTask.objects.filter(pk=task.pk).update(continuous_cursor=sampling_clock())
        annotate(span=child)
        assert reconcile(task).created == 1
        assert set(entries.values_list("trace_session_id", flat=True)) == {
            session.pk for session in sessions
        }
        assert EvalSamplingMember.objects.get(cohort__task=task).unit_id == (
            "attribute:same"
        )


def test_closed_span_type_cannot_match_a_different_trace(project, ch_seed):
    event = sampling_clock() - timedelta(minutes=5)
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    root, child, other = (uuid.uuid4().hex[:16] for _ in range(3))
    base = {
        "project_id": str(project.id),
        "org_id": str(project.organization_id),
        "start_time": event,
        "created_at": event,
        "updated_at": event,
        "observation_type": "llm",
    }
    seed_ch_spans(
        [
            {
                **base,
                "trace_id": a,
                "id": root,
                "start_time": event - timedelta(days=1),
            },
            {**base, "trace_id": a, "id": child, "parent_span_id": root},
            {**base, "trace_id": b, "id": other},
            # Reuse both A's out-of-window root ID and its in-window child ID.
            # Neither embedding is eligible, even when both traces are on the page.
            {**base, "trace_id": b, "id": root, "observation_type": "embedding"},
            {
                **base,
                "trace_id": b,
                "id": child,
                "observation_type": "embedding",
                "start_time": event - timedelta(minutes=1),
            },
        ]
    )
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={"observation_type": ["llm"]},
        sampling_policy=make_policy(sampling_unit="trace", default={"rate": 100}),
    )
    snapshot = sampling_clock()
    policy, version = task_policy(task, now=snapshot)
    expected = {(child, f"trace:{a}"), (other, f"trace:{b}")}
    for page in (None, [f"trace:{a}", f"trace:{b}"]):
        query = SamplingQuery(task, policy, version, snapshot)
        rows = _rows(query.rows(unit_ids=page))
        assert {(row[0], row[1]) for row in rows} == expected


def test_closed_span_rows_replay_out_of_hour_tombstone_and_root(project, ch_seed):
    hour = (sampling_clock() - timedelta(hours=2)).replace(
        minute=0, second=0, microsecond=0
    )
    prior_day = hour - timedelta(days=1)
    event = hour + timedelta(minutes=5)
    trace_id = str(uuid.uuid4())
    root, child, sibling, dead, unrelated = (uuid.uuid4().hex[:16] for _ in range(5))
    base = {
        "project_id": str(project.id),
        "org_id": str(project.organization_id),
        "trace_id": trace_id,
        "parent_span_id": root,
        "start_time": event,
        "observation_type": "llm",
        "created_at": event,
        "updated_at": event,
    }
    seed_ch_spans(
        [
            {
                **base,
                "id": root,
                "start_time": prior_day,
                "parent_span_id": None,
                "end_user_id": str(uuid.uuid4()),
            },
            {**base, "id": child},
            {**base, "id": sibling},
            {**base, "id": dead},
            {
                **base,
                "id": dead,
                "deleted": True,
                "start_time": prior_day,
                "created_at": event + timedelta(minutes=1),
            },
            {
                **base,
                "id": unrelated,
                "trace_id": str(uuid.uuid4()),
                "start_time": prior_day,
            },
        ],
        version_from_created_at=True,
    )
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={
            "filters": [
                {
                    "column_id": "user_id",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "is_not_null",
                    },
                }
            ]
        },
        sampling_policy=make_policy(
            sampling_unit="span",
            default={"rate": 100},
            window={
                "start": hour.isoformat(),
                "end": (hour + timedelta(hours=1)).isoformat(),
            },
        ),
    )
    snapshot = sampling_clock()
    policy, version = task_policy(task, now=snapshot)
    query = SamplingQuery(task, policy, version, snapshot)
    # The root is available to a child's row filters, but the unrelated trace
    # isn't replayed and the superseded live version can't witness a match.
    source = query._source()
    dependencies = _rows((source + " SELECT id FROM sampling_source", query.params))
    assert {row[0] for row in dependencies} == {root, child, sibling}
    assert {row[0] for row in _rows(query.rows())} == {child, sibling}
    page = query.rows(unit_ids=[f"span:{child}", f"span:{dead}"])
    assert {row[0] for row in _rows(page)} == {child}
    # The child alone has no end user. Its pending proof needs the same root.
    proof = SamplingQuery(task, policy, version, snapshot).current_rows([child])
    assert {row[0] for row in _rows(proof)} == {child}


@pytest.mark.parametrize(
    "corrected_offset",
    [timedelta(minutes=40), timedelta(days=-1)],
    ids=["same-hour", "previous-partition"],
)
def test_corrected_timestamp_outside_window_does_not_resurrect_old_version(
    project, ch_seed, corrected_offset
):
    hour = (sampling_clock() - timedelta(hours=2)).replace(
        minute=0, second=0, microsecond=0
    )
    bad = TraceSession.objects.create(project=project, name="moved-outside-window")
    good = TraceSession.objects.create(project=project, name="inside-window")
    changed = seed_contact(project, bad, {}, traces=1, seed=False)
    kept = seed_contact(project, good, {}, traces=1, seed=False)
    for span in [*changed, *kept]:
        span.start_time = hour + timedelta(minutes=5)
    seed_ch_spans([*changed, *kept])
    for span in changed:
        span.start_time = hour + corrected_offset
        span.updated_at = timezone.now()
    seed_ch_spans(changed)
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={},
        sampling_policy=make_policy(
            window={
                "start": hour.isoformat(),
                "end": (hour + timedelta(minutes=10)).isoformat(),
            },
            default={"target_n": 1},
        ),
    )
    preview = preview_policy(task)
    assert sum(cell["eligible_units"] for cell in preview["strata"]) == 1
    assert sum(cell["selected_rows"] for cell in preview["strata"]) == 2
    snapshot = sampling_clock()
    policy, version = task_policy(task, now=snapshot)
    rows = _rows(SamplingQuery(task, policy, version, snapshot).rows())
    assert {row[0] for row in rows} == {span.id for span in kept}


@pytest.mark.parametrize("change", ["filter", "unit", "deleted", "previous_partition"])
def test_pending_negative_proof_preserves_unaffected_old_backlog(
    project, custom_eval_config, ch_seed, change
):
    chosen = TraceSession.objects.create(project=project, name="pending-selected")
    unaffected = TraceSession.objects.create(project=project, name="pending-old")
    rows = seed_contact(project, chosen, {"locale": "en"}, traces=1, seed=False)
    rows += seed_contact(project, unaffected, {"locale": "en"}, traces=1, seed=False)
    seed_ch_spans(rows)
    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        filters={
            "filters": [
                {
                    "column_id": "locale",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "text",
                        "filter_op": "in",
                        "filter_value": ["en"],
                    },
                }
            ]
        },
        sampling_policy=make_policy(default={"rate": 100}),
    )
    task.evals.add(custom_eval_config)
    reconcile(task)
    assert EvalLogger.objects.filter(eval_task_id=str(task.id)).count() == 4
    floor = sampling_clock()
    EvalTask.objects.filter(pk=task.pk).update(continuous_cursor=floor)
    changed = rows[0]
    if change == "filter":
        changed.span_attributes = {"locale": "fr"}
    elif change == "unit":
        other = TraceSession.objects.create(
            project=project, name="not-in-frozen-cohort"
        )
        changed.trace_session_id = other.id
    elif change == "previous_partition":
        changed.start_time -= timedelta(days=1)
    else:
        changed.deleted = True
    changed.updated_at = timezone.now()
    seed_ch_spans([changed])
    result = reconcile(task)
    assert result.dropped == 1
    remaining = set(
        EvalLogger.objects.filter(eval_task_id=str(task.id)).values_list(
            "observation_span_id", flat=True
        )
    )
    assert remaining == {span.id for span in rows[1:]}
    assert EvalLogger.all_objects.get(
        eval_task_id=str(task.id), observation_span_id=changed.id
    ).deleted


@pytest.mark.parametrize("rate", [7, 14, 28])
def test_closed_percent_quotas_are_exact_on_integer_boundaries(project, ch_seed, rate):
    now = timezone.now()
    seed_ch_spans(
        [
            {
                "id": uuid.uuid4().hex[:16],
                "trace_id": str(uuid.uuid4()),
                "project_id": str(project.id),
                "org_id": str(project.organization_id),
                "trace_session_id": uuid.uuid4(),
                "name": "rate-boundary",
                "observation_type": "llm",
                "start_time": now - timedelta(minutes=5),
                "created_at": now - timedelta(minutes=1),
            }
            for _ in range(100)
        ]
    )
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={},
        sampling_policy=make_policy(default={"rate": rate}),
    )
    preview = preview_policy(task)
    assert sum(cell["selected_units"] for cell in preview["strata"]) == rate
    policy, version = task_policy(task, now=sampling_clock())
    members = [
        row
        for block in stream_query(
            *SamplingQuery(task, policy, version, sampling_clock()).members()
        )
        for row in block
    ]
    assert len(members) == rate
    assert {row[2] for row in members} == {rate / 100}


def test_pending_move_between_selected_units_refreshes_actual_probability(
    project, custom_eval_config, ch_seed
):
    groups = {}
    for index, locale in enumerate(("en", "en", "fr")):
        session = TraceSession.objects.create(
            project=project, name=f"probability-{index}"
        )
        groups[str(session.id)] = seed_contact(
            project, session, {"locale": locale}, traces=1, seed=False
        )
    seed_ch_spans([span for spans in groups.values() for span in spans])
    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        filters={},
        sampling_policy=make_policy(
            group_by=[{"key": "locale"}], default={"target_n": 1}
        ),
    )
    task.evals.add(custom_eval_config)
    reconcile(task)
    members = list(EvalSamplingMember.objects.filter(cohort__task=task, selected=True))
    source = next(member for member in members if member.inclusion_probability == 0.5)
    target = next(member for member in members if member.inclusion_probability == 1)
    moving = groups[source.unit_id.split(":", 1)[1]]
    EvalTask.objects.filter(pk=task.pk).update(continuous_cursor=sampling_clock())
    for span in moving:
        span.trace_session_id = target.unit_id.split(":", 1)[1]
        span.updated_at = timezone.now()
    seed_ch_spans(moving)
    reconcile(task)
    entries = EvalLogger.objects.filter(
        eval_task_id=str(task.id), observation_span_id__in=[span.id for span in moving]
    )
    assert entries.count() == 2
    for entry in entries:
        metadata = entry.output_metadata["_task_selection"]["sampling"]
        assert metadata["sampling_unit_id"] == target.unit_id
        assert metadata["stratum"] == target.stratum
        assert metadata["inclusion_probability"] == 1


def test_pending_trace_refreshes_filter_witness_when_only_children_change(
    project, custom_eval_config, ch_seed
):
    trace = Trace.objects.create(project=project, name="pending-trace-witness")
    timestamp = timezone.now() - timedelta(minutes=5)
    root = ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=project,
        trace=trace,
        name="root",
        observation_type="llm",
        start_time=timestamp,
    )
    first = ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=project,
        trace=trace,
        parent_span_id=root.id,
        name="first",
        observation_type="llm",
        start_time=timestamp + timedelta(seconds=1),
        span_attributes={"locale": "en"},
    )
    second = ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=project,
        trace=trace,
        parent_span_id=root.id,
        name="second",
        observation_type="llm",
        start_time=timestamp + timedelta(seconds=2),
        span_attributes={"locale": "fr"},
    )
    seed_ch_spans([root, first, second])
    task = EvalTask.objects.create(
        project=project,
        row_type="traces",
        run_type=RunType.CONTINUOUS,
        filters={
            "filters": [
                {
                    "column_id": "locale",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "text",
                        "filter_op": "in",
                        "filter_value": ["en"],
                    },
                }
            ]
        },
        sampling_policy=make_policy(sampling_unit="trace", default={"rate": 100}),
    )
    task.evals.add(custom_eval_config)
    reconcile(task)
    entry = EvalLogger.objects.get(eval_task_id=str(task.id))
    sampling = entry.output_metadata["_task_selection"]["sampling"]
    assert (
        entry.output_metadata["_task_selection"]["filter_witnesses"][0]["span_id"]
        == first.id
    )
    EvalTask.objects.filter(pk=task.pk).update(continuous_cursor=sampling_clock())
    first.span_attributes = {"locale": "fr"}
    second.span_attributes = {"locale": "en"}
    first.updated_at = second.updated_at = timezone.now()
    seed_ch_spans([first, second])
    reconcile(task)
    entry.refresh_from_db()
    assert entry.output_metadata["_task_selection"]["sampling"] == sampling
    assert (
        entry.output_metadata["_task_selection"]["filter_witnesses"][0]["span_id"]
        == second.id
    )


@pytest.mark.parametrize("unit", ["session", "user", "attribute"])
@pytest.mark.parametrize("reverse", [False, True])
def test_live_cross_day_first_admission_uses_snapshot_priority_and_earliest_group(
    project, custom_eval_config, ch_seed, monkeypatch, unit, reverse
):
    import json

    from tracer.services.eval_tasks.sampling.query import live_scan_windows

    now = sampling_clock()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    ordinary_at = midnight - timedelta(days=2) + timedelta(hours=12)
    rare_at = midnight - timedelta(days=1) + timedelta(hours=2)
    session = TraceSession.objects.create(project=project, name="cross-midnight")
    other = TraceSession.objects.create(project=project, name="unselected-control")
    user_id, other_user = uuid.uuid4(), uuid.uuid4()
    ordinary = seed_contact(
        project,
        session,
        {"positive": False, "locale": "ordinary", "contact_id": "one-contact"},
        traces=1,
        seed=False,
    )
    rare = seed_contact(
        project,
        session,
        {"positive": True, "locale": "z-earliest", "contact_id": "one-contact"},
        traces=1,
        seed=False,
    )
    later = seed_contact(
        project,
        session,
        {"positive": True, "locale": "a-later", "contact_id": "one-contact"},
        traces=1,
        seed=False,
    )
    control = seed_contact(
        project,
        other,
        {"positive": False, "locale": "control", "contact_id": "other-contact"},
        traces=1,
        seed=False,
    )
    for spans, event_at in (
        (ordinary, ordinary_at),
        (rare, rare_at),
        (later, rare_at + timedelta(hours=1)),
        (control, rare_at),
    ):
        for span in spans:
            span.start_time = event_at
            span.end_user_id = user_id if spans is not control else other_user
    seed_ch_spans([*ordinary, *rare, *later, *control])
    policy = {
        "version": 1,
        "mode": "live",
        "sampling_unit": unit,
        "window": {
            "start": (ordinary_at - timedelta(hours=1)).isoformat(),
            "end": None,
        },
        "strata": [
            {
                "name": "rare-positive",
                "filters": [{"key": "positive", "op": "in", "values": [True]}],
                "rate": 100,
            }
        ],
        "group_by": [{"key": "locale"}],
        "default": {"rate": 0},
    }
    if unit == "attribute":
        policy["unit_attribute"] = {"key": "contact_id"}
    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        sampling_policy=policy,
        filters={},
    )
    task.evals.add(custom_eval_config)
    if reverse:
        monkeypatch.setattr(
            "tracer.services.eval_tasks.sampling.service.live_scan_windows",
            lambda *args: iter(reversed(list(live_scan_windows(*args)))),
        )
    reconcile(task)
    entries = list(EvalLogger.objects.filter(eval_task_id=str(task.id)))
    assert {entry.observation_span_id for entry in entries} == {
        span.id for span in [*ordinary, *rare, *later]
    }
    members = list(EvalSamplingMember.objects.filter(cohort__task=task))
    assert len(members) == 2
    chosen = next(member for member in members if member.selected)
    assert chosen.inclusion_probability == 1
    name, groups = json.loads(chosen.stratum)
    assert name == "rare-positive"
    assert json.loads(groups[0]) == [1, "z-earliest"]
    assert {
        entry.output_metadata["_task_selection"]["sampling"]["stratum"]
        for entry in entries
    } == {chosen.stratum}
    assert (
        next(member for member in members if not member.selected).inclusion_probability
        == 0
    )


def _rows(sql_params, **settings):
    return [
        row
        for block in stream_query(*sql_params, settings=settings or None)
        for row in block
    ]


def _read_rows(client, comment):
    client.command("SYSTEM FLUSH LOGS")
    found = client.query(
        "SELECT read_rows FROM system.query_log WHERE type = 'QueryFinish'"
        " AND log_comment = {comment:String} AND event_date >= yesterday()",
        parameters={"comment": comment},
    ).result_rows
    assert len(found) == 1, found
    return found[0][0]


def test_min_max_census_and_shortage_compile_to_exact_clickhouse_quotas(
    project, ch_seed
):
    from tracer.services.eval_tasks.sampling.policy import target_size

    cells = {"floor": 5, "cap": 6, "census": 2, "shortage": 3, "control": 4}
    for cell, units in cells.items():
        for index in range(units):
            session = TraceSession.objects.create(
                project=project, name=f"{cell}-{index}"
            )
            seed_contact(project, session, {"cell": cell}, traces=1)
    rules = {
        "floor": {"rate": 10, "min_n": 3},
        "cap": {"rate": 100, "max_n": 2},
        "census": {"rate": 10, "rare_below": 2, "max_n": 1},
        "shortage": {"target_n": 10, "min_n": 8},
    }
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={},
        sampling_policy=make_policy(
            strata=[
                {
                    "name": name,
                    "filters": [{"key": "cell", "op": "in", "values": [name]}],
                    **rule,
                }
                for name, rule in rules.items()
            ],
            default={"rate": 50, "min_n": 1, "max_n": 1},
        ),
    )
    expected = {name: target_size(rule, cells[name]) for name, rule in rules.items()}
    expected["default"] = target_size({"rate": 50, "min_n": 1, "max_n": 1}, 4)
    # Floors, caps, census-under-cap and shortage, as the portable reference.
    assert expected == {"floor": 3, "cap": 2, "census": 1, "shortage": 3, "default": 1}
    preview = preview_policy(task)
    by_name = {json.loads(cell["stratum"])[0]: cell for cell in preview["strata"]}
    assert {name: cell["selected_units"] for name, cell in by_name.items()} == expected
    assert {name: cell["eligible_units"] for name, cell in by_name.items()} == {
        **{name: cells[name] for name in rules},
        "default": cells["control"],
    }
    policy, version = task_policy(task, now=timezone.now())
    members = _rows(SamplingQuery(task, policy, version, sampling_clock()).members())
    counts = {}
    for _unit, stratum, probability, population in members:
        name = json.loads(stratum)[0]
        counts[name] = counts.get(name, 0) + 1
        size = cells["control" if name == "default" else name]
        assert population == size
        assert probability == pytest.approx(expected[name] / size)
    assert counts == expected


@pytest.mark.parametrize("row_type", ["traces", "sessions"])
def test_remapped_session_expands_every_alias_row_for_trace_and_session_rows(
    project, custom_eval_config, ch_seed, row_type
):
    old_a, old_b, new = (uuid.uuid4() for _ in range(3))
    sessions = {
        value: TraceSession.objects.create(id=value, project=project, name=str(value))
        for value in (old_a, old_b, new)
    }
    client = _get_ch_client()
    try:
        client.insert(
            "trace_session_id_remap",
            [[old_a, new], [old_b, new]],
            column_names=["old_id", "new_id"],
        )
    finally:
        client.close()
    spans = []
    for value in (old_a, old_b, new):
        spans += seed_contact(project, sessions[value], {"group": "remapped"}, traces=1)
    other = TraceSession.objects.create(project=project, name="not-remapped")
    spans_other = seed_contact(project, other, {"group": "other"}, traces=1)
    task = EvalTask.objects.create(
        project=project,
        row_type=row_type,
        run_type=RunType.CONTINUOUS,
        filters={},
        sampling_policy=make_policy(
            strata=[
                {
                    "name": "remapped",
                    "filters": [{"key": "group", "op": "in", "values": ["remapped"]}],
                    "target_n": 1,
                }
            ],
            default={"target_n": 0},
        ),
    )
    task.evals.add(custom_eval_config)
    survivor_id = min(str(old_a), str(old_b))
    now = sampling_clock()
    policy, version = task_policy(task, now=now)
    query = SamplingQuery(task, policy, version, now)
    source = query._source()
    # Prove all three physical alias roots reach the resolved relation, not
    # merely that one session aggregate happens to survive reconciliation.
    roots = _rows(
        (
            source
            + " SELECT trace_id, toString(trace_session_id) FROM sampling_source WHERE parent_span_id = ''",
            query.params,
        )
    )
    assert {
        trace_id for trace_id, session_id in roots if session_id == survivor_id
    } == {str(span.trace_id) for span in spans}
    assert len([row for row in roots if row[1] == survivor_id]) == 3
    assert {
        trace_id for trace_id, session_id in roots if session_id == str(other.id)
    } == {str(span.trace_id) for span in spans_other}
    reconcile(task)
    survivor = f"session:{survivor_id}"
    members = list(EvalSamplingMember.objects.filter(cohort__task=task))
    assert [member.unit_id for member in members] == [survivor]
    entries = list(EvalLogger.objects.filter(eval_task_id=str(task.id)))
    if row_type == "traces":
        assert {str(entry.trace_id) for entry in entries} == {
            str(span.trace_id) for span in spans
        }
        assert not {str(entry.trace_id) for entry in entries} & {
            str(span.trace_id) for span in spans_other
        }
    else:
        # Every alias canonicalizes to one session row.
        assert [str(entry.trace_session_id) for entry in entries] == [
            survivor.split(":", 1)[1]
        ]
    assert {
        entry.output_metadata["_task_selection"]["sampling"]["sampling_unit_id"]
        for entry in entries
    } == {survivor}
    assert all(
        entry.output_metadata["_task_selection"]["sampling"]["inclusion_probability"]
        == 1
        for entry in entries
    )


def test_closed_expansion_reads_only_its_member_page_with_identical_rows(
    project, ch_seed
):
    client = _get_ch_client()
    client.command("SYSTEM STOP MERGES spans")

    def add_contacts(first, count):
        # One part per contact, so a member page can skip every other contact.
        for index in range(first, first + count):
            session = TraceSession.objects.create(project=project, name=f"page-{index}")
            seed_contact(project, session, {"locale": "en"}, traces=2)

    def measure(task, policy, version, batch, label):
        now = sampling_clock()
        tag = f"{label}-{uuid.uuid4().hex}"
        full = _rows(
            SamplingQuery(task, policy, version, now).rows(),
            log_comment=f"sampling-full-{tag}",
        )
        page = _rows(
            SamplingQuery(task, policy, version, now).rows(unit_ids=batch),
            log_comment=f"sampling-page-{tag}",
        )
        return (
            full,
            page,
            _read_rows(client, f"sampling-full-{tag}"),
            _read_rows(client, f"sampling-page-{tag}"),
        )

    try:
        add_contacts(0, 12)
        task = EvalTask(
            project=project,
            row_type="spans",
            filters={},
            sampling_policy=make_policy(default={"target_n": 1}),
        )
        now = sampling_clock()
        policy, version = task_policy(task, now=now)
        batch = [
            row[0] for row in _rows(SamplingQuery(task, policy, version, now).members())
        ]
        assert len(batch) == 1
        full, page, full_read, page_read = measure(task, policy, version, batch, "a")
        expected = {(row[0], row[1]) for row in full if row[1] in batch}
        assert {(row[0], row[1]) for row in page} == expected
        assert len(page) == len(expected) == 4  # two traces of two spans
        assert len(full) == 48
        # 24 more contacts that are not on this member page.
        add_contacts(12, 24)
        full_more, page_more, full_read_more, page_read_more = measure(
            task, policy, version, batch, "b"
        )
        assert len(full_more) == 144
        assert {(row[0], row[1]) for row in page_more} == expected
        full_growth = full_read_more - full_read
        page_growth = page_read_more - page_read
        # The full-window form scans every new span at least once; the member
        # page skips their parts by its pushed-down unit IDs (bloom-filter
        # false positives may add a few rows, never a scan of the window).
        measured = (full_read, page_read, full_read_more, page_read_more)
        assert full_growth >= 96, measured
        assert page_growth * 8 <= full_growth, measured
        assert page_read_more * 2 < full_read_more, measured
    finally:
        client.command("SYSTEM START MERGES spans")
        client.close()


def _read_stats(client, comment):
    client.command("SYSTEM FLUSH LOGS")
    found = client.query(
        "SELECT read_rows, read_bytes FROM system.query_log WHERE type = 'QueryFinish'"
        " AND log_comment = {comment:String} AND event_date >= yesterday()",
        parameters={"comment": comment},
    ).result_rows
    assert len(found) == 1, found
    return found[0]


def test_remap_lookup_reads_touched_ids_without_another_latest_state_replay(
    project, ch_seed
):
    """ClickHouse inlines a CTE at every reference. The remap maps discover the
    ids they expand from a physical scan of the same immutable scope, so a
    statement replays the latest state once per ``sampling_source`` reference
    (eligibility and projection for this task), never once more per map."""
    payload = "p" * 8192
    spans = []
    for index in range(6):
        session = TraceSession.objects.create(project=project, name=f"bytes-{index}")
        spans += seed_contact(
            project,
            session,
            {"locale": f"l{index % 2}", "payload": payload},
            traces=1,
            seed=False,
        )
    seed_ch_spans(spans)
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={},
        sampling_policy=make_policy(
            group_by=[{"key": "locale"}], default={"rate": 100}
        ),
    )
    policy, version = task_policy(task, now=timezone.now())
    tag = f"sampling-replays-{uuid.uuid4().hex}"
    cells = _rows(
        SamplingQuery(task, policy, version, sampling_clock()).preview(),
        log_comment=tag,
    )
    assert sum(cell[1] for cell in cells) == 6  # eligible units
    assert sum(cell[6] for cell in cells) == len(spans) == 12  # selected rows
    client = _get_ch_client()
    try:
        _read_rows_value, read_bytes = _read_stats(client, tag)
    finally:
        client.close()
    # Every latest-state replay reads the attribute map with the payload of
    # every span (uncompressed bytes); id-only remap scans never read it.
    one_replay = len(spans) * len(payload)
    measured = (read_bytes, one_replay)
    assert read_bytes >= one_replay, measured
    assert read_bytes < 3 * one_replay, measured


def _live_task(project, start, **overrides):
    return EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        filters={},
        sampling_policy={
            "version": 1,
            "sampling_unit": "session",
            "mode": "live",
            "window": {"start": start.isoformat(), "end": None},
            "default": {"rate": 100},
            **overrides,
        },
    )


def test_live_first_admission_proof_never_reads_outside_its_eligibility_hours(
    project, custom_eval_config, ch_seed
):
    history = timezone.now() - timedelta(days=40)
    session = TraceSession.objects.create(project=project, name="long-history")
    old_trace = str(uuid.uuid4())
    old_rows = [
        {
            "id": uuid.uuid4().hex[:16],
            "trace_id": old_trace,
            "project_id": str(project.id),
            "org_id": str(project.organization_id),
            "trace_session_id": session.id,
            "name": "old-history",
            "observation_type": "llm",
            "start_time": history,
            "created_at": history,
        }
        for _ in range(3000)
    ]
    seed_ch_spans(old_rows)
    recent = seed_contact(project, session, {}, traces=1)
    # The snapshot follows every arrival: the proof sees the recent rows and
    # must still skip the old history by its event hours alone.
    now = sampling_clock()
    task = _live_task(project, now - timedelta(days=1))
    policy, version = task_policy(task, now=now)
    tag = uuid.uuid4().hex
    decisions = _rows(
        SamplingQuery(task, policy, version, now).live_member_decisions(
            [f"session:{session.id}"]
        ),
        log_comment=f"sampling-proof-{tag}",
    )
    assert decisions == [(f"session:{session.id}", '["default",[]]', 1.0, True)]
    client = _get_ch_client()
    try:
        read = _read_rows(client, f"sampling-proof-{tag}")
    finally:
        client.close()
    # 3000 same-contact spans 40 days before the policy start live in another
    # day partition; the bounded proof never reads them.
    assert read < len(old_rows), read
    assert len(recent) == 2  # one trace of two spans inside the eligibility hours


@pytest.mark.parametrize("bound", ["rows", "days"])
def test_live_first_admission_bound_fails_explicitly_without_partial_decisions(
    project, custom_eval_config, ch_seed, settings, bound
):
    from tracer.services.eval_tasks.sampling.errors import SamplingProofBoundExceeded

    now = sampling_clock()
    session = TraceSession.objects.create(project=project, name="bounded-proof")
    seed_contact(project, session, {}, traces=2)
    task = _live_task(project, now - timedelta(days=3))
    task.evals.add(custom_eval_config)
    if bound == "rows":
        settings.EVAL_SAMPLING_LIVE_PROOF_MAX_ROWS = 1
    else:
        settings.EVAL_SAMPLING_LIVE_PROOF_MAX_DAYS = 1
    with pytest.raises(SamplingProofBoundExceeded) as raised:
        reconcile(task)
    assert "no partial decision" in str(raised.value)
    assert not EvalSamplingMember.objects.filter(cohort__task=task).exists()
    assert not EvalLogger.objects.filter(eval_task_id=str(task.id)).exists()
    task.refresh_from_db()
    assert task.continuous_cursor is None
    assert task.sampling_cohorts.get().lease_token is None


@pytest.mark.parametrize("kind", ["unit", "group"])
def test_oversized_identity_fails_with_an_explicit_named_cause(
    project, ch_seed, auth_client, kind
):
    from django.core.cache import cache

    from tracer.services.eval_tasks.sampling.errors import SamplingValueTooLarge

    cache.clear()
    long_value = "x" * 3000
    attributes = (
        {"contact_id": long_value, "locale": "en"}
        if kind == "unit"
        else {"contact_id": "ok", "locale": long_value}
    )
    seed_contact(project, None, attributes, traces=1)
    seed_contact(project, None, {"contact_id": "fine", "locale": "fr"}, traces=1)
    policy = make_policy(
        sampling_unit="attribute",
        unit_attribute={"key": "contact_id"},
        group_by=[{"key": "locale"}],
        default={"rate": 100},
    )
    task = EvalTask(
        project=project, row_type="spans", filters={}, sampling_policy=policy
    )
    with pytest.raises(SamplingValueTooLarge) as raised:
        preview_policy(task)
    named = "'contact_id'" if kind == "unit" else "'locale'"
    assert named in str(raised.value)
    assert long_value not in str(raised.value)
    response = auth_client.post(
        "/tracer/eval-task/sampling_preview/",
        {"project": str(project.id), "sampling_policy": policy},
        format="json",
    )
    assert response.status_code == 400
    assert named in response.content.decode()


def test_closed_freeze_settle_margin_excludes_unsettled_arrivals(
    project, custom_eval_config, ch_seed, settings
):
    settings.EVAL_SAMPLING_CLOSED_SETTLE_SECONDS = 600
    now = sampling_clock()
    settled = TraceSession.objects.create(project=project, name="settled")
    unsettled = TraceSession.objects.create(project=project, name="unsettled")
    spans = {}
    for session, arrived in (
        (settled, now - timedelta(minutes=20)),
        (unsettled, now - timedelta(minutes=2)),
    ):
        rows = seed_contact(project, session, {}, traces=1, seed=False)
        for span in rows:
            span.start_time = now - timedelta(minutes=40)
            span.created_at = span.updated_at = arrived
        seed_ch_spans(rows, version_from_created_at=True)
        spans[session.id] = rows
    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        filters={},
        sampling_policy=make_policy(
            window={
                "start": (now - timedelta(hours=1)).isoformat(),
                "end": (now - timedelta(minutes=30)).isoformat(),
            },
            default={"rate": 100},
        ),
    )
    task.evals.add(custom_eval_config)
    reconcile(task)
    cohort = task.sampling_cohorts.get()
    assert now - timedelta(minutes=11) < cohort.frozen_at < now - timedelta(minutes=9)
    assert list(
        EvalSamplingMember.objects.filter(cohort=cohort).values_list(
            "unit_id", flat=True
        )
    ) == [f"session:{settled.id}"]
    assert set(
        EvalLogger.objects.filter(eval_task_id=str(task.id)).values_list(
            "observation_span_id", flat=True
        )
    ) == {span.id for span in spans[settled.id]}


def test_identity_merge_after_freeze_is_a_new_unit_and_never_rewrites_decisions(
    project, custom_eval_config, ch_seed
):
    first = uuid.UUID("f" + str(uuid.uuid4())[1:])
    target = uuid.uuid4()
    later = uuid.UUID("0" + str(uuid.uuid4())[1:])
    for value in (first, target):
        TraceSession.objects.create(id=value, project=project, name=str(value))
    client = _get_ch_client()
    try:
        client.insert(
            "trace_session_id_remap",
            [[first, target]],
            column_names=["old_id", "new_id"],
        )
    finally:
        client.close()
    rows = seed_contact(
        project, TraceSession.objects.get(id=first), {}, traces=1
    ) + seed_contact(project, TraceSession.objects.get(id=target), {}, traces=1)
    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        filters={},
        sampling_policy=make_policy(default={"target_n": 1}),
    )
    task.evals.add(custom_eval_config)
    reconcile(task)
    member = EvalSamplingMember.objects.get(cohort__task=task)
    assert member.unit_id == f"session:{first}"
    assert EvalLogger.objects.filter(eval_task_id=str(task.id)).count() == 4
    # A later merge makes an older alias canonical for the same contact.
    client = _get_ch_client()
    try:
        client.insert(
            "trace_session_id_remap",
            [[later, target]],
            column_names=["old_id", "new_id"],
        )
    finally:
        client.close()
    EvalTask.objects.filter(pk=task.pk).update(continuous_cursor=sampling_clock())
    late = seed_contact(project, TraceSession.objects.get(id=target), {}, traces=1)
    reconcile(task)
    member.refresh_from_db()
    # Documented semantics: the decision keeps its decision-time identity; the
    # merged identity is a unit first seen after the freeze, so its pending
    # work is dropped and its late rows are not admitted.
    assert member.unit_id == f"session:{first}" and member.selected
    assert EvalSamplingMember.objects.filter(cohort__task=task).count() == 1
    assert not EvalLogger.objects.filter(eval_task_id=str(task.id)).exists()
    archived = EvalLogger.all_objects.filter(eval_task_id=str(task.id))
    assert {entry.observation_span_id for entry in archived} == {
        span.id for span in rows
    }
    assert all(entry.deleted for entry in archived)
    assert not archived.filter(
        observation_span_id__in=[span.id for span in late]
    ).exists()


def test_preview_and_execution_ignore_a_hidden_task_date_range(
    project, custom_eval_config, ch_seed, auth_client
):
    from django.core.cache import cache

    cache.clear()
    early = TraceSession.objects.create(project=project, name="early-in-window")
    late = TraceSession.objects.create(project=project, name="late-in-window")
    now = sampling_clock()
    for session, offset in ((early, 50), (late, 10)):
        rows = seed_contact(project, session, {}, traces=1, seed=False)
        for span in rows:
            span.start_time = now - timedelta(minutes=offset)
        seed_ch_spans(rows)
    policy = make_policy(default={"rate": 100})
    hidden = {
        "date_range": [
            (now - timedelta(minutes=20)).isoformat(),
            (now - timedelta(minutes=5)).isoformat(),
        ],
        "date_preset": "custom",
    }
    response = auth_client.post(
        "/tracer/eval-task/sampling_preview/",
        {"project": str(project.id), "sampling_policy": policy, "filters": hidden},
        format="json",
    )
    assert response.status_code == 200, response.content
    previewed = response.json()["result"]["strata"]
    assert sum(cell["eligible_units"] for cell in previewed) == 2
    created = auth_client.post(
        "/tracer/eval-task/",
        {
            "project": str(project.id),
            "name": "historical policy",
            "run_type": "historical",
            "sampling_rate": 100,
            "sampling_policy": policy,
            "evals": [str(custom_eval_config.id)],
            "filters": {"project_id": str(project.id), **hidden},
        },
        format="json",
    )
    assert created.status_code == 200, created.data
    task = EvalTask.objects.get(pk=created.data["result"]["id"])
    assert "date_range" not in task.filters
    reconcile(task)
    assert set(
        EvalSamplingMember.objects.filter(cohort__task=task).values_list(
            "unit_id", flat=True
        )
    ) == {f"session:{early.id}", f"session:{late.id}"}


@pytest.mark.parametrize("start", [0, 87.5])
def test_coordinated_prn_sql_matches_reference_nests_and_persists(
    project, custom_eval_config, ch_seed, start
):
    """Y1: ClickHouse's coordinated selection equals the portable PRN reference.

    Closed bottom-k and live Bernoulli (two rules; at start 87.5% the 25%
    interval wraps past the top of the hash circle) agree unit for unit with
    ``prn_order_key``/``prn_selects``; quotas nest; a reconcile persists the
    shared seed and marks every result as coordinated.
    """
    from tracer.models.eval_sampling import EvalSamplingCohort
    from tracer.services.eval_tasks.sampling.policy import prn_order_key, prn_selects

    units, spans, gold = [], [], set()
    for index in range(40):
        session = TraceSession.objects.create(project=project, name=f"prn-{index}")
        tier = "gold" if index % 4 == 0 else "std"
        spans += seed_contact(project, session, {"tier": tier}, traces=1, seed=False)
        units.append(f"session:{session.id}")
        if tier == "gold":
            gold.add(units[-1])
    seed_ch_spans(spans)
    coordination = {"coordination": "project"}
    if start:
        coordination["prn_start"] = start
    seed = f"prn-sha256-v1:{project.id}:"
    reference = sorted(units, key=lambda unit: (prn_order_key(seed, unit, start), unit))

    def closed_members(target):
        task = EvalTask(
            project=project,
            row_type="spans",
            filters={},
            sampling_policy=make_policy(default={"target_n": target}, **coordination),
        )
        policy, version = task_policy(task, now=timezone.now())
        statement = SamplingQuery(task, policy, version, sampling_clock()).members()
        rows = [row for block in stream_query(*statement) for row in block]
        assert {row[2] for row in rows} == {target / 40}  # p = k / N
        return version, {row[0] for row in rows}

    small_version, small = closed_members(5)
    large_version, large = closed_members(12)
    assert small_version != large_version  # each edit is its own cohort ...
    assert small == set(reference[:5])  # ... drawn from the same numbers
    assert large == set(reference[:12])
    assert small < large

    now = sampling_clock()
    live_task = EvalTask(
        project=project,
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        filters={},
        sampling_policy={
            "version": 1,
            "sampling_unit": "session",
            "mode": "live",
            "window": {"start": (now - timedelta(days=1)).isoformat(), "end": None},
            "strata": [
                {
                    "name": "gold",
                    "filters": [{"key": "tier", "op": "in", "values": ["gold"]}],
                    "rate": 50,
                }
            ],
            "default": {"rate": 25},
            **coordination,
        },
    )
    policy, version = task_policy(live_task, now=now)
    decided = {}
    for block in stream_query(*SamplingQuery(live_task, policy, version, now).rows()):
        for _row, unit, _stratum, probability, selected in block:
            assert probability == (0.5 if unit in gold else 0.25)
            assert decided.setdefault(str(unit), bool(selected)) == bool(selected)
    assert set(decided) == set(units)
    assert decided == {
        unit: prn_selects(seed, unit, 50 if unit in gold else 25, start)
        for unit in units
    }

    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        filters={},
        sampling_policy=make_policy(default={"target_n": 5}, **coordination),
    )
    task.evals.add(custom_eval_config)
    reconcile(task)
    cohort = EvalSamplingCohort.objects.get(task=task)
    assert cohort.selection_context["coordination"] == {
        "mode": "project",
        "panel": "",
        "prn_start": start,
        "seed": seed,
    }
    assert {m.unit_id for m in cohort.members.all()} == set(reference[:5])
    entries = list(EvalLogger.objects.filter(eval_task_id=str(task.id)))
    assert len(entries) == 10  # 5 contacts x 1 trace x 2 spans
    assert {
        entry.output_metadata["_task_selection"]["sampling"]["coordination"]
        for entry in entries
    } == {"project"}


def test_live_preview_and_audit_use_configured_weights_with_unequal_realizations(
    auth_client, project, custom_eval_config, ch_seed
):
    """Two N=10 cells at 50% realize 5 and 1; all six weights are still 2."""
    from tracer.services.eval_tasks.sampling.policy import rate_selects

    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        filters={},
        sampling_policy=make_policy(
            mode="live",
            window={
                "start": (timezone.now() - timedelta(hours=1)).isoformat(),
                "end": None,
            },
            group_by=[{"key": "cell"}],
            default={"rate": 50},
        ),
    )
    task.evals.add(custom_eval_config)
    _, version = task_policy(task, now=sampling_clock())
    spans = []
    for cell, selected_target in (("a", 5), ("b", 1)):
        remaining = {True: selected_target, False: 10 - selected_target}
        for index in range(1000):
            identity = uuid.uuid5(project.id, f"live-precision-{cell}-{index}")
            selected = rate_selects(version, f"session:{identity}", 50)
            if remaining[selected]:
                session = TraceSession.objects.create(project=project, id=identity)
                spans += seed_contact(
                    project, session, {"cell": cell}, traces=1, seed=False
                )
                remaining[selected] -= 1
            if not any(remaining.values()):
                break
        assert remaining == {True: 0, False: 0}, "fixture must realize both rates"
    seed_ch_spans(spans)
    preview = preview_policy(task)
    assert sorted(
        (row["eligible_units"], row["expected_units"], row["selected_units"])
        for row in preview["strata"]
    ) == [(10, 5, 1), (10, 5, 5)]
    reconcile(task)
    response = auth_client.get(
        "/tracer/eval-task/sampling_audit/", {"eval_task_id": str(task.id)}
    )
    assert response.status_code == 200, response.content
    audit = response.json()["result"]
    assert sorted(
        (row["population_size"], row["achieved"]) for row in audit["strata"]
    ) == [(10, 1), (10, 5)]
    assert all(row["design_weight"] == 2 for row in audit["strata"])
    assert (
        list(
            EvalSamplingMember.objects.filter(
                cohort__task=task, selected=True
            ).values_list("inclusion_probability", flat=True)
        )
        == [0.5] * 6
    )
    for key, expected in (("kish_effective_n", 6), ("design_effect", 1)):
        assert preview["precision"][key] == pytest.approx(expected)
        assert preview["precision"][key] == pytest.approx(audit["summary"][key])


def test_closed_audit_endpoint_reports_frozen_design_weights_and_balance(
    auth_client, project, custom_eval_config, ch_seed
):
    """Y2: the audit re-reads the frozen population once and reports design math.

    vip (5 units, target 2), rare (3 units, target 5: shortage 2), excluded
    (4 units, rate 0: read from ClickHouse, nothing persisted) and the default
    rule (rate 10%, floor 3) split by locale into two cells of 20.
    """
    from tracer.services.eval_tasks.sampling.audit import parse_stratum

    contacts, spans = {}, []
    layout = [("gold", "en", 5), ("rare", "en", 3), ("test", "en", 4)]
    layout += [("std", "en", 20), ("std", "fr", 20)]
    for tier, locale, count in layout:
        for index in range(count):
            session = TraceSession.objects.create(
                project=project, name=f"{tier}-{locale}-{index}"
            )
            rows = seed_contact(
                project, session, {"tier": tier, "locale": locale}, traces=1, seed=False
            )
            contacts.setdefault((tier, locale), []).append((session, rows))
            spans += rows
    seed_ch_spans(spans)
    slices = [
        ("vip", "gold", {"target_n": 2}),
        ("rare", "rare", {"target_n": 5}),
        ("excluded", "test", {"rate": 0}),
    ]
    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        filters={},
        sampling_policy=make_policy(
            group_by=[{"key": "locale"}],
            strata=[
                {
                    "name": name,
                    "filters": [{"key": "tier", "op": "in", "values": [tier]}],
                    **quota,
                }
                for name, tier, quota in slices
            ],
            default={"rate": 10, "min_n": 3},
        ),
    )
    task.evals.add(custom_eval_config)
    reconcile(task)

    def audit():
        response = auth_client.get(
            "/tracer/eval-task/sampling_audit/", {"eval_task_id": str(task.id)}
        )
        assert response.status_code == 200, response.content
        result = response.json()["result"]
        return result, {
            (row["rule"], parse_stratum(row["stratum"])[1][0][1]): row
            for row in result["strata"]
        }

    result, rows = audit()
    assert result["population_source"] == "frozen_snapshot"
    expected = {  # (N, k, target, shortage, p)
        ("vip", "en"): (5, 2, 2, 0, 0.4),
        ("rare", "en"): (3, 3, 5, 2, 1.0),
        ("excluded", "en"): (4, 0, 0, 0, 0.0),
        ("default", "en"): (20, 3, 3, 0, 0.15),
        ("default", "fr"): (20, 3, 3, 0, 0.15),
    }
    assert set(rows) == set(expected)
    for key, (population, achieved, target, shortage, probability) in expected.items():
        row = rows[key]
        assert (
            row["population_size"],
            row["achieved"],
            row["target"],
            row["shortage"],
            row["exact"],
            row["population_check"],
        ) == (population, achieved, target, shortage, True, "match"), key
        assert row["inclusion_probability"] == pytest.approx(probability, rel=1e-12)
    summary = result["summary"]
    # Weights 2.5 x 2, 1 x 3, (20/3) x 3 x 2: sum w = 48, sum w^2 = 1693/6.
    assert summary["weighted_population"] == pytest.approx(48, rel=1e-12)
    assert summary["represented_population"] == 48
    assert summary["kish_effective_n"] == pytest.approx(13824 / 1693, rel=1e-12)
    assert summary["design_effect"] == pytest.approx(18623 / 13824, rel=1e-12)
    assert (summary["unrepresented_strata"], summary["unrepresented_population"]) == (
        1,
        4,
    )
    assert summary["integrity"] == "ok"
    balance = {item["attribute"]: item for item in result["balance"]}
    locale = {row["value"]: row for row in balance["locale"]["categories"]}
    assert locale["fr"]["population_share"] == pytest.approx(20 / 52, rel=1e-12)
    assert locale["fr"]["sample_share"] == pytest.approx(3 / 11, rel=1e-12)
    assert locale["fr"]["weighted_share"] == pytest.approx(20 / 48, rel=1e-12)
    assert balance["locale"]["weighted_imbalance"] is False
    assert balance["slice"]["weighted_imbalance"] is True  # "excluded" is not sampled

    # A later tombstone is not historical data loss: while the original rows
    # are retained, the frozen read still sees the entire contact.
    _session, deleted = contacts[("std", "en")][0]
    with _retained_span_revisions() as client:
        for span in deleted:
            span.deleted = True
            span.updated_at = timezone.now()
        seed_ch_spans(deleted, client=client)
        retained, _ = audit()
        assert retained == result  # every cell still matches; integrity is still ok

    # Remove the contact's history explicitly rather than waiting for an RMT
    # merge. The re-read can no longer reproduce the persisted design.
    delete_ch_spans(deleted)
    result, rows = audit()
    assert {k for k, row in rows.items() if row["population_check"] != "match"} == {
        ("default", "en")
    }
    assert rows[("default", "en")]["population_check"] == "changed"
    assert rows[("default", "en")]["population_size"] == 20  # persisted N kept
    assert result["summary"]["integrity"] == "attention"


def test_planned_cell_quotas_preserve_contact_groups_and_match_audit(
    auth_client, project, custom_eval_config, ch_seed
):
    """Applying different targets never reassigns multi-row contacts' groups."""
    from tracer.services.eval_tasks.sampling.audit import parse_stratum, sampling_audit
    from tracer.services.eval_tasks.sampling.stats import margin_of_error

    spans = []
    for index, locales in enumerate((("a", "b"), ("a", "b"), ("b",), ("b",), (None,))):
        session = TraceSession.objects.create(project=project, name=f"planned-{index}")
        for offset, locale in enumerate(locales):
            rows = seed_contact(
                project,
                session,
                {} if locale is None else {"locale": locale},
                traces=1,
                seed=False,
            )
            for span in rows:
                span.start_time = timezone.now() - timedelta(minutes=10 - offset)
            spans.extend(rows)
    seed_ch_spans(spans)
    original = make_policy(
        coordination="project",
        group_by=[{"key": "locale"}],
        default={"target_n": 1, "max_n": 1, "rare_below": 100},
    )
    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type=RunType.CONTINUOUS,
        filters={},
        sampling_policy=original,
    )
    task.evals.add(custom_eval_config)
    before = preview_policy(task)
    labels = {
        parse_stratum(cell["stratum"])[1][0][1]: cell["stratum"]
        for cell in before["strata"]
    }
    assert {
        parse_stratum(cell["stratum"])[1][0][1]: cell["eligible_units"]
        for cell in before["strata"]
    } == {"a": 2, "b": 2, None: 1}
    quotas = {labels["a"]: 1, labels["b"]: 2, labels[None]: 0}
    task.sampling_policy = {**original, "cell_quotas": quotas}
    task.save(update_fields=["sampling_policy"])
    response = auth_client.post(
        "/tracer/eval-task/sampling_preview/",
        {"project": str(project.id), "sampling_policy": task.sampling_policy},
        format="json",
    )
    assert response.status_code == 200, response.content
    preview = response.json()["result"]
    cells = {cell["stratum"]: cell for cell in preview["strata"]}
    assert {key: cell["eligible_units"] for key, cell in cells.items()} == {
        cell["stratum"]: cell["eligible_units"] for cell in before["strata"]
    }
    for identity, target in quotas.items():
        assert cells[identity]["selected_units"] == target
        assert cells[identity]["margin_of_error"] == margin_of_error(
            target, cells[identity]["eligible_units"]
        )
    assert preview["precision"]["unsampled_strata"] == 1
    assert preview["precision"]["stratified_margin_of_error"] is None
    reconcile(task)
    members = list(EvalSamplingMember.objects.filter(cohort__task=task))
    assert len(members) == 3
    assert {key: sum(m.stratum == key for m in members) for key in quotas} == quotas
    assert EvalLogger.objects.filter(eval_task_id=str(task.id)).count() == 8
    audit = sampling_audit(task)
    assert audit["summary"]["integrity"] == "ok"
    for row in audit["strata"]:
        assert row["target"] == row["achieved"] == quotas[row["stratum"]]
        assert row["population_size"] == cells[row["stratum"]]["eligible_units"]
        assert row["inclusion_probability"] == row["achieved"] / row["population_size"]


@pytest.mark.parametrize("cross_day", [False, True])
@pytest.mark.parametrize("row_type", ["traces", "sessions"])
def test_live_child_change_admits_previously_ineligible_old_root(
    project, custom_eval_config, ch_seed, cross_day, row_type
):
    now = sampling_clock()
    root_at = (
        now.replace(hour=0, minute=0, second=0, microsecond=0)
        - timedelta(days=2)
        + timedelta(hours=12)
    )
    session = TraceSession.objects.create(project=project, name="child-change")
    root, child = seed_contact(project, session, {"locale": "fr"}, traces=1, seed=False)
    root.start_time = root_at
    child.start_time = root_at + timedelta(days=1 if cross_day else 0, seconds=1)
    root.created_at = root.updated_at = child.created_at = child.updated_at = (
        now - timedelta(hours=2)
    )
    seed_ch_spans([root] if cross_day else [root, child], version_from_created_at=True)
    task = EvalTask.objects.create(
        project=project,
        row_type=row_type,
        run_type=RunType.CONTINUOUS,
        filters={
            "filters": [
                {
                    "column_id": "locale",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "text",
                        "filter_op": "in",
                        "filter_value": ["en"],
                    },
                }
            ]
        },
        sampling_policy=make_policy(
            mode="live",
            sampling_unit="trace" if row_type == "traces" else "session",
            window={"start": (root_at - timedelta(hours=1)).isoformat(), "end": None},
            default={"rate": 100},
        ),
    )
    task.evals.add(custom_eval_config)
    reconcile(task)
    assert not EvalLogger.objects.filter(eval_task_id=str(task.id)).exists()
    floor = sampling_clock() - timedelta(minutes=1)
    EvalTask.objects.filter(pk=task.pk).update(continuous_cursor=floor)
    child.span_attributes = {"locale": "en"}
    child.created_at = child.updated_at = sampling_clock() - timedelta(seconds=1)
    seed_ch_spans([child], version_from_created_at=True)
    reconcile(task)
    entries = list(EvalLogger.objects.filter(eval_task_id=str(task.id), deleted=False))
    assert len(entries) == 1
    assert str(
        entries[0].trace_id if row_type == "traces" else entries[0].trace_session_id
    ) == str(root.trace_id if row_type == "traces" else session.id)
    member = EvalSamplingMember.objects.get(cohort__task=task)
    assert member.selected and member.inclusion_probability == 1
    assert (
        entries[0].output_metadata["_task_selection"]["sampling"]["sampling_unit_id"]
        == member.unit_id
    )
    reconcile(task)
    assert (
        EvalLogger.objects.filter(eval_task_id=str(task.id), deleted=False).count() == 1
    )


@pytest.mark.parametrize("unit", ["attribute", "user"])
@pytest.mark.parametrize("later_missing", [False, True])
def test_live_two_day_session_uses_earliest_root_unit_once(
    project, custom_eval_config, ch_seed, unit, later_missing
):
    now = sampling_clock()
    first_at = (
        now.replace(hour=0, minute=0, second=0, microsecond=0)
        - timedelta(days=2)
        + timedelta(hours=12)
    )
    session = TraceSession.objects.create(
        project=project, name="canonical-session-unit"
    )
    early = seed_contact(project, session, {"contact_id": "A"}, traces=1, seed=False)
    later = seed_contact(
        project,
        session,
        {} if later_missing else {"contact_id": "B"},
        traces=1,
        seed=False,
    )
    first_user, second_user = uuid.uuid4(), uuid.uuid4()
    for spans, event, user in (
        (early, first_at, first_user),
        (later, first_at + timedelta(days=1), None if later_missing else second_user),
    ):
        for span in spans:
            span.start_time = event
            span.end_user_id = user
    seed_ch_spans([*early, *later])
    value = make_policy(
        mode="live",
        sampling_unit=unit,
        missing_id="exclude",
        window={"start": (first_at - timedelta(hours=1)).isoformat(), "end": None},
        default={"rate": 100},
    )
    if unit == "attribute":
        value["unit_attribute"] = {"key": "contact_id"}
    task = EvalTask.objects.create(
        project=project,
        row_type="sessions",
        run_type=RunType.CONTINUOUS,
        filters={},
        sampling_policy=value,
    )
    task.evals.add(custom_eval_config)
    with capture_logs() as logs:
        reconcile(task)
    (line,) = [e for e in logs if e["event"] == "eval_task_continuous_pass"]
    assert (line["candidates"], line["matched"], line["created"]) == (1, 1, 1)
    expected = "attribute:A" if unit == "attribute" else f"user:{first_user}"
    assert list(
        EvalSamplingMember.objects.filter(cohort__task=task).values_list(
            "unit_id", flat=True
        )
    ) == [expected]
    entry = EvalLogger.objects.get(eval_task_id=str(task.id), deleted=False)
    assert str(entry.trace_session_id) == str(session.id)
    assert (
        entry.output_metadata["_task_selection"]["sampling"]["sampling_unit_id"]
        == expected
    )
    task.refresh_from_db()
    assert task.continuous_cursor is not None
    reconcile(task)
    assert EvalSamplingMember.objects.filter(cohort__task=task).count() == 1
    assert (
        EvalLogger.objects.filter(eval_task_id=str(task.id), deleted=False).count() == 1
    )


def test_live_session_discovery_pages_within_daily_seed_and_result_limits(
    project, ch_seed, monkeypatch
):
    from tracer.services.eval_tasks.sampling import service
    from tracer.services.eval_tasks.sampling.query import READ_SETTINGS

    day = sampling_clock().replace(hour=0, minute=0, second=0, microsecond=0)
    first = day - timedelta(days=2)
    second = day - timedelta(days=1)
    sessions = [uuid.uuid4() for _ in range(4)]
    seed_ch_spans(
        [
            {
                "project_id": str(project.id),
                "org_id": str(project.organization_id),
                "trace_id": str(uuid.uuid4()),
                "id": uuid.uuid4().hex[:16],
                "trace_session_id": session,
                "start_time": event,
                "created_at": event,
            }
            for event, ids in ((first, sessions[:3]), (second, sessions[1:]))
            for session in ids
        ]
    )
    task = EvalTask(
        project=project,
        row_type="sessions",
        run_type=RunType.CONTINUOUS,
        filters={},
        sampling_policy=make_policy(
            mode="live",
            window={"start": first.isoformat(), "end": None},
            default={"rate": 100},
        ),
    )
    now = sampling_clock()
    policy, version = task_policy(task, now=now)
    monkeypatch.setitem(READ_SETTINGS, "max_result_rows", 2)
    windows = list(service.live_scan_windows(task, policy, now, None))
    assert len(windows) == 2

    resolved = []

    def bounded_stream(sql, params):
        if "sp_current_ids" in params:
            resolved.extend(params["sp_current_ids"])
        else:
            # Each day's trace seed fits three IDs; a two-day seed needs six,
            # regardless of the LIMIT on the final session rows.
            assert params["sp_end"] - params["sp_start"] <= timedelta(days=1)
            params.read_settings = {"max_rows_in_set": 3}
        count = 0
        for block in stream_query(sql, params):
            count += len(block)
            assert count <= READ_SETTINGS["max_result_rows"]
            yield block

    monkeypatch.setattr(service, "stream_query", bounded_stream)
    found = [
        row[0]
        for block in service._live_row_blocks(task, policy, version, now, None, windows)
        for row in block
    ]
    assert resolved == sorted(map(str, sessions))
    assert sorted(found) == resolved


def _usage_span(project, trace, *, start, parent=None, span_id=None, **fields):
    prompt, completion = fields.pop("tokens", (0, 0))
    return ObservationSpan.objects.create(
        id=span_id or uuid.uuid4().hex[:16],
        project=project,
        trace=trace,
        parent_span_id=parent,
        name=fields.pop("name", "request" if parent else "root"),
        observation_type=fields.pop("observation_type", "llm" if parent else "agent"),
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        cost=fields.pop("cost", 0.0),
        span_attributes=fields.pop("attributes", {}),
        start_time=start,
        **fields,
    )


def _seed_session_usage(project):
    """Sessions whose usage lives on children, summaries and other traces.

    Totals under the ordinary session list's child-aware roll-up (tokens,
    cost): child 12/0.25, summary 12/0.25 (a Pydantic root equal to its
    child is not counted twice; a naive sum gives 24/0.5), small 5/0.125,
    unknown 12/NULL, two-traces 20/0.5, straddle and rootless 20/0.5 from an
    in-window child whose trace root is before the window or absent, and
    remapped 12/0.25 from a child filed under the session's renamed id.
    Every root carries no usage except the summary's, so a root-only sum
    sees 12 tokens for summary and 0 for every other session.
    """
    at = timezone.now() - timedelta(minutes=5)
    sessions, spans = {}, []

    def trace(session, *, root=None, children=(), root_at=at):
        current = Trace.objects.create(
            project=project, session=session, name=f"usage-{uuid.uuid4()}"
        )
        root_id = uuid.uuid4().hex[:16]
        if root is not None:
            spans.append(
                _usage_span(project, current, start=root_at, span_id=root_id, **root)
            )
        for child in children:
            spans.append(
                _usage_span(project, current, start=at, parent=root_id, **child)
            )

    def session(name):
        sessions[name] = TraceSession.objects.create(project=project, name=name)
        return sessions[name]

    call = {"tokens": (10, 2), "cost": 0.25}
    trace(session("child"), root={}, children=[call])
    trace(
        session("summary"),
        root={"name": "pydantic_ai.agent.run", **call},
        children=[call],
    )
    trace(session("small"), root={}, children=[{"tokens": (4, 1), "cost": 0.125}])
    trace(
        session("unknown"),
        root={},
        children=[
            {"tokens": (10, 2), "attributes": {"fi.cost.kind": "unknown"}},
        ],
    )
    two = session("two-traces")
    for _index in range(2):
        trace(two, root={}, children=[{"tokens": (8, 2), "cost": 0.25}])
    heavy = {"tokens": (16, 4), "cost": 0.5}
    straddle = session("straddle")
    trace(straddle, root={})
    trace(straddle, root={}, children=[heavy], root_at=at - timedelta(hours=3))
    rootless = session("rootless")
    trace(rootless, root={})
    trace(rootless, children=[heavy])
    # A renamed session: its root is filed under the old id, the 12-token
    # child under the new one. Sampling and the list canonicalise ids through
    # different code and must agree on the one surviving session.
    old = session("remapped")
    new = TraceSession.objects.create(project=project, name="remapped-new")
    trace(old, root={})
    trace(new, root={}, children=[call])
    client = _get_ch_client()
    try:
        client.insert(
            "trace_session_id_remap",
            [[old.id, new.id]],
            column_names=["old_id", "new_id"],
        )
    finally:
        client.close()
    seed_ch_spans(spans)
    return {name: str(value.id) for name, value in sessions.items()}


def _usage_filter(column, op, value):
    return {
        "column_id": column,
        "filter_config": {
            "filter_type": "number",
            "filter_op": op,
            "filter_value": value,
        },
    }


def _ordinary_session_ids(project, task_filters, window):
    """The ids a non-sampled session task selects over the same event window."""
    from tracer.selectors.eval_tasks.row_resolver import _build_sample_query

    filters = {
        **task_filters,
        "filters": [
            *task_filters.get("filters", []),
            {
                "column_id": "start_time",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [window["start"], window["end"]],
                },
            },
        ],
    }
    sql, params = _build_sample_query(
        project_id=str(project.id),
        row_type="sessions",
        salt="ordinary-list-oracle",
        sampling_rate=100,
        filters=filters,
        limit=None,
    )
    return {str(row[0]) for block in stream_query(sql, params) for row in block}


@pytest.mark.parametrize(
    "column,op,value,expected",
    [
        (
            "total_tokens",
            "greater_than",
            12,
            {"two-traces", "straddle", "rootless"},
        ),
        (
            "total_tokens",
            "greater_than",
            10,
            {
                "child",
                "summary",
                "unknown",
                "two-traces",
                "straddle",
                "rootless",
                "remapped",
            },
        ),
        ("total_tokens", "less_than", 10, {"small"}),
        (
            "total_cost",
            "greater_than",
            0.2,
            {"child", "summary", "two-traces", "straddle", "rootless", "remapped"},
        ),
        ("total_cost", "is_null", None, {"unknown"}),
    ],
)
def test_session_usage_filters_select_the_ordinary_child_aware_population(
    project, custom_eval_config, ch_seed, column, op, value, expected
):
    sessions = _seed_session_usage(project)
    task_filters = {"filters": [_usage_filter(column, op, value)]}
    task = EvalTask.objects.create(
        project=project,
        row_type="sessions",
        run_type=RunType.CONTINUOUS,
        filters=task_filters,
        sampling_policy=make_policy(default={"rate": 100}),
    )
    task.evals.add(custom_eval_config)
    wanted = {sessions[name] for name in expected}
    policy, version = task_policy(task, now=timezone.now())
    # The oracle: the ordinary list's id query over the same window.
    assert _ordinary_session_ids(project, task_filters, policy["window"]) == wanted
    preview = preview_policy(task)
    assert sum(cell["eligible_units"] for cell in preview["strata"]) == len(wanted)
    assert sum(cell["selected_units"] for cell in preview["strata"]) == len(wanted)
    members = _rows(SamplingQuery(task, policy, version, sampling_clock()).members())
    assert {row[0] for row in members} == {f"session:{sid}" for sid in wanted}
    reconcile(task)
    assert set(
        EvalSamplingMember.objects.filter(cohort__task=task).values_list(
            "unit_id", flat=True
        )
    ) == {f"session:{sid}" for sid in wanted}
    assert {
        str(entry.trace_session_id)
        for entry in EvalLogger.objects.filter(eval_task_id=str(task.id), deleted=False)
    } == wanted


def test_session_usage_filter_adds_one_snapshot_read(project, ch_seed):
    """The usage roll-up reads the frozen snapshot once more, never per join."""
    payload = "u" * 8192
    spans = []
    for index in range(6):
        session = TraceSession.objects.create(project=project, name=f"usage-{index}")
        trace = Trace.objects.create(project=project, session=session, name="t")
        root = _usage_span(
            project,
            trace,
            start=timezone.now() - timedelta(minutes=5),
            attributes={"payload": payload},
        )
        spans += [
            root,
            _usage_span(
                project,
                trace,
                start=root.start_time,
                parent=root.id,
                tokens=(10, 2),
                attributes={"payload": payload},
            ),
        ]
    seed_ch_spans(spans)
    read = {}
    for label, filters in (
        ("plain", {}),
        ("usage", {"filters": [_usage_filter("total_tokens", "greater_than", 10)]}),
    ):
        task = EvalTask(
            project=project,
            row_type="sessions",
            filters=filters,
            sampling_policy=make_policy(default={"rate": 100}),
        )
        policy, version = task_policy(task, now=timezone.now())
        tag = f"sampling-usage-{label}-{uuid.uuid4().hex}"
        cells = _rows(
            SamplingQuery(task, policy, version, sampling_clock()).preview(),
            log_comment=tag,
        )
        assert sum(cell[1] for cell in cells) == 6
        client = _get_ch_client()
        try:
            read[label] = _read_stats(client, tag)[1]
        finally:
            client.close()
    one_replay = len(spans) * len(payload)
    measured = (read, one_replay)
    assert read["usage"] > read["plain"], measured
    assert read["usage"] - read["plain"] < 1.5 * one_replay, measured


def _seed_scores(project, values):
    """One session (one root + child) per stored attribute value."""
    sessions, spans = {}, []
    for name, (attributes, metadata) in values.items():
        session = TraceSession.objects.create(project=project, name=name)
        rows = seed_contact(project, session, attributes, traces=1, seed=False)
        for span in rows:
            span.metadata = metadata
        spans += rows
        sessions[name] = f"session:{session.id}"
    seed_ch_spans(spans)
    return sessions


SCORES = {
    "number-42": ({"score": 42}, {}),
    "number-42.5": ({"score": 42.5}, {}),
    "string-42": ({"score": "42"}, {}),
    "string-abc": ({"score": "abc"}, {}),
    "bool-true": ({"score": True}, {}),
    "missing": ({}, {}),
    "metadata-42": ({}, {"score": 42}),
}


@pytest.mark.parametrize(
    "source,op,values,expected",
    [
        ("span", "in", [42], {"number-42", "string-42"}),
        ("span", "in", [42.0], {"number-42", "string-42"}),
        ("span", "not_in", [42], {"number-42.5", "string-abc", "bool-true"}),
        ("span", "not_in", [42.0], {"number-42.5", "string-abc", "bool-true"}),
        ("span", "in", [42.5], {"number-42.5"}),
        (
            "span",
            "not_in",
            [42.5],
            {"number-42", "string-42", "string-abc", "bool-true"},
        ),
        ("span", "in", ["42"], {"number-42", "string-42"}),
        ("span", "in", [True], {"bool-true"}),
        ("span", "in", ["abc", 42.0], {"string-abc", "number-42", "string-42"}),
        ("span", "not_in", ["abc", 42.0], {"number-42.5", "bool-true"}),
        ("metadata", "in", [42.0], {"metadata-42"}),
        ("metadata", "not_in", [42.0], set()),
    ],
)
def test_numeric_stratum_values_match_stored_numbers_in_clickhouse(
    project, ch_seed, source, op, values, expected
):
    """A JSON 42 and 42.0 are one number, however ClickHouse renders it."""
    sessions = _seed_scores(project, SCORES)
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={},
        sampling_policy=make_policy(
            strata=[
                {
                    "name": "match",
                    "filters": [
                        {"source": source, "key": "score", "op": op, "values": values}
                    ],
                    "rate": 100,
                }
            ],
            default={"rate": 0},
        ),
    )
    policy, version = task_policy(task, now=timezone.now())
    members = _rows(SamplingQuery(task, policy, version, sampling_clock()).members())
    assert all(json.loads(row[1])[0] == "match" for row in members), members
    assert {row[0] for row in members} == {sessions[name] for name in expected}


@pytest.mark.parametrize("op", ["in", "not_in"])
@pytest.mark.parametrize(
    "predicate,stored_exact,stored_rounded",
    [
        (2**53, "9007199254740992", "9007199254740993"),
        (2**54, "18014398509481984", "18014398509481985"),
    ],
)
def test_stored_text_ids_never_match_an_exact_float_predicate_neighbour(
    project, ch_seed, op, predicate, stored_exact, stored_rounded
):
    """The predicate is exact in Float64; the stored neighbour text is not.

    toFloat64OrNull("9007199254740993") rounds to 2**53, so a numeric compare
    alone would match it. The stored text must round-trip to compare as a number.
    """
    sessions = _seed_scores(
        project,
        {
            "exact": ({"account": stored_exact}, {}),
            "rounded": ({"account": stored_rounded}, {}),
        },
    )
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={},
        sampling_policy=make_policy(
            strata=[
                {
                    "name": "match",
                    "filters": [{"key": "account", "op": op, "values": [predicate]}],
                    "rate": 100,
                }
            ],
            default={"rate": 0},
        ),
    )
    policy, version = task_policy(task, now=timezone.now())
    members = _rows(SamplingQuery(task, policy, version, sampling_clock()).members())
    expected = {"in": "exact", "not_in": "rounded"}[op]
    assert {row[0] for row in members} == {sessions[expected]}


@pytest.mark.parametrize("op", ["in", "not_in"])
def test_large_integer_ids_never_match_their_rounded_neighbour(project, ch_seed, op):
    """Float64 cannot tell 2**53 + 1 from 2**53; a text id must stay exact."""
    exact, neighbour = 2**53 + 1, 2**53
    sessions = _seed_scores(
        project,
        {
            "exact": ({"account": str(exact)}, {}),
            "neighbour": ({"account": str(neighbour)}, {}),
        },
    )
    task = EvalTask(
        project=project,
        row_type="spans",
        filters={},
        sampling_policy=make_policy(
            strata=[
                {
                    "name": "match",
                    "filters": [{"key": "account", "op": op, "values": [exact]}],
                    "rate": 100,
                }
            ],
            default={"rate": 0},
        ),
    )
    policy, version = task_policy(task, now=timezone.now())
    members = _rows(SamplingQuery(task, policy, version, sampling_clock()).members())
    expected = {"in": "exact", "not_in": "neighbour"}[op]
    assert {row[0] for row in members} == {sessions[expected]}


@pytest.fixture
def overflow_shapes(observe_project, ch_seed):
    """Flat overflow keys, typed twins, missing, and nested-only on real rows."""
    key = "input.value"
    values = {
        "empty": "",
        "literal": "null",
        "number": 42,
        "zero": 0,
        "false": False,
        "decimal": 3.5,
        "big": 9007199254740993,
        "textnum": "42.0",
        "escaped": 'a"é\\\n',
        "null": None,
        "object": {},
        "array": [],
    }
    attrs = {label: {key: value, "twin": value} for label, value in values.items()}
    attrs.update(absent={}, nested={"input": {"value": 42}})
    # The backfill can attach a secondary JSON object even if a typed string
    # with its key is already present: typed-map precedence must survive.
    at = timezone.now() - timedelta(minutes=10)
    ids = {label: uuid.uuid4().hex[:16] for label in attrs}
    seed_ch_spans(
        [
            {
                "project_id": str(observe_project.id),
                "org_id": str(observe_project.organization_id),
                "trace_id": str(uuid.uuid4()),
                "id": ids[label],
                "name": label,
                "observation_type": "llm",
                "start_time": at,
                "created_at": at,
                "span_attributes": {**attributes, "model_parameters": "typed"},
                "model_parameters": {"extra": True},
            }
            for label, attributes in attrs.items()
        ]
    )
    return observe_project, ids


def _overflow_query(project, *, marked=True, live=False, filters=None, **policy):
    config = make_policy(**policy)
    if marked:
        config["attribute_semantics"] = "overflow-v1"
    if live:
        config.update(mode="live", window={**config["window"], "end": None})
    task = EvalTask(
        project=project,
        row_type="spans",
        run_type="continuous" if live else "historical",
        filters=filters or {},
        sampling_policy=config,
    )
    snapshot = sampling_clock()
    normalized, _ = task_policy(task, now=snapshot)
    return SamplingQuery(task, normalized, "shared-test-seed", snapshot)


@pytest.mark.parametrize(
    "op,literals,expected",
    [
        ("in", [""], {"empty"}),
        ("in", ["null"], {"literal"}),
        ("in", ["{}", "[]"], set()),
        ("in", [False], {"false"}),
        ("in", [0], {"zero"}),
        ("in", [42.0], {"number", "textnum"}),
        ("in", [9007199254740993], {"big"}),
        ("in", [9007199254740992], set()),
        (
            "not_in",
            [""],
            {
                "literal",
                "number",
                "zero",
                "false",
                "decimal",
                "big",
                "textnum",
                "escaped",
                "null",
                "object",
                "array",
            },
        ),
        (
            "exists",
            [],
            {
                "empty",
                "literal",
                "number",
                "zero",
                "false",
                "decimal",
                "big",
                "textnum",
                "escaped",
                "null",
                "object",
                "array",
            },
        ),
        ("missing", [], {"absent", "nested"}),
        ("gt", [42], {"big"}),
        ("gte", [42], {"number", "textnum", "big"}),
        ("lt", [3.5], {"zero"}),
        ("lte", [3.5], {"zero", "decimal"}),
    ],
)
def test_flat_overflow_operator_truth_table(overflow_shapes, op, literals, expected):
    project, ids = overflow_shapes

    def query(key):
        return _overflow_query(
            project,
            sampling_unit="span",
            default={"rate": 0},
            strata=[
                {
                    "name": "hit",
                    "filters": [{"key": key, "op": op, "values": literals}],
                    "rate": 100,
                }
            ],
        )

    wanted = {f"span:{ids[label]}" for label in expected}
    assert {r[0] for r in _rows(query("input.value").members())} == wanted
    assert {r[0] for r in _rows(query("twin").members())} == wanted


def test_marked_group_labels_and_physical_identity_agree_across_readers(
    overflow_shapes,
):
    project, ids = overflow_shapes
    ref = {"key": "input.value"}
    args = {
        "sampling_unit": "attribute",
        "unit_attribute": ref,
        "missing_id": "row",
        "group_by": [ref],
        "default": {"rate": 100},
    }

    def query(**kw):
        return _overflow_query(project, **args, **kw)

    members = {
        unit: json.loads(json.loads(label)[1][0])
        for unit, label, _, _ in _rows(query().members())
    }
    scalars = {
        "number": "42",
        "zero": "0",
        "false": "false",
        "decimal": "3.5",
        "big": "9007199254740993",
        "textnum": "42.0",
        "literal": "null",
        "escaped": 'a"é\\\n',
    }
    expected = {f"attribute:{v}": [1, v] for v in scalars.values()}
    expected.update({f"span:{ids[k]}": [1, None] for k in ("null", "object", "array")})
    expected.update({f"span:{ids[k]}": [0, ""] for k in ("absent", "nested")})
    expected[f"span:{ids['empty']}"] = [1, ""]
    assert members == expected
    cells = {
        json.loads(label)[1][0]: units for label, units, *_ in _rows(query().preview())
    }
    assert cells["[1,null]"] == 3 and cells['[0,""]'] == 2 and cells['[1,""]'] == 1
    units = list(members)
    full = {(r[0], r[1]) for r in _rows(query().rows())}
    assert {r[0] for r in full} == set(ids.values())
    assert {(r[0], r[1]) for r in _rows(query().rows(unit_ids=units))} == full
    # A scalar-only physical page has no span-ID fallback to conceal a bad seed.
    assert _rows(query().rows(unit_ids=["attribute:false"]))[0][:2] == (
        ids["false"],
        "attribute:false",
    )
    assert set(_rows(query().current_rows(list(ids.values())))) == full
    assert {r[0] for r in _rows(query(live=True).live_member_decisions(units))} == set(
        units
    )
    legacy = _rows(query(marked=False).members())
    assert {r[0] for r in legacy} == {f"span:{v}" for v in ids.values()}
    assert all(json.loads(json.loads(r[1])[1][0]) == [0, ""] for r in legacy)
    collisions = _overflow_query(
        project,
        group_by=[{"key": "model_parameters"}],
        sampling_unit="span",
        default={"rate": 100},
    )
    assert {json.loads(r[0])[1][0] for r in _rows(collisions.preview())} == {
        '[1,"typed"]'
    }


def test_row_contains_does_not_adopt_the_slice_attribute_lookup(overflow_shapes):
    project, _ = overflow_shapes
    options = {
        "filters": {
            "filters": [
                {
                    "column_id": "input.value",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "text",
                        "filter_op": "contains",
                        "filter_value": "ull",
                    },
                }
            ]
        },
        "sampling_unit": "span",
        "default": {"rate": 100},
    }
    # The shared row-filter compiler owns contains. This rollout affects only
    # strata, grouping and unit identity, not row eligibility.
    legacy = _rows(_overflow_query(project, marked=False, **options).members())
    marked = _rows(_overflow_query(project, **options).members())
    assert sorted(marked) == sorted(legacy)


def _scalar_wire_twins():
    """A typed value and the encoding/json token for the same Go value.

    No SQL under test constructs its own expected answer. Explicit float tokens
    cover Go's integral and exponent formats (not a second Python json.dumps).
    Large integral doubles and -0 are separately gated by probes P6/P7.
    """
    strings = [
        "",
        "null",
        "true",
        "false",
        "42",
        "42.0",
        "4.2e1",
        "007",
        "-0",
        '"\\\n',
        "é",
        "<tag>&",
        " ",
        "\x00",
        "😀",
        "NaN",
        "Inf",
        "Ynl0ZXM=",
        "00000000-0000-0000-0000-000000000000",
    ]
    for text in strings:
        go = json.dumps(text, ensure_ascii=False)
        for ch in "<>&  ":
            go = go.replace(ch, f"\\u{ord(ch):04x}")
        yield text, go
    for integer in [*range(-12, 21), 42, 9007199254740991]:
        yield integer, str(integer)
    yield True, "true"
    yield False, "false"
    yield from [
        (3.0, "3"),
        (0.1, "0.1"),
        (12.75, "12.75"),
        (1e-6, "0.000001"),
        (1e-7, "1e-7"),
        (1e21, "1e+21"),
        (5e-324, "5e-324"),
    ]


@pytest.fixture
def scalar_twins(observe_project, ch_seed):
    from tracer.services.clickhouse.v2.adapter import (
        CH_INSERT_COLUMNS,
        adapt,
        row_to_tuple,
    )

    at = timezone.now() - timedelta(minutes=10)
    records, ids = [], []
    for value, go in _scalar_wire_twins():
        span = uuid.uuid4().hex[:16]
        ids.append(span)
        row = adapt(
            {
                "id": span,
                "trace_id": str(uuid.uuid4()),
                "project_id": str(observe_project.pk),
                "org_id": str(observe_project.organization_id),
                "start_time": at,
                "created_at": at,
                "observation_type": "llm",
                "span_attributes": {"typed_twin": value, "input.value.py": value},
            }
        )
        # Same span, typed map and actual Python adapter bytes. Add the Go
        # token without decoding/re-serializing either number or escaped text.
        row.attributes_extra = (
            row.attributes_extra[:-1] + ',"input.value.go":' + go + "}"
        )
        records.append(row_to_tuple(row))
    client = _get_ch_client()
    try:
        client.insert("spans", records, column_names=list(CH_INSERT_COLUMNS))
    finally:
        client.close()
    return observe_project, ids


@pytest.mark.parametrize(
    "op,values",
    [
        ("exists", []),
        ("missing", []),
        *(
            (op, [v])
            for op in ("in", "not_in")
            for v in (
                "",
                "null",
                "42",
                "42.0",
                True,
                False,
                0,
                42,
                3.0,
                "<tag>&",
                "é",
                1e-7,
            )
        ),
        *((op, [v]) for op in ("gt", "gte", "lt", "lte") for v in (-1, 0, 3, 42)),
        ("in", [True, "007", 12.75]),
        ("not_in", [42, "42.0"]),
    ],
)
def test_python_and_go_scalar_encodings_match_legacy_typed_readers(
    scalar_twins, op, values
):
    project, ids = scalar_twins

    def query(key, live=False):
        return _overflow_query(
            project,
            marked=key != "typed_twin",
            live=live,
            sampling_unit="attribute",
            unit_attribute={"key": key},
            missing_id="row",
            group_by=[{"key": key}],
            default={"rate": 37},
            strata=[
                {
                    "name": "hit",
                    "filters": [{"key": key, "op": op, "values": values}],
                    "rate": 100,
                }
            ],
        )

    typed = sorted(_rows(query("typed_twin").current_rows(ids)))
    assert len(typed) == len(ids)
    units = sorted({unit for _, unit in typed})

    def results(key):
        return [
            sorted(_rows(statement))
            for statement in (
                query(key).members(),
                query(key).preview(),
                query(key).rows(unit_ids=units),
                query(key, live=True).live_member_decisions(units),
                query(key).current_rows(ids),
            )
        ]

    expected = results("typed_twin")
    assert expected[-1] == typed
    # Also require complete page expansion: all units were supplied, not just
    # those returned by a potentially wrong overflow predicate/physical seed.
    assert [(r[0], r[1]) for r in expected[2]] == typed
    for key in ("input.value.py", "input.value.go"):
        assert results(key) == expected, (key, op, values)


@pytest.mark.parametrize("mixed", [False, True])
def test_scoped_edit_preview_and_save_keep_stored_filter_intersection(
    auth_client, project, custom_eval_config, ch_seed, mixed
):
    from unittest.mock import patch

    now = timezone.now()
    clauses = {
        k: {
            "column_id": k,
            "filter_config": {
                "filter_op": "equals",
                "filter_type": "text",
                "col_type": "SPAN_ATTRIBUTE",
                "filter_value": v,
            },
        }
        for k, v in [("tier", "gold"), ("country", "US")]
    }
    scope = {"span_attributes_filters": [clauses["tier"]]}
    if mixed:
        scope["filters"] = [clauses["country"]]
    task = EvalTask.objects.create(
        project=project,
        name="Existing cohort",
        run_type="historical",
        row_type="spans",
        status="paused",
        sampling_rate=100,
        filters=scope,
        sampling_policy=make_policy(sampling_unit="span", default={"rate": 100}),
    )
    task.evals.add(custom_eval_config)
    ids = [uuid.uuid4().hex[:16] for _ in range(3)]
    seed_ch_spans(
        [
            {
                "id": span,
                "trace_id": str(uuid.uuid4()),
                "project_id": str(project.pk),
                "org_id": str(project.organization_id),
                "observation_type": "llm",
                "created_at": now - timedelta(minutes=9),
                "start_time": now - timedelta(minutes=10),
                "span_attributes": {"tier": tier, "country": country},
            }
            for span, (tier, country) in zip(
                ids, [("gold", "US"), ("gold", "CA"), ("silver", "US")], strict=True
            )
        ]
    )
    version = task_policy(task, now=now)[1]
    detail = auth_client.get(
        "/tracer/eval-task/get_eval_details/", {"eval_id": str(task.pk)}
    ).json()["result"]
    common = {
        "sampling_policy": detail["sampling_policy"],
        "evals": [str(custom_eval_config.pk)],
        "filters": {**detail["filters_applied"], "project_id": str(project.pk)},
    }
    with patch("tracer.views.eval_sampling.preview_slot"):
        reply = auth_client.post(
            "/tracer/eval-task/sampling_preview/",
            {
                **common,
                "task": str(task.pk),
                "project": str(project.pk),
                "row_type": "spans",
            },
            format="json",
        )
    assert reply.status_code == 200, reply.data
    preview = reply.json()["result"]
    expected = ids[:1] if mixed else ids[:2]
    assert preview["policy_version"] == version
    assert sum(cell["eligible_rows"] for cell in preview["strata"]) == len(expected)
    reply = auth_client.patch(
        "/tracer/eval-task/update_eval_task/",
        {**common, "eval_task_id": str(task.pk), "edit_type": "edit_rerun"},
        format="json",
    )
    assert reply.status_code == 200, reply.data
    task.refresh_from_db()
    assert task.filters == scope  # Preserve even the old, absent project_id wrapper.
    policy, saved = task_policy(task, now=now)
    assert saved == version
    assert {
        row[0]
        for row in _rows(SamplingQuery(task, policy, saved, sampling_clock()).rows())
    } == set(expected)
