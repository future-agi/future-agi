"""Recorded outcomes of production and protected label moves.

Runtime reads are replaced by a fake verdict here; the verdict rule itself is
exercised directly, and the shared comparison reads keep their own ClickHouse
integration tests.
"""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from time import monotonic
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from django.utils import timezone

from accounts.models.workspace import Workspace
from model_hub.models.skills_hub import (
    HubSkill,
    HubSkillLabelConsequence,
    HubSkillLabelEvent,
)
from model_hub.services.skills_hub import consequences, runtime_api
from model_hub.services.skills_hub.consequences import (
    CONSEQUENCE_WINDOW_HOURS,
    COVERAGE_INCOMPLETE,
    FIRST_BACKOFF,
    LOOKBACK,
    MAX_BACKOFF,
    OPEN_RECHECK,
    consequence_outcome,
    consequence_payload,
    due_moves,
    evaluate_due_consequences,
    settle,
)
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.labels import set_label
from model_hub.services.skills_hub.runtime_usage import (
    MAX_PROJECTS,
    MIN_EVALUATED,
    MIN_TRACES,
    counts_verdict,
    regression_verdict,
    verdict_counts,
)
from model_hub.services.skills_hub.v11.types import SkillScope

pytestmark = pytest.mark.django_db
AGENT = ("project", "service", "agent")


def metrics(*, traces=30, failed="0.02", latency=100, evaluated=30, passed="0.9"):
    return {
        "traces": traces,
        "failed_requests": {"rate": failed},
        "latency_ms": {"p95": latency},
        "evals": [{"config_id": "check", "evaluated": evaluated, "pass_rate": passed}],
    }


def outcome(before, after, *, complete):
    result = regression_verdict({AGENT: before}, {AGENT: after}, complete=complete)
    return consequence_outcome(result["verdict"], complete=complete)


@pytest.mark.parametrize(
    "verdict,complete,expected",
    [
        ("worse", True, "regressed"),
        ("better", True, "held"),
        ("no_change", True, "held"),
        ("not_enough_data", True, "insufficient_evidence"),
        ("worse_so_far", False, "regressed"),
        ("watching", False, None),
        # A verdict from the other window state never settles by accident.
        ("worse_so_far", True, None),
        ("worse", False, None),
    ],
)
def test_each_verdict_maps_to_one_outcome(verdict, complete, expected):
    assert consequence_outcome(verdict, complete=complete) == expected


@pytest.mark.parametrize("complete", [True, False])
def test_trace_threshold_gates_any_settled_change(complete):
    assert MIN_TRACES == 30
    worse = {"failed": "0.20"}
    below = outcome(
        metrics(traces=MIN_TRACES - 1),
        metrics(traces=MIN_TRACES - 1, **worse),
        complete=complete,
    )
    at = outcome(
        metrics(traces=MIN_TRACES),
        metrics(traces=MIN_TRACES, **worse),
        complete=complete,
    )
    # Below the threshold a closed window is insufficient and an open one waits.
    assert below == ("insufficient_evidence" if complete else None)
    assert at == "regressed"


def test_evaluation_threshold_gates_an_evaluation_regression():
    assert MIN_EVALUATED == 30
    below = outcome(
        metrics(evaluated=MIN_EVALUATED - 1, passed="0.9"),
        metrics(evaluated=MIN_EVALUATED - 1, passed="0.5"),
        complete=True,
    )
    at = outcome(
        metrics(evaluated=MIN_EVALUATED, passed="0.9"),
        metrics(evaluated=MIN_EVALUATED, passed="0.5"),
        complete=True,
    )
    # Traces are eligible either way, so unchanged requests and latency hold.
    assert below == "held"
    assert at == "regressed"


def config_digest(config):
    return hashlib.sha256(config.encode()).hexdigest()[:16]


def test_the_recorded_trigger_matches_the_live_card_with_two_eval_regressions():
    names = [f"config-{index}" for index in range(10)]
    # Two configs whose id order and digest order disagree.
    early, late = next(
        (first, second)
        for first in names
        for second in names
        if first < second and config_digest(first) > config_digest(second)
    )

    def agent(passed):
        return {
            **metrics(),
            "evals": [
                {"config_id": config, "evaluated": 30, "pass_rate": passed[config]}
                for config in (early, late)
            ],
        }

    other = ("project", "service", "other")
    steady = {early: "0.9", late: "0.9"}
    before = {AGENT: agent(steady), other: agent(steady)}
    # Both configs regress for one agent, only the later one for the other.
    after = {
        AGENT: agent({early: "0.5", late: "0.5"}),
        other: agent({early: "0.9", late: "0.5"}),
    }
    live = regression_verdict(before, after, complete=True)
    recorded = counts_verdict(verdict_counts(live["by_agent"]), complete=True)
    assert live["verdict"] == recorded["verdict"] == "worse"
    assert live["trigger"]["metric"] == f"eval:{late}"
    assert live["trigger"]["agents"] == 2
    assert recorded["trigger"] == {
        "metric": f"eval:{config_digest(late)}",
        "agents": 2,
    }
    summary = {"metric": "eval", "agents": 2}
    assert consequences.trigger_summary(live["trigger"]) == summary
    assert consequences.trigger_summary(recorded["trigger"]) == summary


