"""A synthetic CH25/PG audit; fixture writes happen before capturing the command."""

import io
import json
import re
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from tracer.management.commands import eval_sampling_overflow_audit as audit
from tracer.models.eval_sampling import EvalSamplingCohort, EvalSamplingMember
from tracer.models.eval_task import EvalTask, RunType
from tracer.services.clickhouse.v2.trajectory_hydration import (
    SENTINEL_PROMOTED_INPUT_KEY,
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
    pinned_read_state,
)
from tracer.services.clickhouse.v2.trajectory_sql import pinned_compacted_scope
from tracer.services.eval_tasks.sampling.errors import (
    SamplingReadCeilingExceeded,
    SamplingStatementTooLarge,
    SamplingValueTooLarge,
)
from tracer.services.eval_tasks.sampling.query import SamplingQuery, stream_query
from tracer.services.eval_tasks.sampling.service import task_policy, unit_key
from tracer.tests._ch_seed import seed_ch_spans


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_frozen_replay_is_seed_pinned_read_only_redacted_and_measures_spend(
    project,
    custom_eval_config,
    ch_seed,
):
    now = timezone.now()
    key = "input.value.audit"
    secret = "synthetic-contact-not-for-export"
    ids = [uuid.uuid4().hex[:16] for _ in range(2)]
    seed_ch_spans(
        [
            {
                "id": span,
                "trace_id": str(uuid.uuid4()),
                "project_id": str(project.id),
                "org_id": str(project.organization_id),
                "observation_type": "llm",
                "start_time": now - timedelta(minutes=10),
                "created_at": now - timedelta(minutes=9),
                "span_attributes": {key: secret},
            }
            for span in ids
        ],
        version_from_created_at=True,
    )
    task = EvalTask.objects.create(
        project=project,
        row_type="spans",
        run_type=RunType.HISTORICAL,
        sampling_policy={
            "version": 1,
            "mode": "closed",
            "sampling_unit": "attribute",
            "missing_id": "row",
            "unit_attribute": {"key": key},
            "group_by": [{"key": key}],
            "default": {"target_n": 1},
            "window": {
                "start": (now - timedelta(minutes=15)).isoformat(),
                "end": (now - timedelta(minutes=5)).isoformat(),
            },
        },
    )
    task.evals.add(custom_eval_config)
    policy, version = task_policy(task, now=now)
    [(legacy_cell, *counts)] = [
        row
        for block in stream_query(*SamplingQuery(task, policy, version, now).preview())
        for row in block
    ]
    assert counts[:2] == [2, 2]
    policy["cell_quotas"] = {legacy_cell: 1}
    task.sampling_policy = policy
    task.save(update_fields=["sampling_policy"])
    policy, version = task_policy(task, now=now)
    cohort = EvalSamplingCohort.objects.create(
        task=task,
        policy_version=version,
        policy=policy,
        frozen_at=now,
        complete=True,
        selection_context={
            "project_id": str(project.id),
            "row_type": "spans",
            "filters": {},
        },
    )
    [(uid, cell, prob, population)] = [
        row
        for block in stream_query(*SamplingQuery(task, policy, version, now).members())
        for row in block
    ]
    EvalSamplingMember.objects.create(
        cohort=cohort,
        unit_key=unit_key(uid),
        unit_id=uid,
        stratum=cell,
        population_size=population,
        inclusion_probability=prob,
        selected=True,
    )
    # Stored context wins over the now-edited task and the project default.
    task.filters = {"observation_type": ["embedding"]}
    task.save(update_fields=["filters"])
    out, err = io.StringIO(), io.StringIO()
    # A full pending span page is legal and exceeds the rendered limit;
    # the measured replay still returns deltas, not a successful summary.
    with (
        CaptureQueriesContext(connection) as captured,
        pytest.raises(CommandError, match="Incomplete audit"),
    ):
        call_command(
            "eval_sampling_overflow_audit",
            "--project-id",
            str(project.id),
            "--task-id",
            str(task.pk),
            "--cohort-id",
            str(cohort.pk),
            "--hash-keys",
            "--sleep-ms",
            "0",
            stdout=out,
            stderr=err,
        )
    statements = [entry["sql"].upper() for entry in captured.captured_queries]
    assert any("SET TRANSACTION" in sql and "READ ONLY" in sql for sql in statements)
    assert not any(
        re.search(
            r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM|TRUNCATE|ALTER\s+TABLE|DROP\s+TABLE)\b",
            sql,
        )
        for sql in statements
    )
    output = out.getvalue() + err.getvalue()
    for value in (secret, key, legacy_cell, uid, *ids):
        assert value not in output
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    results = [line for line in lines if line["kind"] == "result"]
    assert len(results) == 1
    assert results[0]["verdicts"] == [
        "DEAD_QUOTA_KEYS",
        "IDENTITY_CHANGES",
        "POPULATION_CHANGES",
        "SQL_TOO_LARGE",
    ]
    assert results[0]["expected_evaluations_delta"] == pytest.approx(1)
    assert [line["population_check"] for line in lines if line["kind"] == "pin"] == [
        "match"
    ]
    assert [line["delta"] for line in lines if line["kind"] == "unit_namespaces"] == [
        {"attribute_units": 1, "fallback_units": -2}
    ]
    assert (
        sum(line["overflow_rows"] for line in lines if line["kind"] == "residency") == 2
    )
    assert len([line for line in lines if line["kind"] == "cell"]) == 2
    assert {line["axis"] for line in lines if line["kind"] == "breakdown"} == {
        "group:0",
        "rule",
    }
    assert lines[-1]["measured_closed_resave_evaluations_delta"] == 1
    assert lines[-1]["measured_live_evaluations_delta_per_day"] == 0
    assert lines[-1]["complete"] is False
    sizes = next(row for row in lines if row["kind"] == "statement_bytes")
    assert sizes["sizes"]["current_rows"] > sizes["limit"]


