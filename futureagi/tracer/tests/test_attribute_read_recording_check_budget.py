"""The budget of the recording check inside ``AttributeReadSelector``.

A value read serves a value that holds a URL only where the recording verdict of
its trace keeps it, and that check is its own read. By default it runs inside
what is left of the selector's operation wall. A caller that owns a longer wall
passes it as ``recording_check_deadline``: the check then gets what is left of
that wall less ``recording_check_reserve_ms``, and the operation's wall moves
forward by the time the check took.

These tests drive the selector's check on its own, on one fake clock, with the
evidence read stood in for: no database and no ClickHouse. The same helpers
(``OffsetClock``, ``use_clock``) serve the request-level tests in
``test_recording_smart_filter``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from tracer.services import simulation_recordings
from tracer.services.clickhouse import read_budget
from tracer.services.clickhouse.attribute_reads import AttributeReadSelector
from tracer.services.clickhouse.read_budget import ReadDeadline

pytestmark = pytest.mark.unit


class OffsetClock:
    """A monotonic clock plus an offset the test moves forward: the one clock
    of the request wall, the evidence deadline and the value read."""

    def __init__(self, base: Callable[[], float] = time.monotonic) -> None:
        self.base = base
        self.offset = 0.0

    def __call__(self) -> float:
        return self.base() + self.offset

    def advance(self, seconds: float) -> None:
        self.offset += seconds


def use_clock(monkeypatch: pytest.MonkeyPatch, clock: OffsetClock) -> None:
    """Make ``clock`` the clock of every wall of the request: the deadlines
    (``read_budget``) and each value read selector, whose default clock is
    bound where the class is defined. The selector's constructor is wrapped
    in place, not replaced, as the module refers to the class by name."""
    monkeypatch.setattr(read_budget, "time", SimpleNamespace(monotonic=clock))
    construct = AttributeReadSelector.__init__

    def with_clock(self: AttributeReadSelector, *args: Any, **kwargs: Any) -> None:
        kwargs["clock"] = clock
        construct(self, *args, **kwargs)

    monkeypatch.setattr(AttributeReadSelector, "__init__", with_clock)


def check_recordings(
    monkeypatch: pytest.MonkeyPatch,
    clock: OffsetClock,
    selector: AttributeReadSelector,
    *,
    takes_seconds: float,
) -> list[int]:
    """Run the selector's recording check of one value with an evidence read
    that takes ``takes_seconds`` on ``clock`` and then fails. Returns the
    budgets (ms) the evidence reads were handed."""
    handed: list[int] = []

    def read_trace_evidence(keys: Any, *, execute: Any, deadline: Any, memo: Any):
        handed.append(deadline.total_ms)
        clock.advance(takes_seconds)
        raise simulation_recordings.TraceEvidenceUnavailable("evidence unavailable")

    monkeypatch.setattr(
        simulation_recordings, "spans_may_link_a_call", lambda *args, **kwargs: True
    )
    monkeypatch.setattr(
        simulation_recordings, "read_trace_evidence", read_trace_evidence
    )
    selector._begin_operation()
    clock.advance(1.0)  # the attribute statements before the check
    values = [{"key": "value"}]
    withheld = selector._withheld_trace_keys(values, [("project", "trace")])
    assert withheld is None
    assert selector._values_unverified is True
    return handed


def frozen_clock() -> OffsetClock:
    return OffsetClock(lambda: 100.0)


def test_recording_check_budget_is_the_callers_wall_less_the_reserve(monkeypatch):
    clock = frozen_clock()
    use_clock(monkeypatch, clock)
    outer = ReadDeadline(total_ms=9000, started=clock())
    selector = AttributeReadSelector(
        executor=SimpleNamespace(),
        wall_timeout_ms=4000,
        recording_check_deadline=outer,
        recording_check_reserve_ms=1500,
    )

    handed = check_recordings(monkeypatch, clock, selector, takes_seconds=2.0)

    # 9 s, less the 1 s the statements before the check took, less the reserve:
    # not the 3 s the selector's own wall had left.
    assert handed == [6500]
    # The selector's wall started at 100 s for 4 s and moves forward by the 2 s
    # the check took, so the next statement is not charged for it.
    assert selector._deadline == pytest.approx(106.0)


def test_recording_check_never_moves_the_selector_wall_past_the_callers(monkeypatch):
    clock = frozen_clock()
    use_clock(monkeypatch, clock)
    outer = ReadDeadline(total_ms=9000, started=clock())
    selector = AttributeReadSelector(
        executor=SimpleNamespace(),
        wall_timeout_ms=4000,
        recording_check_deadline=outer,
        recording_check_reserve_ms=1500,
    )

    handed = check_recordings(monkeypatch, clock, selector, takes_seconds=5.0)

    assert handed == [6500]
    # 5 s later the caller's wall has 3 s left, 1.5 s of them the reserve: the
    # selector's wall (4 s, moved forward by the 5 s the check took) stops there.
    assert selector._deadline == pytest.approx(106.0 + 1.5)


def test_recording_check_is_unavailable_where_only_the_reserve_is_left(monkeypatch):
    clock = frozen_clock()
    use_clock(monkeypatch, clock)
    # The caller's wall started 6.6 s ago; the check below runs 1 s later.
    outer = ReadDeadline(total_ms=9000, started=clock() - 6.6)
    selector = AttributeReadSelector(
        executor=SimpleNamespace(),
        wall_timeout_ms=4000,
        recording_check_deadline=outer,
        recording_check_reserve_ms=1500,
    )

    handed = check_recordings(monkeypatch, clock, selector, takes_seconds=0.0)

    # 1.4 s are left of the caller's wall, less than the reserve: no read is
    # sent and no verdict is reached.
    assert handed == []


@pytest.mark.parametrize("spare_ms", [5, 20])
def test_recording_check_is_unavailable_below_the_floor_after_the_reserve(
    monkeypatch, spare_ms
):
    # Pins the 25 ms floor of the check: where the caller's wall leaves the
    # reserve and 1-24 ms more, the check is not sent (it would be, with a
    # smaller floor, and the test would see its budget handed).
    clock = frozen_clock()
    use_clock(monkeypatch, clock)
    reserve_ms = 1500
    total_ms = 9000
    # The check runs 1 s after the wall started (see ``check_recordings``), at
    # which point reserve_ms + spare_ms of the wall are left.
    spent_ms = total_ms - reserve_ms - spare_ms - 1000
    outer = ReadDeadline(total_ms=total_ms, started=clock() - spent_ms / 1000)
    selector = AttributeReadSelector(
        executor=SimpleNamespace(),
        wall_timeout_ms=4000,
        recording_check_deadline=outer,
        recording_check_reserve_ms=reserve_ms,
    )

    handed = check_recordings(monkeypatch, clock, selector, takes_seconds=0.0)

    # No evidence read is sent; check_recordings asserts that no verdict is
    # reached (the values are left out and the read is reported incomplete).
    assert handed == []


def test_recording_check_without_the_callers_wall_runs_in_the_selector_wall(
    monkeypatch,
):
    # A default-branch guard, not a pin of the fix: it passes with the fix
    # reverted too. It keeps the old behaviour for a caller that gives no wall.
    clock = frozen_clock()
    use_clock(monkeypatch, clock)
    selector = AttributeReadSelector(executor=SimpleNamespace(), wall_timeout_ms=4000)

    handed = check_recordings(monkeypatch, clock, selector, takes_seconds=2.0)

    # What the selector's own wall had left, and the wall does not move.
    assert handed == [3000]
    assert selector._deadline == pytest.approx(104.0)


def test_selector_keeps_the_recording_memo_it_is_given_and_its_own_otherwise():
    # An empty memo is given: the selector must use that object, not a new one
    # because it is falsy. Fails where the selector builds its own memo always.
    memo: dict = {}
    shared = AttributeReadSelector(executor=SimpleNamespace(), recording_memo=memo)
    sharing = AttributeReadSelector(executor=SimpleNamespace(), recording_memo=memo)
    own = AttributeReadSelector(executor=SimpleNamespace())
    other = AttributeReadSelector(executor=SimpleNamespace())

    assert shared._recording_memo is memo
    assert sharing._recording_memo is memo
    # Default unchanged: each selector keeps a fresh memo of its own.
    assert own._recording_memo == {}
    assert own._recording_memo is not memo
    assert own._recording_memo is not other._recording_memo


def test_recording_check_asks_and_reads_with_the_given_memo(monkeypatch):
    # The memo the selector was given reaches the organization lookup and the
    # evidence read, not a memo of the selector's own.
    clock = frozen_clock()
    use_clock(monkeypatch, clock)
    memo: dict = {}
    selector = AttributeReadSelector(
        executor=SimpleNamespace(), wall_timeout_ms=4000, recording_memo=memo
    )
    seen: list[Any] = []

    def spans_may_link_a_call(
        organization: Any, spans: Any, call_memo: Any, links_of: Any = None
    ) -> bool:
        seen.append(call_memo)
        return True

    def read_trace_evidence(keys: Any, *, execute: Any, deadline: Any, memo: Any):
        seen.append(memo)
        raise simulation_recordings.TraceEvidenceUnavailable("evidence unavailable")

    monkeypatch.setattr(
        simulation_recordings, "spans_may_link_a_call", spans_may_link_a_call
    )
    monkeypatch.setattr(
        simulation_recordings, "read_trace_evidence", read_trace_evidence
    )
    selector._begin_operation()

    withheld = selector._withheld_trace_keys([{"key": "value"}], [("project", "trace")])

    assert withheld is None
    assert len(seen) == 2
    assert all(item is memo for item in seen)


# --- The collecting recording check (``recording_keys_sink``) ------------------------


def stand_in_recordings(
    monkeypatch: pytest.MonkeyPatch, *, links_a_call: bool
) -> list[Any]:
    """Stand in for the organization check and the evidence read; returns the
    list the evidence reads are recorded in (each read then fails)."""
    reads: list[Any] = []

    def read_trace_evidence(keys: Any, *, execute: Any, deadline: Any, memo: Any):
        reads.append(list(keys))
        raise simulation_recordings.TraceEvidenceUnavailable("evidence unavailable")

    monkeypatch.setattr(
        simulation_recordings,
        "spans_may_link_a_call",
        lambda *args, **kwargs: links_a_call,
    )
    monkeypatch.setattr(
        simulation_recordings, "read_trace_evidence", read_trace_evidence
    )
    return reads


def test_a_selector_with_a_sink_collects_the_keys_it_would_read_and_reads_none(
    monkeypatch,
):
    # Fails where the sink is not filled, evidence is read, a verdict is
    # recorded as missing (the read would then be reported incomplete), or a
    # row is served that holds a URL.
    reads = stand_in_recordings(monkeypatch, links_a_call=True)
    sink: set[tuple[str, str]] = set()
    selector = AttributeReadSelector(
        executor=SimpleNamespace(), wall_timeout_ms=4000, recording_keys_sink=sink
    )
    selector._begin_operation()
    deadline = selector._deadline

    withheld = selector._withheld_trace_keys(
        [{"key": "a"}, {"key": "b"}, {"key": "c"}],
        [("project", "one"), ("project", "two"), None],
    )

    assert sink == {("project", "one"), ("project", "two")}
    # Every row is withheld, the one with no trace included: no URL is served.
    assert withheld == {("project", "one"), ("project", "two"), None}
    assert reads == []
    assert selector._values_unverified is False
    assert selector._deadline == deadline
    assert selector.recording_keys_sink is sink


def test_a_selector_with_a_sink_collects_nothing_where_no_check_would_read(
    monkeypatch,
):
    # Where the organization has no call and no value names one, the check does
    # not run, with or without a sink: every value is served.
    reads = stand_in_recordings(monkeypatch, links_a_call=False)
    sink: set[tuple[str, str]] = set()
    selector = AttributeReadSelector(
        executor=SimpleNamespace(), wall_timeout_ms=4000, recording_keys_sink=sink
    )
    selector._begin_operation()

    withheld = selector._withheld_trace_keys([{"key": "a"}], [("project", "one")])

    assert withheld == set()
    assert sink == set()
    assert reads == []


def test_a_selector_with_a_sink_collects_the_keys_of_resource_marked_rows(
    monkeypatch,
):
    # Guard: where a row's span has a resource mark the check reads evidence
    # whatever the organization holds and its values name, so a collecting
    # selector collects the row's key and withholds it, and reads no evidence.
    reads = stand_in_recordings(monkeypatch, links_a_call=False)
    sink: set[tuple[str, str]] = set()
    selector = AttributeReadSelector(
        executor=SimpleNamespace(), wall_timeout_ms=4000, recording_keys_sink=sink
    )
    selector._begin_operation()

    withheld = selector._withheld_trace_keys(
        [{"key": "a"}], [("project", "one")], resource_marked=True
    )

    assert sink == {("project", "one")}
    assert withheld == {("project", "one")}
    assert reads == []
    assert selector._values_unverified is False


def test_a_selector_with_no_sink_reads_its_evidence_as_before(monkeypatch):
    # The default is unchanged: no sink, and the check reads the evidence of its
    # keys (here it fails, so no verdict: the values are unverified).
    reads = stand_in_recordings(monkeypatch, links_a_call=True)
    selector = AttributeReadSelector(executor=SimpleNamespace(), wall_timeout_ms=4000)
    selector._begin_operation()

    withheld = selector._withheld_trace_keys([{"key": "a"}], [("project", "one")])

    assert selector.recording_keys_sink is None
    assert reads == [[("project", "one")]]
    assert withheld is None
    assert selector._values_unverified is True