def verdict(name="worse", *, complete=True, ends_at=None, **extra):
    return {
        "verdict": name,
        "trigger": {
            "metric": "failed_requests",
            "agents": 1,
            "before": [{"agent_key": AGENT, "value": 0.02}],
            "after": [{"agent_key": AGENT, "value": 0.2}],
        }
        if name in {"worse", "worse_so_far"}
        else None,
        "complete": complete,
        "ends_at": ends_at,
        "before_traces": 40,
        "after_traces": 35,
        "agents": 1,
        "truncated": False,
        **extra,
    }


@pytest.fixture
def enabled(settings):
    settings.SKILLS_LABEL_CONSEQUENCES_ENABLED = True


@pytest.fixture
def reads(monkeypatch):
    """Replace the runtime read; `answer` is a value, an exception or a callable."""
    calls = []
    state = {"answer": verdict()}

    def read(**kwargs):
        calls.append(kwargs)
        answer = state["answer"]
        if callable(answer) and not isinstance(answer, type):
            answer = answer(kwargs["event"])
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(runtime_api, "move_consequence_verdict", read)
    return calls, state


@pytest.fixture
def moved(hub_skill, hub_actor, publish_skill, make_skill_files):
    """v1 assigned to production, then production moved to v2."""
    first = publish_skill(hub_skill, labels=["production"]).version
    second = publish_skill(
        hub_skill, files=make_skill_files(hub_skill.name, body="Second contents.")
    ).version
    set_label(skill=hub_skill, actor=hub_actor, name="production", version_number=2)
    event = HubSkillLabelEvent.objects.get(
        skill=hub_skill, label="production", from_version=1, to_version=2
    )
    return hub_skill, first, second, event


def test_disabled_setting_reads_nothing(moved, reads, settings):
    settings.SKILLS_LABEL_CONSEQUENCES_ENABLED = False
    assert evaluate_due_consequences() == {"enabled": False}
    assert reads[0] == []
    # The move is enrolled when written, but nothing is read or recorded.
    row = HubSkillLabelConsequence.objects.get(label_event=moved[3])
    assert row.outcome is None and row.attempts == 0 and row.evaluated_at is None


def test_records_once_and_a_second_run_writes_nothing(moved, reads, enabled):
    skill, _, _, event = moved
    calls, _ = reads
    now = timezone.now()
    first = evaluate_due_consequences(now=now)
    assert first["examined"] == 1 and first["recorded"] == 1
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    assert row.outcome == "regressed" and row.verdict == "worse"
    assert row.window_complete is True and row.window_hours == CONSEQUENCE_WINDOW_HOURS
    assert row.evidence == {
        "before_traces": 40,
        "after_traces": 35,
        "agents": 1,
        "truncated": False,
    }
    # Only the metric kind and agent count are kept: no project, service or
    # agent identity and no per-agent value outlives the project's access.
    assert row.trigger == {"metric": "failed_requests", "agents": 1}
    assert (row.organization_id, row.workspace_id) == (
        skill.organization_id,
        skill.workspace_id,
    )
    second = evaluate_due_consequences(now=now + timedelta(hours=2))
    assert second["examined"] == 0 and second["recorded"] == 0
    assert len(calls) == 1
    assert HubSkillLabelConsequence.objects.count() == 1


def test_a_settled_outcome_is_never_rewritten(moved):
    _, _, _, event = moved
    now = timezone.now()
    assert settle(event, "regressed", verdict("worse"), now=now) is True
    assert settle(event, "held", verdict("no_change"), now=now) is False
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    assert (row.outcome, row.verdict) == ("regressed", "worse")


def test_reads_use_the_skill_own_scope_and_workspace(moved, reads, enabled):
    skill, _, _, event = moved
    calls, _ = reads
    evaluate_due_consequences(now=timezone.now())
    (call,) = calls
    assert call["scope"] == SkillScope(skill.organization_id, skill.workspace_id)
    assert call["workspace"].pk == skill.workspace_id
    assert call["resource"].pk == skill.pk and call["event"].pk == event.pk
    assert call["window_hours"] == CONSEQUENCE_WINDOW_HOURS


def protect(skill, names):
    skill.protected_label_names = names
    skill.save(update_fields=["protected_label_names"])


def canary_move(skill):
    return HubSkillLabelEvent.objects.get(
        skill=skill, label="canary", from_version=1, to_version=2
    )


def test_only_production_and_protected_moves_are_watched(
    moved, hub_actor, enabled, reads
):
    skill, _, _, production_move = moved
    set_label(skill=skill, actor=hub_actor, name="staging", version_number=1)
    set_label(skill=skill, actor=hub_actor, name="staging", version_number=2)
    set_label(skill=skill, actor=hub_actor, name="canary", version_number=1)
    set_label(skill=skill, actor=hub_actor, name="canary", version_number=2)
    now = timezone.now()
    ids = {event.pk for event in due_moves(now, limit=50)}
    # First assignments (no earlier version) and unprotected labels are skipped.
    assert ids == {production_move.pk}
    assert HubSkillLabelConsequence.objects.count() == 1


def test_protecting_a_label_later_does_not_enrol_its_earlier_moves(
    moved, hub_actor, enabled
):
    skill, _, _, production_move = moved
    set_label(skill=skill, actor=hub_actor, name="canary", version_number=1)
    set_label(skill=skill, actor=hub_actor, name="canary", version_number=2)
    protect(skill, ["canary"])
    now = timezone.now()
    assert {event.pk for event in due_moves(now, limit=50)} == {production_move.pk}
    assert not HubSkillLabelConsequence.objects.filter(
        label_event=canary_move(skill)
    ).exists()