def test_residency_binds_flat_and_nested_keys_and_both_window_edges():
    key = "a.weird'\\segment.z"
    start = timezone.now()
    sql, params = audit.residency_statement(
        uuid.uuid4(), [key], start, start + audit.HOUR
    )
    assert key not in sql and "weird" not in sql
    assert params["keys"] == [key]
    assert [params[f"seg0_{i}"] for i in range(3)] == key.split(".")
    assert "start_time >= %(start)s AND start_time < %(end)s" in sql
    assert "PREWHERE project_id = %(project)s" in sql
    assert "GROUP BY k" in sql


def test_reads_count_failed_attempts_pace_and_reject_partial_results(monkeypatch):
    too_wide = [[("first",)], [("extra",)]]
    stream = Mock(
        side_effect=[iter(too_wide), SamplingReadCeilingExceeded("synthetic")]
    )
    sleep = Mock()
    monkeypatch.setattr(audit, "stream_query", stream)
    monkeypatch.setattr(audit.time, "sleep", sleep)
    reads = audit.Reads(2, 120)
    with pytest.raises(audit.SamplingPreviewTooLarge):
        reads.rows("SELECT 1", {}, cap=1)
    with pytest.raises(SamplingReadCeilingExceeded):
        reads.rows("SELECT 2", {}, cap=1)
    with pytest.raises(audit.StatementLimit):
        reads.rows("SELECT 3", {}, cap=1)
    assert reads.used == stream.call_count == 2
    sleep.assert_called_once_with(0.12)


