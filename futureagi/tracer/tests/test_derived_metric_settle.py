"""The settle state machine, and its queue in the store."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import MethodType, SimpleNamespace
from uuid import uuid4

import pytest

from tracer.services.derived_metrics.changes import (
    BudgetedStore,
    MetricChangeReadError,
    MetricReadBudget,
    UnitKey,
    ns,
)
from tracer.services.derived_metrics.settle import (
    UnitSnapshot,
    UnitState,
    committed_unit_states,
    evaluate_settle,
    settle_due_page,
)
from tracer.services.derived_metrics.storage import UNIT_STATE
from tracer.tests._metric_store import RecordingStore

pytestmark = pytest.mark.unit
NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)
KEY = UnitKey("conversation", "session-a")
ARRIVAL = NOW - timedelta(minutes=30)


def snapshot(*, key=KEY, arrival=ARRIVAL, **kwargs):
    return UnitSnapshot(key, ns(arrival), NOW - timedelta(days=30), **kwargs)


def evaluate(value=None, *, previous=None, now=NOW, minutes=30):
    return evaluate_settle(
        value or snapshot(), previous=previous, now=now, settle_minutes=minutes
    )


@pytest.mark.parametrize(
    "seconds,expected", [(-1, "open"), (0, "settled"), (1, "settled")]
)
def test_idle_threshold_is_inclusive(seconds, expected):
    result = evaluate(now=NOW + timedelta(seconds=seconds))
    assert result.status == expected
    assert result.state.is_deleted == (expected == "settled")
    assert result.state.due_at == NOW
    assert result.settled_at == (
        NOW + timedelta(seconds=seconds) if expected == "settled" else None
    )


@pytest.mark.parametrize("ended", [False, True])
def test_trace_requires_ended_root_even_after_a_long_outage(ended):
    value = snapshot(key=UnitKey("trace", "trace-a"), root_ended=ended)
    result = evaluate(value, now=NOW + timedelta(days=4))
    assert result.status == ("settled" if ended else "open")


@pytest.mark.parametrize("ended", [False, True])
def test_span_settles_on_end_not_idle_timer(ended):
    result = evaluate(
        snapshot(key=UnitKey("span", "span-a"), arrival=NOW, span_ended=ended)
    )
    assert result.status == ("settled" if ended else "open")


def test_renewed_arrival_prevents_premature_settle_and_moves_due():
    previous = evaluate(now=NOW - timedelta(seconds=1)).state
    result = evaluate(snapshot(arrival=NOW), previous=previous)
    assert result.status == "open"
    assert result.state.last_arrival_ns == ns(NOW)
    assert result.state.due_at == NOW + timedelta(minutes=30)


def test_reopen_resettle_and_repeated_ticks_do_not_resurrect_tombstone():
    settled = evaluate().state
    assert evaluate(previous=settled, now=NOW + timedelta(days=7)) is None
    reopened = evaluate(snapshot(arrival=NOW), previous=settled)
    assert reopened.status == "open" and reopened.state.reopened
    assert not reopened.state.is_deleted
    assert evaluate(snapshot(arrival=NOW), previous=reopened.state) is None
    resettled = evaluate(
        snapshot(arrival=NOW), previous=reopened.state, now=NOW + timedelta(minutes=30)
    )
    assert resettled.status == "settled" and resettled.state.reopened
    assert (
        evaluate(
            snapshot(arrival=NOW),
            previous=resettled.state,
            now=NOW + timedelta(days=10),
        )
        is None
    )


def test_missing_source_publishes_queue_tombstone_and_value_deletion():
    opened = evaluate(snapshot(arrival=NOW)).state
    result = evaluate(snapshot(exists=False), previous=opened)
    assert result.status == "deleted" and result.state.is_deleted
    assert result.state.last_arrival_ns == opened.last_arrival_ns
    assert result.settled_at is None
    assert evaluate(snapshot(exists=False), previous=result.state) is None


def test_lower_source_arrival_keeps_the_committed_arrival_as_a_floor():
    # A lagging replica (or a deleted newest span) reports an older arrival.
    # The committed arrival still decides due_at; nothing raises or settles early.
    previous = evaluate(snapshot(arrival=NOW)).state
    assert evaluate(snapshot(), previous=previous) is None
    later = evaluate(snapshot(), previous=previous, now=NOW + timedelta(minutes=29))
    assert later is None
    due = evaluate(snapshot(), previous=previous, now=NOW + timedelta(minutes=30))
    assert due.status == "settled"
    assert due.state.last_arrival_ns == ns(NOW)
    assert due.state.due_at == NOW + timedelta(minutes=30)


def test_deleting_the_newest_span_does_not_stall_or_reopen_a_unit():
    newest = NOW - timedelta(minutes=5)
    opened = evaluate(snapshot(arrival=newest)).state
    assert opened.due_at == newest + timedelta(minutes=30)
    # The writer's live-span arrival now comes from the older span only.
    after_delete = snapshot(arrival=NOW - timedelta(hours=2))
    assert evaluate(after_delete, previous=opened) is None
    settled = evaluate(
        after_delete, previous=opened, now=newest + timedelta(minutes=30)
    )
    assert settled.status == "settled" and not settled.state.reopened
    assert (
        evaluate(after_delete, previous=settled.state, now=NOW + timedelta(days=2))
        is None
    )


@pytest.mark.parametrize("minutes", [0, -1, 1441])
def test_invalid_settle_minutes_rejected(minutes):
    with pytest.raises(ValueError):
        evaluate(minutes=minutes)


def test_mismatched_source_key_rejected():
    previous = evaluate().state
    with pytest.raises(ValueError, match="keys differ"):
        evaluate(snapshot(key=UnitKey("conversation", "other")), previous=previous)


class Queue:
    """The stored queue of a project of its own, and what a manifest commits."""

    def __init__(self, *states):
        self.org, self.project = uuid4(), uuid4()
        self.store = RecordingStore()
        self.committed, self.version = [], 0
        if states:
            self.put(*states)

    def put(self, *states, committed=True):
        """One more attempt with these states."""
        attempt, generation = uuid4(), len(self.committed) + 1
        rows = []
        for state in states:
            self.version += 1
            stamp = {
                "org_id": self.org,
                "project_id": self.project,
                "generation": generation,
                "attempt_id": attempt,
                "_version": self.version,
            }
            rows.append({**state.payload(), **stamp})
        self.store.insert_logical(UNIT_STATE, rows)
        if committed:
            self.committed.append((generation, attempt))

    @property
    def scope(self):
        committed = list(self.committed)
        manifest = SimpleNamespace(
            project_id=self.project,
            checkpoint_attempt_id=None,
            allowed_attempts=lambda: committed,
        )
        return (self.store, manifest), {"org_id": self.org, "project_id": self.project}


def due(queue, **kwargs):
    args, scope = queue.scope
    return settle_due_page(*args, **scope, now=NOW, settle_minutes=30, **kwargs)


def state(key=KEY, **kwargs):
    return UnitState(key, ns(ARRIVAL), NOW - timedelta(days=30), NOW, **kwargs)


def test_only_the_newest_committed_state_of_a_unit_makes_it_due():
    settled, renewed, aborted = (UnitKey("conversation", v) for v in ("b", "c", "d"))
    # Every unit was due once.
    queue = Queue(state(), state(settled), state(renewed))
    queue.put(
        state(settled, is_deleted=True),
        replace(state(renewed), due_at=NOW + timedelta(minutes=1)),
    )
    queue.put(state(aborted), committed=False)
    seen = []

    def load(keys):
        seen.extend(keys)
        return {KEY: snapshot()}

    page = due(queue, load_latest=load)
    assert seen == [KEY]
    assert [(u.state.key, u.status) for u in page.updates] == [(KEY, "settled")]


def test_due_units_of_every_level_fill_one_page():
    keys = [
        UnitKey(level, f"{level}-{i}")
        for level in ("conversation", "span", "trace")
        for i in range(2)
    ]
    queue = Queue(*map(state, keys))

    def load(asked):
        return {k: snapshot(key=k, root_ended=True, span_ended=True) for k in asked}

    page = due(queue, load_latest=load)
    assert [u.state.key for u in page.updates] == keys and page.exhausted
    first = due(queue, load_latest=load, page_size=3)
    assert [u.state.key for u in first.updates] == keys[:3] and not first.exhausted
    rest = due(queue, load_latest=load, page_size=4, after=first.after)
    assert [u.state.key for u in rest.updates] == keys[3:] and rest.exhausted


def test_fresh_arrival_from_loader_reschedules_a_verified_due_unit():
    page = due(Queue(state()), load_latest=lambda keys: {KEY: snapshot(arrival=NOW)})
    assert page.updates[0].status == "open"
    assert page.updates[0].state.due_at == NOW + timedelta(minutes=30)


def test_all_overdue_units_are_drained_after_outage_in_finite_pages():
    keys = [UnitKey("conversation", f"unit-{i}") for i in range(7)]
    states = [replace(state(k), due_at=NOW - timedelta(days=9)) for k in keys]
    queue = Queue(*states)
    after, settled, pages = None, [], 0
    while True:
        page = due(
            queue,
            load_latest=lambda ids: {k: snapshot(key=k) for k in ids},
            after=after,
            page_size=2,
        )
        settled.extend(u.state.key for u in page.updates)
        pages += 1
        if page.exhausted:
            break
        after = page.after
    assert pages == 4 and settled == keys
    queue.put(*(replace(s, is_deleted=True) for s in states))
    again = due(queue, load_latest=lambda ids: pytest.fail("must not load tombstones"))
    assert again.updates == () and again.exhausted


@pytest.mark.parametrize("failure", ["missing", "wrong_key"])
def test_loader_must_prove_every_due_unit(failure):
    result = (
        {}
        if failure == "missing"
        else {KEY: snapshot(key=UnitKey("conversation", "wrong"))}
    )
    with pytest.raises(MetricChangeReadError):
        due(Queue(state()), load_latest=lambda keys: result)


def test_a_read_over_its_budget_returns_no_partial_settles():
    queue = Queue(state(), state(UnitKey("trace", "t")))
    # A read a level: the second one is refused.
    queue.store = BudgetedStore(queue.store, MetricReadBudget(max_queries=1))
    queue.store.rows = MethodType(RecordingStore.rows, queue.store)
    with pytest.raises(MetricChangeReadError, match="query budget"):
        due(queue, load_latest=lambda keys: pytest.fail("nothing was settled"))


def test_payload_contains_only_storage_lifecycle_fields():
    result = evaluate().state.payload()
    assert set(result) == {
        "level",
        "unit_id",
        "last_arrival_ns",
        "first_seen",
        "due_at",
        "reopened",
        "row_deleted",
    }
    assert result["row_deleted"] == 1


def test_duplicate_generation_rows_count_as_one_nominee():
    queue = Queue(state())
    queue.put(state())
    queue.put(state())
    page = due(queue, load_latest=lambda keys: {KEY: snapshot()})
    assert page.nominated == 1
    assert [u.status for u in page.updates] == ["settled"]


def test_committed_states_read_only_the_pinned_allowlist_in_bounded_batches():
    keys = [UnitKey("conversation", f"u-{i:04d}") for i in range(1003)]
    queue = Queue(*map(state, keys))
    # Another attempt settled them all and was never committed.
    queue.put(*(state(key, is_deleted=True) for key in keys), committed=False)
    args, scope = queue.scope
    result = committed_unit_states(*args, **scope, keys=keys)
    assert result == {key: state(key) for key in keys}
    queue.committed.clear()
    args, scope = queue.scope
    assert committed_unit_states(*args, **scope, keys=keys) == {}
    assert committed_unit_states(args[0], None, **scope, keys=keys) == {}