def test_a_protected_move_stays_watched_after_protection_is_removed(
    moved, hub_actor, enabled, reads
):
    skill, _, _, production_move = moved
    set_label(skill=skill, actor=hub_actor, name="canary", version_number=1)
    protect(skill, ["canary"])
    # The move is written while canary is protected, through the same locked
    # seam an executed release request uses.
    from django.db import transaction

    from model_hub.selectors.skills_hub import scoped_skill
    from model_hub.services.skills_hub.labels import _set_label_locked

    with transaction.atomic():
        locked = scoped_skill(skill, lock=True)
        _set_label_locked(
            skill=locked, actor=hub_actor, name="canary", version_number=2
        )
    canary = canary_move(skill)
    protect(skill, [])
    now = timezone.now()
    assert {event.pk for event in due_moves(now, limit=50)} == {
        production_move.pk,
        canary.pk,
    }
    # It also stays watched while it is still collecting.
    _, state = reads
    state["answer"] = lambda event: verdict(
        "watching", complete=False, ends_at=now + timedelta(hours=20)
    )
    evaluate_due_consequences(now=now)
    later = now + OPEN_RECHECK
    state["answer"] = lambda event: verdict("worse")
    assert canary.pk in {event.pk for event in due_moves(later, limit=50)}
    evaluate_due_consequences(now=later)
    assert HubSkillLabelConsequence.objects.get(label_event=canary).outcome == (
        "regressed"
    )


def test_unwatched_moves_never_crowd_out_a_due_move(moved, enabled):
    skill, _, _, production_move = moved
    now = timezone.now()
    # Far more unwatched moves than one tick reads, all older than the due one.
    HubSkillLabelEvent.objects.bulk_create(
        [
            HubSkillLabelEvent(
                skill=skill, label="staging", from_version=1, to_version=2
            )
            for _ in range(2500)
        ]
    )
    HubSkillLabelEvent.objects.filter(skill=skill, label="staging").update(
        created_at=now - timedelta(days=1)
    )
    assert [event.pk for event in due_moves(now, limit=1)] == [production_move.pk]


@pytest.fixture
def full_queue(moved):
    skill, _, _, first = moved
    events = HubSkillLabelEvent.objects.bulk_create(
        [
            HubSkillLabelEvent(
                skill=skill,
                label="production",
                from_version=2 - index % 2,
                to_version=1 + index % 2,
            )
            for index in range(100)
        ]
    )
    # Two tied groups behind the original move. Insertion order is neither
    # retry order nor the consequence id order within a group.
    now = timezone.now() + timedelta(seconds=2)
    rows = HubSkillLabelConsequence.objects.bulk_create(
        [
            HubSkillLabelConsequence(
                id=UUID(int=100 - index),
                organization_id=skill.organization_id,
                workspace_id=skill.workspace_id,
                label_event=event,
                window_hours=CONSEQUENCE_WINDOW_HOURS,
                next_attempt_at=now - timedelta(seconds=index % 2),
            )
            for index, event in enumerate(events)
        ]
    )
    ordered = sorted(rows, key=lambda row: (row.next_attempt_at, row.pk))
    return now, [first.pk, *(row.label_event_id for row in ordered)]


@pytest.mark.parametrize("batch_size", [100, 101])
def test_tick_drains_101_due_moves_in_order(full_queue, reads, enabled, batch_size):
    now, expected = full_queue
    calls, _ = reads
    first = evaluate_due_consequences(now=now, batch_size=batch_size)
    assert first["examined"] == first["recorded"] == 100
    assert first["deferred"] == 0
    assert [call["event"].pk for call in calls] == expected[:100]
    assert [event.pk for event in due_moves(now, limit=101)] == expected[100:]

    second = evaluate_due_consequences(now=now, batch_size=batch_size)
    assert second["examined"] == second["recorded"] == 1
    assert [call["event"].pk for call in calls] == expected
    assert HubSkillLabelConsequence.objects.filter(outcome="regressed").count() == 101
    assert due_moves(now, limit=101) == []


def test_tick_starts_at_the_reserve_and_defers_the_unread_tail(
    full_queue, reads, enabled, monkeypatch
):
    now, expected = full_queue
    calls, _ = reads
    # The 90-second tick starts a read with 10 seconds left, but not with 9.
    clock = iter([0, 80, 81])
    monkeypatch.setattr(consequences, "monotonic", clock.__next__)
    result = evaluate_due_consequences(now=now, batch_size=100)
    assert result["examined"] == result["recorded"] == 1
    assert result["deferred"] == 99
    assert [call["deadline"] for call in calls] == [90]
    assert [event.pk for event in due_moves(now, limit=101)] == expected[1:]

    # Both the minimum batch and a request below it resume with one move.
    monkeypatch.setattr(consequences, "monotonic", lambda: 90)
    for size in (0, 1):
        resumed = evaluate_due_consequences(now=now, batch_size=size)
        assert resumed["examined"] == resumed["recorded"] == 1
    assert [call["event"].pk for call in calls] == expected[:3]


def test_lookback_includes_the_eighth_day_but_not_a_microsecond_more(moved):
    event = moved[3]
    cutoff = event.created_at + timedelta(days=8)
    assert [row.pk for row in due_moves(cutoff, limit=1)] == [event.pk]
    assert due_moves(cutoff + timedelta(microseconds=1), limit=1) == []