@pytest.mark.parametrize(
    "failure,verdict",
    [
        (SamplingValueTooLarge, "WOULD_FAIL_OVERSIZED"),
        (SamplingStatementTooLarge, "SQL_TOO_LARGE"),
        (audit.SamplingPreviewTooLarge, "WOULD_EXCEED_STRATA"),
        (SamplingReadCeilingExceeded, "NEEDS_NARROWER_RUN"),
        (TrajectoryHydrationUnavailable, "CONTENT_UNREADABLE"),
    ],
)
def test_failed_comparison_reports_typed_verdict_not_an_empty_or_successful_forecast(
    monkeypatch, failure, verdict
):
    project = uuid.uuid4()
    key = "input.value.synthetic"
    policy = {
        "mode": "closed",
        "sampling_unit": "attribute",
        "strata": [],
        "group_by": [],
        "unit_attribute": {"key": key, "source": "span"},
    }
    task = SimpleNamespace(
        pk=uuid.uuid4(),
        project_id=project,
        row_type="spans",
        status="pending",
        run_type="historical",
    )
    subject = audit.Subject(task, policy, "one-seed", timezone.now(), None, 2, 0)
    monkeypatch.setattr(audit, "preflight", lambda reads: (subject.snapshot, {}))
    monkeypatch.setattr(audit, "inventory", lambda *args: ([subject], []))
    monkeypatch.setattr(audit, "scan_residency", lambda *args: {0: set()})
    monkeypatch.setattr(audit, "check_statement_sizes", lambda *args: None)
    monkeypatch.setattr(
        audit, "compare", Mock(side_effect=failure("sensitive-fixture-value"))
    )
    out = io.StringIO()
    with pytest.raises(CommandError, match="Incomplete audit"):
        call_command(
            "eval_sampling_overflow_audit",
            "--project-id",
            str(project),
            "--hash-keys",
            stdout=out,
        )
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert "sensitive-fixture-value" not in out.getvalue() and key not in out.getvalue()
    assert lines[-2]["verdicts"] == [verdict]
    assert lines[-2]["expected_evaluations_delta"] is None
    assert lines[-1]["complete"] is False


def test_inventory_classifies_keys_by_the_adapter_overflow_rule(monkeypatch):
    project = uuid.uuid4()
    policy = {
        "mode": "closed",
        "sampling_unit": "span",
        "strata": [],
        "group_by": [
            {"source": "span", "key": "llm.prompt_template.version"},
            {"source": "span", "key": "llm.prompt.0.role"},
        ],
    }
    task = SimpleNamespace(
        pk=uuid.uuid4(),
        project_id=project,
        row_type="spans",
        status="pending",
        run_type="historical",
    )
    subject = audit.Subject(task, policy, "one-seed", timezone.now(), None, 2, 0)
    monkeypatch.setattr(audit, "preflight", lambda reads: (subject.snapshot, {}))
    monkeypatch.setattr(audit, "inventory", lambda *args: ([subject], []))
    monkeypatch.setattr(audit, "scan_residency", lambda *args: {0: set()})
    monkeypatch.setattr(audit, "check_statement_sizes", lambda *args: None)
    monkeypatch.setattr(
        audit, "compare", Mock(side_effect=SamplingReadCeilingExceeded("stop"))
    )
    out = io.StringIO()
    with pytest.raises(CommandError, match="Incomplete audit"):
        call_command(
            "eval_sampling_overflow_audit", "--project-id", str(project), stdout=out
        )
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    [inventory] = [line for line in lines if line["kind"] == "inventory"]
    classes = {key["key"]: key["class"] for key in inventory["keys"]}
    assert classes == {
        "llm.prompt_template.version": "POSSIBLE_OVERFLOW",
        "llm.prompt.0.role": "FORCED_OVERFLOW",
    }


def test_slice_bounds_do_not_sum_non_additive_selection_or_spend(monkeypatch):
    lo = timezone.now() - 3 * audit.DAY
    subject = SimpleNamespace(
        query=lambda _: SimpleNamespace(
            scan_window={
                "start": lo.isoformat(),
                "end": (lo + 2 * audit.DAY).isoformat(),
            }
        ),
        ids={},
        task=SimpleNamespace(row_type="spans"),
    )
    # Two days: 3/5 old units, 4/4 new. A repeated unit might be in both days.
    reads = iter((3, 4, 5, 4))
    monkeypatch.setattr(
        audit,
        "preview_pair",
        lambda *_: [
            {"a": {"eligible_units": n, "eligible_rows": n * 2}}
            for n in (next(reads), next(reads))
        ],
    )
    events = []
    audit.slice_diagnostics(
        None, subject, {}, {}, lambda kind, **data: events.append((kind, data))
    )
    assert events[-1] == (
        "slice_bounds",
        {
            "eligible_rows_delta": 0,
            "old_unit_bounds": [5, 8],
            "new_unit_bounds": [4, 8],
        },
    )
    assert [kind for kind, _ in events] == ["slice", "slice", "slice_bounds"]


