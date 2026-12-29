"""Unit tests for sandbox log live tail window, SQL sequence cursors, and narrow
trial-metadata projection."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

from simulate.services import sandbox_logs as svc
from simulate.services.sandbox_logs import (
    SandboxLogFilters,
    _job_trial_metadata,
    _load_attempt_events,
    _referenced_trial_keys,
    finalize_steps,
)
from simulate.views.sandbox_logs import filters_from_request


class _RecordingQS:
    """Minimal queryset double recording filter/order/values/slice calls."""

    def __init__(self, rows):
        self._rows = list(rows)
        self.filters = []
        self.orders = []
        self.values_fields = None
        self.select_related_called = False
        self.slices = []

    def filter(self, *args, **kwargs):
        self.filters.append((args, kwargs))
        return self

    def select_related(self, *args):
        self.select_related_called = True
        raise AssertionError("select_related must not hydrate full CallExecution rows")

    def values(self, *fields):
        self.values_fields = fields
        return self

    def order_by(self, *fields):
        self.orders.append(fields)
        if fields == ("-sequence",):
            self._rows = sorted(
                self._rows, key=lambda r: getattr(r, "sequence", 0), reverse=True
            )
        elif fields == ("sequence",):
            self._rows = sorted(self._rows, key=lambda r: getattr(r, "sequence", 0))
        return self

    def __getitem__(self, key):
        if isinstance(key, slice):
            self.slices.append((key.start, key.stop))
            return self._rows[key]
        return self._rows[key]

    def __iter__(self):
        return iter(self._rows)


def test_job_trial_metadata_empty_trial_keys_issues_zero_queries(monkeypatch):
    exec_filter = MagicMock(side_effect=AssertionError("execution query must not run"))
    scen_filter = MagicMock(side_effect=AssertionError("scenario query must not run"))
    monkeypatch.setattr(
        svc.HostedHarnessExecution,
        "no_workspace_objects",
        SimpleNamespace(filter=exec_filter),
    )
    monkeypatch.setattr(
        svc.HostedHarnessScenario,
        "no_workspace_objects",
        SimpleNamespace(filter=scen_filter),
    )

    result = _job_trial_metadata(SimpleNamespace(id="job-1"), trial_keys=set())
    assert result == {}
    assert exec_filter.call_count == 0
    assert scen_filter.call_count == 0


def test_job_trial_metadata_uses_narrow_values_projection_and_scopes_to_keys(
    monkeypatch,
):
    call_id = uuid.uuid4()
    exec_qs = _RecordingQS(
        [
            {
                "execution_key": "exec-alpha",
                "call_execution_id": call_id,
                "source_scenario__name": "Refund flow",
                "source_scenario__scenario_key": "scen-refund",
                "call_execution__scenario__name": None,
            }
        ]
    )
    scen_qs = _RecordingQS([])
    monkeypatch.setattr(
        svc.HostedHarnessExecution,
        "no_workspace_objects",
        SimpleNamespace(filter=lambda **kw: exec_qs),
    )
    monkeypatch.setattr(
        svc.HostedHarnessScenario,
        "no_workspace_objects",
        SimpleNamespace(filter=lambda **kw: scen_qs),
    )

    result = _job_trial_metadata(
        SimpleNamespace(id="job-1"),
        trial_keys={"exec-alpha", str(call_id)},
    )

    assert not exec_qs.select_related_called
    assert not scen_qs.select_related_called
    assert exec_qs.values_fields == (
        "execution_key",
        "call_execution_id",
        "source_scenario__name",
        "source_scenario__scenario_key",
        "call_execution__scenario__name",
    )
    assert scen_qs.values_fields == (
        "call_execution_id",
        "name",
        "scenario_key",
        "scenario__name",
    )
    assert len(exec_qs.filters) == 1
    assert len(scen_qs.filters) == 1
    assert result["exec-alpha"] == {
        "call_execution_id": str(call_id),
        "title": "Refund flow",
    }
    assert result[str(call_id)]["title"] == "Refund flow"
    assert result["scen-refund"]["title"] == "Refund flow"


def test_job_trial_metadata_preserves_multi_trial_scenario_key_ambiguity(monkeypatch):
    c1, c2 = uuid.uuid4(), uuid.uuid4()
    exec_qs = _RecordingQS(
        [
            {
                "execution_key": "exec-1",
                "call_execution_id": c1,
                "source_scenario__name": "Shared scenario",
                "source_scenario__scenario_key": "scen-shared",
                "call_execution__scenario__name": None,
            },
            {
                "execution_key": "exec-2",
                "call_execution_id": c2,
                "source_scenario__name": "Shared scenario",
                "source_scenario__scenario_key": "scen-shared",
                "call_execution__scenario__name": None,
            },
        ]
    )
    scen_qs = _RecordingQS([])
    monkeypatch.setattr(
        svc.HostedHarnessExecution,
        "no_workspace_objects",
        SimpleNamespace(filter=lambda **kw: exec_qs),
    )
    monkeypatch.setattr(
        svc.HostedHarnessScenario,
        "no_workspace_objects",
        SimpleNamespace(filter=lambda **kw: scen_qs),
    )

    result = _job_trial_metadata(
        SimpleNamespace(id="job-1"), trial_keys={"scen-shared"}
    )
    assert "exec-1" in result
    assert "exec-2" in result
    assert "scen-shared" not in result


def test_load_attempt_events_tail_opt_in_fetches_newest_in_chronological_order(
    monkeypatch,
):
    all_events = [SimpleNamespace(sequence=i) for i in range(1, 11)]
    qs = _RecordingQS(all_events)
    monkeypatch.setattr(
        svc.HostedHarnessEvent,
        "no_workspace_objects",
        SimpleNamespace(filter=lambda **kw: qs),
    )

    loaded, clipped = _load_attempt_events(
        SimpleNamespace(id="att-1"),
        filters=SandboxLogFilters(limit=3, tail=True),
    )
    assert qs.orders == [("-sequence",)]
    assert qs.slices == [(None, 4)]
    assert [e.sequence for e in loaded] == [8, 9, 10]
    assert clipped is True


def test_load_attempt_events_default_stays_forward_full_window(monkeypatch):
    all_events = [SimpleNamespace(sequence=i) for i in range(1, 11)]
    qs = _RecordingQS(all_events)
    monkeypatch.setattr(
        svc.HostedHarnessEvent,
        "no_workspace_objects",
        SimpleNamespace(filter=lambda **kw: qs),
    )

    loaded, clipped = _load_attempt_events(
        SimpleNamespace(id="att-1"),
        filters=SandboxLogFilters(limit=3),
    )
    assert qs.orders == [("sequence",)]
    assert qs.slices == [(None, svc.MAX_HOSTED_EVENTS)]
    assert [e.sequence for e in loaded] == list(range(1, 11))
    assert clipped is False


def test_load_attempt_events_trial_scoped_never_clips_to_the_page_limit(monkeypatch):
    all_events = [SimpleNamespace(sequence=i) for i in range(1, 11)]
    qs = _RecordingQS(all_events)
    monkeypatch.setattr(
        svc.HostedHarnessEvent,
        "no_workspace_objects",
        SimpleNamespace(filter=lambda **kw: qs),
    )

    loaded, clipped = _load_attempt_events(
        SimpleNamespace(id="att-1"),
        filters=SandboxLogFilters(limit=3, tail=True),
        trial_scoped=True,
    )
    assert qs.slices == [(None, svc.MAX_HOSTED_EVENTS + 1)]
    assert [e.sequence for e in loaded] == list(range(1, 11))
    assert clipped is False


def test_load_attempt_events_after_sequence_fetches_incremental_forward_slice(
    monkeypatch,
):
    all_events = [SimpleNamespace(sequence=i) for i in range(1, 11)]

    class _SeqQS(_RecordingQS):
        def filter(self, *args, **kwargs):
            super().filter(*args, **kwargs)
            if "sequence__gt" in kwargs:
                gt = kwargs["sequence__gt"]
                self._rows = [r for r in self._rows if r.sequence > gt]
            return self

    qs = _SeqQS(all_events)
    monkeypatch.setattr(
        svc.HostedHarnessEvent,
        "no_workspace_objects",
        SimpleNamespace(filter=lambda **kw: qs),
    )

    loaded, clipped = _load_attempt_events(
        SimpleNamespace(id="att-1"),
        filters=SandboxLogFilters(limit=3, after_sequence=6),
    )
    assert qs.orders == [("sequence",)]
    assert [e.sequence for e in loaded] == [7, 8, 9]
    assert clipped is True


def test_load_attempt_events_before_sequence_fetches_older_slice_in_chronological_order(
    monkeypatch,
):
    all_events = [SimpleNamespace(sequence=i) for i in range(1, 11)]

    class _SeqQS(_RecordingQS):
        def filter(self, *args, **kwargs):
            super().filter(*args, **kwargs)
            if "sequence__lt" in kwargs:
                lt = kwargs["sequence__lt"]
                self._rows = [r for r in self._rows if r.sequence < lt]
            return self

    qs = _SeqQS(all_events)
    monkeypatch.setattr(
        svc.HostedHarnessEvent,
        "no_workspace_objects",
        SimpleNamespace(filter=lambda **kw: qs),
    )

    loaded, clipped = _load_attempt_events(
        SimpleNamespace(id="att-1"),
        filters=SandboxLogFilters(limit=3, before_sequence=7),
    )
    assert qs.orders == [("-sequence",)]
    assert [e.sequence for e in loaded] == [4, 5, 6]
    assert clipped is True


def test_finalize_steps_tail_returns_newest_while_default_pages_forward():
    raw_steps = [
        {
            "id": "step-1",
            "name": "Run",
            "status": "running",
            "entries": [
                {
                    "id": f"ev-{i}",
                    "ts_ms": i * 100,
                    "level": "info",
                    "source": "agent",
                    "message": f"msg {i}",
                    "trial_key": f"t-{i}",
                }
                for i in range(1, 7)
            ],
        }
    ]

    assert _referenced_trial_keys(raw_steps) == {f"t-{i}" for i in range(1, 7)}

    live_tail = finalize_steps(
        raw_steps, filters=SandboxLogFilters(limit=2, cursor=0, tail=True)
    )
    assert [e["id"] for e in live_tail["steps"][0]["entries"]] == ["ev-5", "ev-6"]
    assert live_tail["truncated"] is True
    assert live_tail["returned_entries"] == 2
    assert live_tail["total_entries"] == 6
    assert live_tail["next_cursor"] is None

    forward = finalize_steps(raw_steps, filters=SandboxLogFilters(limit=2, cursor=0))
    assert [e["id"] for e in forward["steps"][0]["entries"]] == ["ev-1", "ev-2"]
    assert forward["truncated"] is True
    assert forward["next_cursor"] == 2

    clipped_window = finalize_steps(
        raw_steps,
        filters=SandboxLogFilters(limit=10, after_sequence=0),
        window_clipped=True,
    )
    assert clipped_window["returned_entries"] == 6
    assert clipped_window["truncated"] is True
    assert clipped_window["next_cursor"] is None


def test_filters_from_request_parses_optional_sequence_cursors_and_tail_flag():
    req = SimpleNamespace(
        validated_query_data={"limit": 500, "cursor": 0},
        query_params={
            "limit": "500",
            "after_sequence": "1200",
            "before_sequence": "2500",
            "tail": "true",
        },
    )
    filters, download = filters_from_request(req)
    assert download is None
    assert filters.limit == 500
    assert filters.after_sequence == 1200
    assert filters.before_sequence == 2500
    assert filters.tail is True

    dl_req = SimpleNamespace(
        validated_query_data={"download": "text"},
        query_params={"download": "text", "tail": "true"},
    )
    dl_filters, dl_fmt = filters_from_request(dl_req)
    assert dl_fmt == "text"
    assert dl_filters.tail is False