def test_a_due_retry_is_read_before_newer_moves(moved, hub_actor, enabled):
    skill, _, _, production_move = moved
    now = timezone.now()
    HubSkillLabelConsequence.objects.filter(label_event=production_move).update(
        attempts=3, next_attempt_at=now - timedelta(hours=2)
    )
    set_label(skill=skill, actor=hub_actor, name="production", version_number=1)
    newer = HubSkillLabelEvent.objects.get(
        skill=skill, label="production", from_version=2, to_version=1
    )
    later = now + timedelta(minutes=1)
    assert [event.pk for event in due_moves(later, limit=2)] == [
        production_move.pk,
        newer.pk,
    ]
    assert [event.pk for event in due_moves(later, limit=1)] == [production_move.pk]


def test_removals_old_moves_and_archived_skills_are_not_watched(
    moved, hub_actor, enabled
):
    from model_hub.services.skills_hub.labels import remove_label

    skill, _, _, event = moved
    remove_label(skill=skill, actor=hub_actor, name="production")
    now = timezone.now()
    assert [row.pk for row in due_moves(now, limit=50)] == [event.pk]
    HubSkillLabelEvent.objects.filter(pk=event.pk).update(
        created_at=now - LOOKBACK - timedelta(minutes=1)
    )
    assert due_moves(now, limit=50) == []
    HubSkillLabelEvent.objects.filter(pk=event.pk).update(created_at=now)
    HubSkill.all_objects.filter(pk=skill.pk).update(deleted=True)
    assert due_moves(now, limit=50) == []


def test_a_watching_move_waits_an_hour_before_the_next_read(moved, reads, enabled):
    _, _, _, event = moved
    calls, state = reads
    now = timezone.now()
    state["answer"] = verdict(
        "watching", complete=False, ends_at=now + timedelta(hours=20)
    )
    result = evaluate_due_consequences(now=now)
    assert result["pending"] == 1 and result["recorded"] == 0
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    assert row.outcome is None and row.next_attempt_at == now + OPEN_RECHECK
    # A pending row is private bookkeeping; it is not shown as a consequence.
    assert consequence_payload(HubSkillLabelEvent.objects.get(pk=event.pk)) is None
    assert evaluate_due_consequences(now=now + timedelta(minutes=30))["examined"] == 0
    state["answer"] = verdict("worse_so_far", complete=False)
    later = evaluate_due_consequences(now=now + OPEN_RECHECK)
    assert later["recorded"] == 1 and len(calls) == 2
    row.refresh_from_db()
    assert row.outcome == "regressed" and row.window_complete is False


def test_an_open_window_rechecks_no_later_than_its_end(moved, reads, enabled):
    _, _, _, event = moved
    _, state = reads
    now = timezone.now()
    ends_at = now + timedelta(minutes=10)
    state["answer"] = verdict("watching", complete=False, ends_at=ends_at)
    evaluate_due_consequences(now=now)
    assert HubSkillLabelConsequence.objects.get(label_event=event).next_attempt_at == (
        ends_at
    )


def test_failed_reads_back_off_keep_retrying_and_settle_once_on_recovery(
    moved, reads, enabled
):
    _, _, _, event = moved
    calls, state = reads
    state["answer"] = SkillsHubError(
        "runtime_read_unavailable", "Runtime data is unavailable.", status=503
    )
    now = timezone.now()
    first = evaluate_due_consequences(now=now)
    assert first["failed"] == 1 and first["recorded"] == 0
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    assert row.outcome is None and row.attempts == 1
    assert row.last_error_code == "runtime_read_unavailable"
    assert row.next_attempt_at == now + FIRST_BACKOFF
    assert evaluate_due_consequences(now=now + timedelta(minutes=5))["examined"] == 0
    # A long outage: more tries than any fixed limit, inside the lookback.
    clock = now
    for _ in range(12):
        row.refresh_from_db()
        clock = row.next_attempt_at
        evaluate_due_consequences(now=clock)
    row.refresh_from_db()
    assert row.attempts == 13 and row.outcome is None
    assert row.abandoned_at is None
    assert row.next_attempt_at == clock + MAX_BACKOFF
    assert clock + MAX_BACKOFF < event.created_at + LOOKBACK
    # Telemetry recovers: the closed window settles exactly once.
    state["answer"] = verdict("no_change")
    recovered = evaluate_due_consequences(now=row.next_attempt_at)
    assert recovered["recorded"] == 1
    row.refresh_from_db()
    assert row.outcome == "held" and row.last_error_code == ""
    reads_before = len(calls)
    later = row.evaluated_at + timedelta(hours=7)
    assert evaluate_due_consequences(now=later)["examined"] == 0
    assert len(calls) == reads_before


@pytest.mark.parametrize("prior_attempts", [4, 10, 39])
def test_read_backoff_caps_interval_and_exponent(moved, reads, enabled, prior_attempts):
    # Failures 5/6 cross the interval ceiling, 11/12 cross the exponent
    # ceiling, and 40 would overflow a timedelta without the exponent bound.
    row = HubSkillLabelConsequence.objects.get(label_event=moved[3])
    row.attempts = prior_attempts
    row.save(update_fields=["attempts"])
    calls, state = reads
    now = timezone.now()
    assert MAX_BACKOFF == timedelta(hours=6)
    for offset in (1, 2):
        attempt = prior_attempts + offset
        code = "e" * (63 + offset)
        state["answer"] = SkillsHubError(code, "Unavailable.", status=503)
        result = evaluate_due_consequences(now=now)
        assert result["examined"] == result["failed"] == 1
        row.refresh_from_db()
        assert row.attempts == attempt and row.last_error_code == "e" * 64
        assert row.outcome is None and row.abandoned_at is None
        delay = timedelta(hours=4) if attempt == 5 else MAX_BACKOFF
        assert row.next_attempt_at == now + delay
        now = row.next_attempt_at
    assert len(calls) == 2