def test_hourly_residency_and_cutover_report_collisions_nested_only_and_zero_rows():
    lo = timezone.now()
    policy = {
        "mode": "closed",
        "window": {"start": lo.isoformat(), "end": (lo + 2 * audit.HOUR).isoformat()},
        "sampling_unit": "span",
        "strata": [],
        "group_by": [
            {"source": "span", "key": "flat.key"},
            {"source": "span", "key": "empty"},
        ],
    }
    subject = SimpleNamespace(
        policy=policy, task=SimpleNamespace(project_id=uuid.uuid4())
    )
    reads = Mock()
    reads.rows.return_value = [("flat.key", 2, 1, 1, 0, 9, 1, 0, 1)]
    events = []
    cut = lo + timedelta(minutes=30)
    flags = audit.scan_residency(
        reads,
        [subject, subject],
        {"hourly_residency": True},
        cut,
        lambda kind, **data: events.append((kind, data)),
        audit.digest,
    )
    assert (
        reads.rows.call_count == 3
    )  # same project, keys and windows shared by both cohorts
    assert (
        flags[0]
        == flags[1]
        == {"COLLISION_PRESENT", "NESTED_ONLY_PRESENT", "_OVERFLOW_ROWS"}
    )
    assert (
        len(
            [
                item
                for kind, item in events
                if item["key"] == audit.digest("empty") and item["typed_rows"] == 0
            ]
        )
        == 3
    )
    for call in reads.rows.call_args_list:
        params = call.args[1]
        assert params["end"] - params["start"] <= audit.HOUR
        assert not params["start"] < cut < params["end"]
        assert params["keys"] == ["empty", "flat.key"]


@pytest.mark.parametrize("promoted", ["output.value", SENTINEL_PROMOTED_INPUT_KEY])
@pytest.mark.parametrize(
    "state,compacted,refused",
    [
        (TrajectoryReadState.READY, True, True),
        (TrajectoryReadState.KILLED, True, True),
        (TrajectoryReadState.READY, False, False),
        (TrajectoryReadState.NOT_READY, True, False),
    ],
)
def test_residency_does_not_count_promoted_or_sentinel_keys_while_readable(
    promoted, state, compacted, refused
):
    """On items_v1 rows a promoted content key is moved out of
    attributes_extra and sentinel keys take its place. While the store is
    readable in a scope that can hold such rows, neither key is counted from
    the stored JSON; other keys in the same interval still are."""
    lo = timezone.now() - 2 * audit.HOUR
    policy = {
        "mode": "closed",
        "window": {"start": lo.isoformat(), "end": (lo + audit.HOUR).isoformat()},
        "sampling_unit": "span",
        "strata": [],
        "group_by": [
            {"source": "span", "key": promoted},
            {"source": "span", "key": "tier"},
        ],
    }
    project = uuid.uuid4()
    subjects = [
        SimpleNamespace(policy=p, task=SimpleNamespace(project_id=project))
        for p in (policy, {**policy, "group_by": policy["group_by"][1:]})
    ]
    reads = Mock()
    reads.rows.return_value = []
    events = []
    with pinned_read_state(state), pinned_compacted_scope(compacted):
        flags = audit.scan_residency(
            reads,
            subjects,
            {"hourly_residency": False},
            None,
            lambda kind, **data: events.append((kind, data)),
            audit.digest,
        )
    [call] = reads.rows.call_args_list
    unavailable = [
        data["key"] for kind, data in events if kind == "residency_unavailable"
    ]
    counted = {data["key"] for kind, data in events if kind == "residency"}
    if refused:
        assert call.args[1]["keys"] == ["tier"]
        assert unavailable == [audit.digest(promoted)]
        assert counted == {audit.digest("tier")}
        assert flags[0] == {"CONTENT_UNREADABLE"}
    else:
        assert call.args[1]["keys"] == sorted([promoted, "tier"])
        assert unavailable == []
        assert counted == {audit.digest(promoted), audit.digest("tier")}
        assert flags[0] == set()
    assert flags[1] == set()


