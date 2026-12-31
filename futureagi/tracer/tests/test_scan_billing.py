"""What a scan of the Error Feed reports for billing.

The real pipeline writes to the real table. Only the model call, the reading of the
trace and the sender are replaced.
"""

import uuid
from types import SimpleNamespace

import pytest

import model_hub.tasks  # noqa: F401 - breaks an import cycle of the tests
from evaluations.tests.activity_usage_support import in_activity
from tfc import ee_gating
from tracer.models.trace_scan import TraceScanResult
from tracer.queries.trace_scanner import filter_already_scanned
from tracer.types.scan_types import ScanConfig, TraceData
from tracer.utils import trace_scanner

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

COST_OF_A_TRACE = 0.002


@pytest.fixture(autouse=True)
def real_ee_check(monkeypatch):
    """Allow ERROR_FEED through tfc.ee_gating; every other feature keeps the real gate.

    The test settings carry a placeholder license, which the gate refuses. A test
    of the gate itself puts the returned real check back.
    """
    real_check = ee_gating.check_ee_feature

    def _check(feature, *args, **kwargs):
        if ee_gating._feature_name(feature) == ee_gating.EEFeature.ERROR_FEED.value:
            return None
        return real_check(feature, *args, **kwargs)

    monkeypatch.setattr(ee_gating, "check_ee_feature", _check)
    return real_check


@pytest.fixture
def events(monkeypatch):
    seen: list = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", seen.append)
    return seen


@pytest.fixture
def scan(project, monkeypatch):
    """Scans the traces. ``unanswered`` are those whose model call fails, ``cost`` is
    what the gateway names for one call, ``ends_at`` is the call at which the worker
    ends."""

    def run(trace_ids, unanswered=(), cost=COST_OF_A_TRACE, ends_at=None):
        calls = []

        class Scanner:
            model_config = SimpleNamespace(model_name="scan-model")

            def __init__(self):
                self.total_cost_usd = 0.0
                self.token_usage = {}

            def scan_batch(self, traces):
                results = []
                for trace in traces:
                    calls.append(trace["trace_id"])
                    if len(calls) == ends_at:
                        raise TimeoutError("the worker ends")
                    self.total_cost_usd += cost
                    failed = trace["trace_id"] in unanswered
                    results.append(
                        SimpleNamespace(
                            trace_id=trace["trace_id"],
                            has_issues=False,
                            issues=[],
                            key_moments=[],
                            meta=SimpleNamespace(
                                tools_called=[], tools_available=[], turn_count=1
                            ),
                            error="no answer" if failed else None,
                            retryable=failed,
                        )
                    )
                return results

        monkeypatch.setattr(trace_scanner, "TraceScanner", Scanner)
        monkeypatch.setattr(
            trace_scanner,
            "get_scan_config",
            lambda project_id: ScanConfig(
                sampling_rate=1.0, scan_version="v7.2", enabled=True
            ),
        )
        monkeypatch.setattr(
            trace_scanner,
            "fetch_trace_data",
            lambda ids, project_id, refused=None: [
                TraceData(trace_id=trace_id, spans=[]) for trace_id in ids
            ],
        )
        return trace_scanner.scan_and_write(trace_ids, str(project.id))

    return run


def _ids(count):
    return [str(uuid.uuid4()) for _ in range(count)]


def _traces(events):
    return sum(event.properties["traces_scanned"] for event in events)


@pytest.mark.parametrize("count", [1, 4, 5, 6, 15])
def test_each_trace_of_a_batch_is_counted(scan, events, count):
    scan(_ids(count))

    assert _traces(events) == count
    assert TraceScanResult.no_workspace_objects.count() == count
    credits = trace_scanner_credits(count * COST_OF_A_TRACE)
    assert sum(event.amount for event in events) == pytest.approx(credits)
    assert {event.event_type for event in events} == {"trace_error_analysis"}


def trace_scanner_credits(cost):
    from ee.usage.services.config import BillingConfig

    return BillingConfig.get().calculate_ai_credits(cost)


def test_without_the_error_feed_entitlement_nothing_is_scanned(
    scan, events, monkeypatch, real_ee_check
):
    monkeypatch.setattr(ee_gating, "check_ee_feature", real_ee_check)

    # The first model call would raise.
    assert scan(_ids(3), ends_at=1) == []

    assert events == []
    assert TraceScanResult.no_workspace_objects.count() == 0


def test_no_trace_is_no_event(scan, events):
    scan([])

    assert events == []


def test_traces_count_when_the_gateway_names_no_cost(scan, events):
    scan(_ids(15), cost=0.0)

    assert _traces(events) == 15
    assert [event.amount for event in events] == [0.0, 0.0, 0.0]


def test_a_scan_that_was_not_completed_is_not_counted(scan, events):
    ids = _ids(7)

    scan(ids, unanswered=ids)
    assert _traces(events) == 0
    assert sum(event.amount for event in events) > 0

    events.clear()
    scan(ids, unanswered=ids, cost=0.0)
    assert events == []

    scan(ids, unanswered=ids[:2])
    assert _traces(events) == 5


def test_a_trace_that_is_scanned_later_is_counted_then(scan, events):
    ids = _ids(5)

    def first_try():
        scan(ids, unanswered=ids)

    in_activity(first_try)
    in_activity(lambda: scan(ids), attempt=2)

    assert [event.properties["traces_scanned"] for event in events] == [0, 5]
    assert events[0].event_id != events[1].event_id


def test_the_traces_before_the_end_of_a_worker_are_counted(scan, events):
    """The next try leaves out what is stored, so nobody would report it any more."""
    ids = _ids(15)

    def first_try():
        with pytest.raises(TimeoutError):
            scan(ids, ends_at=8)

    in_activity(first_try)
    assert _traces(events) == 5

    in_activity(lambda: scan(ids), attempt=2)
    assert _traces(events) == 15
    assert len({event.event_id for event in events}) == len(events)


@pytest.mark.django_db(transaction=True)
def test_a_trace_that_another_scan_has_stored_is_not_counted_again(
    scan, events, monkeypatch
):
    """Two scans read the same trace before either of them has stored it."""
    ids = _ids(3)
    scan(ids)
    assert filter_already_scanned(ids) == []
    events.clear()

    monkeypatch.setattr(trace_scanner, "filter_already_scanned", lambda ids: ids)
    scan([*ids, *_ids(1)])

    assert _traces(events) == 1