def test_one_failing_move_does_not_block_the_batch(
    moved,
    reads,
    enabled,
    organization,
    workspace,
    actor_for_workspace,
    publish_skill,
    make_skill_files,
):
    from model_hub.services.skills_hub.versions import create_skill

    _, _, _, failing = moved
    author = actor_for_workspace(workspace)
    other = create_skill(
        organization=organization,
        workspace=workspace,
        actor=author,
        name="billing-help",
        description="Use when a billing request needs a clear and verifiable next step.",
        tags=[],
    )
    other.protected_label_names = []
    other.save(update_fields=["protected_label_names"])
    publish_skill(other, labels=["production"], actor=author)
    publish_skill(
        other,
        files=make_skill_files(other.name, body="Changed billing steps."),
        actor=author,
    )
    set_label(skill=other, actor=author, name="production", version_number=2)
    healthy = HubSkillLabelEvent.objects.get(skill=other, from_version=1, to_version=2)
    _, state = reads
    state["answer"] = lambda event: (
        RuntimeError(f"unavailable {uuid4()}")
        if event.pk == failing.pk
        else verdict("no_change")
    )
    result = evaluate_due_consequences(now=timezone.now())
    assert result["examined"] == 2
    assert result["failed"] == 1 and result["recorded"] == 1
    assert HubSkillLabelConsequence.objects.get(label_event=healthy).outcome == "held"
    failed = HubSkillLabelConsequence.objects.get(label_event=failing)
    assert failed.outcome is None and failed.last_error_code == "runtime_error"


def test_a_move_in_an_inactive_workspace_is_abandoned_without_a_read(
    moved, reads, enabled
):
    skill, _, _, event = moved
    calls, _ = reads
    Workspace.no_workspace_objects.filter(pk=skill.workspace_id).update(is_active=False)
    now = timezone.now()
    result = evaluate_due_consequences(now=now)
    assert result["examined"] == 1 and result["abandoned"] == 1
    assert result["recorded"] == result["failed"] == result["pending"] == 0
    assert calls == []
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    assert row.outcome is None and row.abandoned_at == now
    assert row.last_error_code == "workspace_inactive"
    # An abandoned move is never due again.
    assert due_moves(now + timedelta(hours=1), limit=50) == []


def test_comparison_facts_refuse_a_resource_outside_their_scope(moved, workspace):
    skill = moved[0]
    with pytest.raises(SkillsHubError) as error:
        runtime_api.RuntimeFacts(
            scope=SkillScope(skill.organization_id, uuid4()),
            resource=skill,
            workspace=workspace,
            query={"resource_id": str(skill.pk), "kind": "skill"},
        )
    assert error.value.status == 404
    with pytest.raises(ValueError):
        runtime_api.RuntimeFacts(
            workspace=workspace,
            query={"resource_id": str(skill.pk), "kind": "skill"},
        )