def test_promoted_key_reports_content_unreadable_not_a_count_or_a_generic_abort(
    monkeypatch,
):
    clock = timezone.now()
    project = uuid.uuid4()
    subject = audit.Subject(
        SimpleNamespace(
            pk=uuid.uuid4(),
            project_id=project,
            row_type="spans",
            status="pending",
            run_type="historical",
        ),
        {
            "mode": "closed",
            "window": {
                "start": (clock - 2 * audit.HOUR).isoformat(),
                "end": (clock - audit.HOUR).isoformat(),
            },
            "sampling_unit": "span",
            "strata": [],
            "group_by": [{"source": "span", "key": "input.value"}],
        },
        "seed",
        clock,
        None,
        1,
        0,
    )
    stream = Mock(return_value=iter([]))
    compare = Mock(return_value=0.0)
    monkeypatch.setattr(audit, "stream_query", stream)
    monkeypatch.setattr(
        audit, "preflight", lambda _: (clock, {"hourly_residency": False})
    )
    monkeypatch.setattr(audit, "inventory", lambda *args: ([subject], []))
    # SamplingQuery refuses the same key while compiling the statements.
    monkeypatch.setattr(
        audit,
        "check_statement_sizes",
        Mock(
            side_effect=TrajectoryHydrationUnavailable(
                "logical_attribute_unsupported:eval_task_sampling"
            )
        ),
    )
    monkeypatch.setattr(audit, "compare", compare)
    out = io.StringIO()
    with (
        pinned_read_state(TrajectoryReadState.READY),
        pinned_compacted_scope(True),
        pytest.raises(CommandError, match="review the typed verdicts"),
    ):
        call_command(
            "eval_sampling_overflow_audit",
            "--project-id",
            str(project),
            "--sleep-ms",
            "0",
            stdout=out,
        )
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    stream.assert_not_called()
    compare.assert_not_called()
    unavailable = [line for line in lines if line["kind"] == "residency_unavailable"]
    assert [line["key"] for line in unavailable] == ["input.value"]
    assert not [line for line in lines if line["kind"] == "residency"]
    assert lines[-2]["verdicts"] == ["CONTENT_UNREADABLE"]
    assert lines[-2]["expected_evaluations_delta"] is None
    assert lines[-1]["verdict_counts"] == {"CONTENT_UNREADABLE": 1}
    assert lines[-1]["complete"] is False


def test_live_pair_uses_stored_seed_and_one_24_hour_snapshot_without_resolving_marker(
    monkeypatch,
):
    from contextlib import nullcontext

    snap = timezone.now()
    stored = {
        "mode": "live",
        "window": {"start": (snap - 14 * audit.DAY).isoformat()},
        "strata": [],
        "group_by": [],
        "sampling_unit": "span",
    }
    subject = audit.Subject(
        SimpleNamespace(project_id=uuid.uuid4()),
        stored,
        "pinned-seed",
        snap,
        None,
        3,
        0,
    )
    built = []

    def make_statement(query):
        built.append(
            (
                query.version,
                query.params["sp_snapshot"],
                query.params["sp_seed"],
                dict(query.scan_window),
                dict(query.policy),
            )
        )
        return "SELECT 1", {}

    monkeypatch.setattr(audit, "pg_snapshot", nullcontext)
    monkeypatch.setattr(SamplingQuery, "preview", make_statement)
    reads = Mock()
    reads.rows.return_value = []
    marked = {**stored, audit.ATTRIBUTE_SEMANTICS: audit.OVERFLOW_V1}
    assert audit.preview_pair(reads, subject, stored, marked) == ({}, {})
    assert len(built) == 2 and built[0][:4] == built[1][:4]
    assert built[0][:2] == ("pinned-seed", snap)
    assert built[0][3] == {
        "start": (snap - audit.DAY).isoformat(),
        "end": snap.isoformat(),
    }
    assert audit.ATTRIBUTE_SEMANTICS not in built[0][4] and built[1][4] == marked
    assert audit.ATTRIBUTE_SEMANTICS not in stored