def test_an_explicit_project_batch_loads_only_its_projects(
    moved, organization, workspace
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from tracer.models.project import Project

    skill = moved[0]
    rows = [
        Project.objects.create(
            organization=organization,
            workspace=workspace,
            name=f"Batch project {index}",
            trace_type="observe",
            model_type="GenerativeLLM",
        )
        for index in range(3)
    ]
    wanted = sorted(str(row.pk) for row in rows[:2])
    unrequested = rows[2].pk
    scope = SkillScope(skill.organization_id, skill.workspace_id)
    query = {"resource_id": str(skill.pk), "kind": "skill", "project_ids": wanted}
    # No ClickHouse read happens in the constructor; a stand-in session keeps
    # the test off any analytics client while the project query stays real.
    session = SimpleNamespace()
    with CaptureQueriesContext(connection) as captured:
        facts = runtime_api.RuntimeFacts(
            scope=scope,
            resource=skill,
            workspace=workspace,
            query=query,
            session=session,
        )
    assert sorted(facts.projects) == wanted
    table = Project._meta.db_table
    project_sql = [
        item["sql"] for item in captured.captured_queries if table in item["sql"]
    ]
    assert len(project_sql) == 1
    (sql,) = project_sql
    # The catalogue read itself is limited to the requested ids.
    assert " IN " in sql
    for pk in (UUID(value) for value in wanted):
        assert str(pk) in sql or pk.hex in sql
    assert str(unrequested) not in sql and unrequested.hex not in sql
    # An id outside the authorized catalogue is still refused.
    with pytest.raises(SkillsHubError) as error:
        runtime_api.RuntimeFacts(
            scope=scope,
            resource=skill,
            workspace=workspace,
            query={**query, "project_ids": [*wanted, str(uuid4())]},
            session=session,
        )
    assert (error.value.code, error.value.status) == ("project_not_readable", 403)


def test_history_shows_only_settled_consequences(moved, user, organization, workspace):
    from django.urls import resolve
    from rest_framework.test import APIRequestFactory, force_authenticate

    skill, _, _, event = moved
    url = f"/model-hub/skills/{skill.pk}/labels/history/"

    def history():
        request = APIRequestFactory().get(url, {"label": "production"})
        force_authenticate(request, user=user)
        request.organization, request.workspace = organization, workspace
        match = resolve(url)
        response = match.func(request, **match.kwargs)
        assert response.status_code == 200, response.data
        return {row["event_id"]: row for row in response.data["result"]["results"]}

    # The move was enrolled when written; a pending row is not shown.
    assert HubSkillLabelConsequence.objects.get(label_event=event).outcome is None
    assert history()[str(event.pk)]["consequence"] is None
    settle(event, "regressed", verdict("worse"), now=timezone.now())
    rows = history()
    consequence = rows[str(event.pk)]["consequence"]
    assert consequence["outcome"] == "regressed"
    assert consequence["evidence"]["agents"] == 1
    assert consequence["trigger"] == {"metric": "failed_requests", "agents": 1}
    assert all(
        row["consequence"] is None for key, row in rows.items() if key != str(event.pk)
    )


def test_a_stored_outcome_keeps_no_project_identity_or_eval_config():
    trigger = {
        "metric": f"eval:{uuid4()}",
        "agents": 2,
        "before": [{"agent_key": ["project", "service", "agent"], "value": 0.9}],
        "after": [{"agent_key": ["project", "service", "agent"], "value": 0.5}],
    }
    assert consequences.trigger_summary(trigger) == {"metric": "eval", "agents": 2}
    assert consequences.trigger_summary(None) is None


@pytest.mark.parametrize("name", ["no_change", "not_enough_data"])
def test_an_unread_project_keeps_held_and_insufficient_unsettled(
    moved, reads, enabled, name
):
    _, _, _, event = moved
    _, state = reads
    now = timezone.now()
    state["answer"] = verdict(name, truncated=True)
    result = evaluate_due_consequences(now=now)
    assert result["incomplete"] == 1 and result["recorded"] == 0
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    assert row.outcome is None and row.last_error_code == COVERAGE_INCOMPLETE
    assert row.evidence["truncated"] is True
    assert row.next_attempt_at == now + OPEN_RECHECK
    assert consequence_payload(HubSkillLabelEvent.objects.get(pk=event.pk)) is None
    # Once every project is read, the same move settles.
    state["answer"] = verdict(name)
    assert evaluate_due_consequences(now=now + OPEN_RECHECK)["recorded"] == 1


def test_a_regression_in_the_projects_read_still_settles(moved, reads, enabled):
    _, _, _, event = moved
    _, state = reads
    state["answer"] = verdict("worse", truncated=True)
    assert evaluate_due_consequences(now=timezone.now())["recorded"] == 1
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    assert row.outcome == "regressed" and row.evidence["truncated"] is True


@pytest.fixture
def batched_reads(monkeypatch):
    """Fake project listing and per-batch facts for move_consequence_verdict.

    Each project has one agent with enough traces; `worse` names the projects
    whose agent got worse after the move.
    """
    state = {"projects": [], "worse": set(), "batches": [], "windows": set()}

    class Projects:
        def __init__(self, ids):
            self.ids = list(ids)

        def filter(self, *, pk__gt):
            return Projects(value for value in self.ids if value > pk__gt)

        def values_list(self, *args, flat=False):
            return list(self.ids)

    class Facts:
        def __init__(self, *, query, **kwargs):
            self.project_ids = query["project_ids"]
            self.truncated = False

        def read(self, start, end):
            state["windows"].add((start, end))
            return self

    def cohorts(before, after, *, event, resource, complete):
        state["batches"].append(list(before.project_ids))
        keys = [(project, "service", "agent") for project in before.project_ids]
        return SimpleNamespace(
            old_metrics={key: metrics() for key in keys},
            new_metrics={
                key: metrics(failed="0.20" if key[0] in state["worse"] else "0.02")
                for key in keys
            },
            pooled_before={"traces": 30 * len(keys)},
            pooled_after={"traces": 30 * len(keys)},
            common=set(keys),
        )

    monkeypatch.setattr(
        runtime_api, "projects_in_scope", lambda **_: Projects(state["projects"])
    )
    monkeypatch.setattr(runtime_api, "RuntimeFacts", Facts)
    monkeypatch.setattr(runtime_api, "move_cohorts", cohorts)
    monkeypatch.setattr(runtime_api, "RuntimeReadSession", lambda *a, **k: None)
    monkeypatch.setattr(runtime_api, "V2AnalyticsQueryService", lambda: None)
    return state


def judge(moved, workspace, **kwargs):
    skill, _, _, event = moved
    return runtime_api.move_consequence_verdict(
        scope=SkillScope(skill.organization_id, skill.workspace_id),
        workspace=workspace,
        resource=skill,
        event=event,
        now=event.created_at + timedelta(hours=CONSEQUENCE_WINDOW_HOURS + 1),
        window_hours=CONSEQUENCE_WINDOW_HOURS,
        **kwargs,
    )


def test_every_project_is_judged_including_one_past_the_first_batch(
    moved, workspace, batched_reads
):
    projects = [f"project-{index:03d}" for index in range(MAX_PROJECTS + 1)]
    batched_reads["projects"] = projects
    # Only the 51st project regressed.
    batched_reads["worse"] = {projects[MAX_PROJECTS]}
    result = judge(moved, workspace)
    assert [len(batch) for batch in batched_reads["batches"]] == [MAX_PROJECTS, 1]
    assert result["verdict"] == "worse" and result["truncated"] is False
    assert result["agents"] == MAX_PROJECTS + 1
    assert result["trigger"]["agents"] == 1


def test_projects_beyond_the_batch_cap_mark_the_read_incomplete(
    moved, workspace, batched_reads
):
    cap = MAX_PROJECTS * runtime_api.CONSEQUENCE_PROJECT_BATCHES
    projects = [f"project-{index:05d}" for index in range(cap + 1)]
    batched_reads["projects"] = projects
    result = judge(moved, workspace)
    assert sum(len(batch) for batch in batched_reads["batches"]) == cap
    assert result["verdict"] == "no_change" and result["truncated"] is True
    # The next call resumes after the last project read.
    assert result["finished"] is False and result["after_project"] == projects[cap - 1]


def test_a_spent_tick_deadline_marks_the_read_incomplete(
    moved, workspace, batched_reads
):
    batched_reads["projects"] = ["project-1"]
    result = judge(moved, workspace, deadline=monotonic() - 1)
    assert batched_reads["batches"] == []
    assert result["truncated"] is True
    assert result["finished"] is False and result["after_project"] is None


@pytest.mark.parametrize("count", [1000, 1001])
def test_closed_window_settles_only_after_the_last_project(
    moved, batched_reads, enabled, count
):
    event = moved[3]
    projects = [f"project-{index:04d}" for index in range(count)]
    batched_reads["projects"] = projects
    end = event.created_at + timedelta(hours=24)
    result = evaluate_due_consequences(now=end)
    assert [len(batch) for batch in batched_reads["batches"]] == [50] * 20
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    if count == 1001:
        assert result["incomplete"] == 1 and result["recorded"] == 0
        assert row.outcome is None and row.scan["after"] == projects[999]
        result = evaluate_due_consequences(now=end + timedelta(seconds=1))
        row.refresh_from_db()
    assert result["recorded"] == 1 and row.outcome == "held"
    assert row.window_complete and row.window_hours == 24
    assert row.evidence["agents"] == count and row.scan == {}
    assert [pk for batch in batched_reads["batches"] for pk in batch] == projects


def test_tick_deadline_stops_between_project_batches_and_resumes(
    moved, batched_reads, enabled, monkeypatch
):
    event = moved[3]
    projects = [f"project-{index:03d}" for index in range(51)]
    batched_reads["projects"] = projects
    batched_reads["worse"] = {projects[-1]}
    now = event.created_at + timedelta(hours=1)
    monkeypatch.setattr(consequences, "monotonic", lambda: 0)
    monkeypatch.setattr(runtime_api, "monotonic", iter([89, 90, 91]).__next__)
    first = evaluate_due_consequences(now=now)
    assert first["incomplete"] == 1 and first["recorded"] == 0
    assert batched_reads["batches"] == [projects[:50]]
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    assert row.scan["after"] == projects[49] and row.next_attempt_at == now

    monkeypatch.setattr(consequences, "monotonic", lambda: 90)
    second = evaluate_due_consequences(now=now + timedelta(minutes=1))
    assert second["recorded"] == 1
    assert batched_reads["batches"] == [projects[:50], projects[50:]]
    assert len(batched_reads["windows"]) == 2
    row.refresh_from_db()
    assert row.outcome == "regressed" and row.evidence["agents"] == 51


@pytest.fixture
def small_ticks(monkeypatch):
    """Two projects per batch and two batches per tick, so scans span ticks."""
    from model_hub.services.skills_hub import runtime_usage

    # MAX_PROJECTS is bound by name in both modules.
    monkeypatch.setattr(runtime_api, "MAX_PROJECTS", 2)
    monkeypatch.setattr(runtime_usage, "MAX_PROJECTS", 2)
    monkeypatch.setattr(runtime_api, "CONSEQUENCE_PROJECT_BATCHES", 2)


def test_a_regression_past_the_first_tick_cap_settles_on_the_next_tick(
    moved, batched_reads, small_ticks, enabled
):
    _, _, _, event = moved
    projects = [f"project-{index}" for index in range(5)]
    batched_reads["projects"] = projects
    # Only the fifth project regressed; the first tick reads four.
    batched_reads["worse"] = {projects[-1]}
    # The window is still open, so an unpinned second tick would read a
    # longer after-window than the first.
    now = event.created_at + timedelta(hours=2)
    first = evaluate_due_consequences(now=now)
    assert first["incomplete"] == 1 and first["recorded"] == 0
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    assert row.outcome is None and row.last_error_code == COVERAGE_INCOMPLETE
    assert row.next_attempt_at == now
    assert row.scan["after"] == projects[3]
    # The stored scan keeps metric names and numbers, never a project,
    # service or agent identity.
    counts = row.scan["counts"]
    assert set(counts) == {
        "worse",
        "better",
        "eligible",
        "before_traces",
        "after_traces",
        "agents",
    }
    assert counts["worse"] == {} and counts["agents"] == 4
    assert consequence_payload(HubSkillLabelEvent.objects.get(pk=event.pk)) is None
    second = evaluate_due_consequences(now=now + timedelta(minutes=1))
    assert second["recorded"] == 1
    assert batched_reads["batches"] == [projects[0:2], projects[2:4], projects[4:5]]
    # Every batch of the scan read the same before and after windows.
    assert len(batched_reads["windows"]) == 2
    row.refresh_from_db()
    assert row.outcome == "regressed" and row.scan == {}
    assert row.trigger == {"metric": "failed_requests", "agents": 1}
    assert row.evidence["agents"] == 5 and row.evidence["truncated"] is False


def test_a_held_outcome_waits_for_the_final_batch(
    moved, batched_reads, small_ticks, enabled
):
    _, _, _, event = moved
    projects = [f"project-{index}" for index in range(9)]
    batched_reads["projects"] = projects
    clock = event.created_at + timedelta(hours=CONSEQUENCE_WINDOW_HOURS + 1)
    for _ in range(2):
        result = evaluate_due_consequences(now=clock)
        assert result["incomplete"] == 1 and result["recorded"] == 0
        row = HubSkillLabelConsequence.objects.get(label_event=event)
        assert row.outcome is None and row.last_error_code == COVERAGE_INCOMPLETE
        clock += timedelta(minutes=1)
    final = evaluate_due_consequences(now=clock)
    assert final["recorded"] == 1
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    assert row.outcome == "held" and row.scan == {}
    assert row.evidence["agents"] == 9 and row.evidence["truncated"] is False
    # Each project was read exactly once across the three ticks.
    read = [project for batch in batched_reads["batches"] for project in batch]
    assert read == projects


def test_a_scan_over_several_calls_reaches_the_single_pass_verdict(
    moved, workspace, batched_reads, monkeypatch
):
    projects = [f"project-{index:02d}" for index in range(7)]
    batched_reads["projects"] = projects
    batched_reads["worse"] = {projects[1], projects[6]}
    single = judge(moved, workspace)
    assert single["finished"] is True
    monkeypatch.setattr(runtime_api, "MAX_PROJECTS", 2)
    monkeypatch.setattr(runtime_api, "CONSEQUENCE_PROJECT_BATCHES", 2)
    first = judge(moved, workspace)
    assert first["finished"] is False
    second = judge(
        moved,
        workspace,
        after_project=first["after_project"],
        counts=first["counts"],
    )
    assert second["finished"] is True
    for key in ("verdict", "trigger", "before_traces", "after_traces", "agents"):
        assert second[key] == single[key], key
    assert single["trigger"] == {"metric": "failed_requests", "agents": 2}


def stored_scan(now, after="project-3"):
    return {
        "as_of": now.isoformat(),
        "after": after,
        "counts": {
            "worse": {},
            "better": {},
            "eligible": True,
            "before_traces": 120,
            "after_traces": 120,
            "agents": 4,
        },
    }


def stored(event):
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    return {
        "outcome": row.outcome,
        "verdict": row.verdict,
        "scan": row.scan,
        "evidence": row.evidence,
        "next_attempt_at": row.next_attempt_at,
        "last_error_code": row.last_error_code,
        "evaluated_at": row.evaluated_at,
    }


def test_a_write_for_a_scan_this_run_did_not_resume_changes_nothing(moved):
    _, _, _, event = moved
    now = timezone.now()
    scan = stored_scan(now)
    HubSkillLabelConsequence.objects.filter(label_event=event).update(
        scan=scan, last_error_code=COVERAGE_INCOMPLETE
    )
    before = stored(event)
    assert before["scan"] == scan
    # Each write below comes from a run that started with no stored scan.
    settled = settle(event, "regressed", verdict("worse"), now=now, expected_scan={})
    assert settled is False
    progress = verdict(
        "no_change",
        finished=False,
        after_project="project-9",
        counts={"worse": {}, "better": {}, "eligible": True, "agents": 9},
    )
    recorded = consequences._record_progress(
        event, progress, now=now, as_of=now, expected_scan={}
    )
    assert recorded is False
    consequences._record_pending(
        event, verdict("watching", complete=False), now=now, expected_scan={}
    )
    assert stored(event) == before
    # The run that resumed the stored scan still writes.
    recorded = consequences._record_progress(
        event, progress, now=now, as_of=now, expected_scan=scan
    )
    assert recorded is True
    assert stored(event)["scan"]["after"] == "project-9"


@pytest.mark.parametrize(
    "answer",
    [
        verdict("worse"),
        verdict("no_change"),
        verdict("watching", complete=False),
        verdict("no_change", finished=False, after_project="project-1", counts={}),
    ],
)
def test_a_tick_overlapped_by_another_keeps_the_other_ticks_scan(
    moved, reads, enabled, answer
):
    _, _, _, event = moved
    _, state = reads
    now = timezone.now()
    concurrent = stored_scan(now, after="project-7")

    def overlapped(read_event):
        # Another tick stores its scan while this one is still reading.
        HubSkillLabelConsequence.objects.filter(label_event=read_event).update(
            scan=concurrent
        )
        return answer

    state["answer"] = overlapped
    result = evaluate_due_consequences(now=now)
    assert result["examined"] == 1 and result["recorded"] == 0
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    assert row.outcome is None and row.evaluated_at is None
    assert row.scan == concurrent


@pytest.mark.django_db(transaction=True)
def test_concurrent_ticks_can_read_the_same_move_but_only_settle_it_once(
    moved, reads, enabled
):
    from django.db import close_old_connections, connection

    event = moved[3]
    calls, state = reads
    ready = Barrier(2)
    now = timezone.now()

    def overlapping_read(event):
        ready.wait(timeout=10)
        return verdict()

    def tick():
        close_old_connections()
        try:
            return evaluate_due_consequences(now=now)
        finally:
            connection.close()

    state["answer"] = overlapping_read
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(tick) for _ in range(2)]
        results = [future.result(timeout=30) for future in futures]
    assert [call["event"].pk for call in calls] == [event.pk, event.pk]
    assert all(result["examined"] == 1 and result["failed"] == 0 for result in results)
    assert sorted(result["recorded"] for result in results) == [0, 1]
    row = HubSkillLabelConsequence.objects.get(label_event=event)
    assert row.outcome == "regressed" and row.next_attempt_at is None


def test_module_constants_bound_the_schedule():
    assert consequences.LOOKBACK > timedelta(hours=CONSEQUENCE_WINDOW_HOURS)
    assert consequences.MAX_BACKOFF < consequences.LOOKBACK
    # One tick stays inside the activity's 120 s limit.
    assert consequences.TICK_BUDGET_SECONDS + consequences.BATCH_RESERVE_SECONDS < 120