def test_clean_recent_residency_cannot_clear_an_older_live_admission(monkeypatch):
    clock = timezone.now()
    project = uuid.uuid4()
    subject = audit.Subject(
        SimpleNamespace(
            pk=uuid.uuid4(),
            project_id=project,
            row_type="spans",
            status="paused",
            run_type="continuous",
        ),
        {
            "mode": "live",
            "window": {"start": (clock - 12 * audit.DAY).isoformat()},
            "sampling_unit": "session",
            "strata": [],
            "group_by": [{"source": "span", "key": "tier"}],
        },
        "seed",
        clock,
        None,
        1,
        0,
    )
    reads = Mock(used=7)
    reads.rows.return_value = []
    monkeypatch.setattr(audit, "Reads", lambda *args: reads)
    monkeypatch.setattr(
        audit, "preflight", lambda _: (clock, {"hourly_residency": False})
    )
    monkeypatch.setattr(audit, "inventory", lambda *args: ([subject], []))
    monkeypatch.setattr(audit, "check_statement_sizes", lambda *args: None)
    monkeypatch.setattr(audit, "compare", lambda *args: 0.0)
    out = io.StringIO()
    with pytest.raises(CommandError, match="Incomplete audit"):
        call_command(
            "eval_sampling_overflow_audit", "--project-id", str(project), stdout=out
        )
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert "ADMISSION_HISTORY_UNMEASURED" in lines[-2]["verdicts"]
    assert "UNAFFECTED" not in lines[-2]["verdicts"]
    assert not lines[-1]["complete"]


def test_size_pages_cover_legal_escaped_bytes_count_and_fallback_seed_templates():
    from tracer.services.eval_tasks.sampling.unit_scope import unit_batches

    pages = dict(
        audit.unit_size_pages(
            {"sampling_unit": "attribute", "missing_id": "row"}, "sessions"
        )
    )
    assert {shape.split("/")[0] for shape in pages} == {
        "attribute",
        "session",
        "attribute+session",
    }
    assert all(list(unit_batches(page)) == [page] for page in pages.values())
    short = pages["attribute/24"]
    assert len(short) == len(set(short)) == audit.BATCH_SIZE
    long = pages[f"attribute/{audit.MAX_UNIT_ID_BYTES}"]
    assert len(long) > 1 and all(
        len(v.encode()) == audit.MAX_UNIT_ID_BYTES for v in long
    )
    assert "'" in long[0] and "\\" in long[-1]
    assert audit.rendered_statement_bytes(
        "SELECT %(page)s, %(page)s", {"page": tuple(long)}
    ) > 3 * sum(map(len, long))


@pytest.mark.django_db
def test_faceted_seed_bound_is_charged_on_the_native_repeated_session_binds(project):
    now = timezone.now()
    raw = {
        "version": 1,
        "mode": "closed",
        "window": {
            "start": (now - timedelta(days=1)).isoformat(),
            "end": now.isoformat(),
        },
        "sampling_unit": "attribute",
        "unit_attribute": {"key": "tier"},
        "missing_id": "row",
        audit.ATTRIBUTE_SEMANTICS: audit.OVERFLOW_V1,
    }
    task = EvalTask(
        project=project,
        row_type="sessions",
        run_type="historical",
        filters={},
        sampling_policy=raw,
    )
    policy, version = task_policy(task, now=now)
    subject = audit.Subject(task, policy, version, now, None, 0, 0)
    actual, upper, blocked = audit.statement_sizes(subject, policy, diagnostic_page=1)
    assert not blocked and actual["current_rows/diagnostic"] < actual["current_rows"]
    assert any(name.startswith("rows_page/attribute+session/") for name in upper)
    assert all(upper[name] >= actual[name] for name in upper)
    assert (
        max(n for name, n in actual.items() if name.startswith("rows_page/session/"))
        > actual["current_rows/diagnostic"]
    )
