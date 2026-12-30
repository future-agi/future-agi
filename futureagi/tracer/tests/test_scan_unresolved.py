"""Tests for the scanner's terminal-marker path.

Two mechanisms keep a sweep-dispatched trace from silently pinning the watermark
forever:

  (A) ``mark_traces_failed`` — the durable FAILED write the sweep uses to abandon
      a trace stuck past the lag bound. This is the linchpin of the data-loss
      fix, so its real PG behaviour (partial-unique-index conflict, idempotency)
      is pinned here, not mocked.
  (B) ``scan_and_write(mark_unresolved=True)`` — the at-source marker for a
      CH-confirmed root that resolves no spans (deletion race), so it terminates
      immediately instead of pinning the cursor for the full lag bound. Gated by
      the flag so the inline path (which may see PeerDB-lagged emptiness) is
      unaffected.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.models.trace_scan import TraceScanResult, TraceScanStatus
from tracer.queries.trace_scanner import (
    SWEEP_ABANDON_REASON,
    filter_already_scanned,
    mark_traces_failed,
    write_scan_results,
)
from tracer.types.scan_types import ScanConfig, TraceData
from tracer.utils.trace_scanner import ScannerAdmission


@pytest.mark.django_db
class TestMarkTracesFailed:
    def test_writes_one_failed_marker_per_trace(self, project):
        t1, t2 = str(uuid.uuid4()), str(uuid.uuid4())
        n = mark_traces_failed([t1, t2], str(project.id), "stuck")

        assert n == 2
        rows = TraceScanResult.no_workspace_objects.filter(project_id=project.id)
        assert {str(r.trace_id) for r in rows} == {t1, t2}
        assert all(r.status == TraceScanStatus.FAILED for r in rows)
        assert all(r.error_message == "stuck" for r in rows)

    def test_is_idempotent_on_second_call(self, project):
        t1 = str(uuid.uuid4())
        mark_traces_failed([t1], str(project.id), "stuck")
        # Second call: the partial unique index (trace, deleted=False) +
        # filter_already_scanned re-entry must make this a no-op, not a dup row.
        n = mark_traces_failed([t1], str(project.id), "stuck again")

        assert n == 0
        assert TraceScanResult.no_workspace_objects.filter(trace_id=t1).count() == 1

    def test_skips_ids_that_already_have_any_result(self, project):
        done, new = str(uuid.uuid4()), str(uuid.uuid4())
        TraceScanResult.objects.create(
            trace_id=done, project_id=project.id, status=TraceScanStatus.COMPLETED
        )
        n = mark_traces_failed([done, new], str(project.id), "stuck")

        assert n == 1  # only the genuinely-unscanned id
        assert (
            TraceScanResult.no_workspace_objects.get(trace_id=new).status
            == TraceScanStatus.FAILED
        )
        # The pre-existing COMPLETED result is left intact.
        assert (
            TraceScanResult.no_workspace_objects.get(trace_id=done).status
            == TraceScanStatus.COMPLETED
        )

    _READ_STATE = (
        "tracer.services.clickhouse.v2.trajectory_hydration.trajectory_read_state"
    )

    def test_a_sweep_abandon_writes_nothing_under_the_kill_switch(self, project):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
        )

        t1 = str(uuid.uuid4())
        with patch(self._READ_STATE, return_value=TrajectoryReadState.KILLED):
            n = mark_traces_failed([t1], str(project.id), SWEEP_ABANDON_REASON)

        assert n == 0
        assert not TraceScanResult.no_workspace_objects.filter(trace_id=t1).exists()
        assert filter_already_scanned([t1]) == [t1]

    def test_a_sweep_abandon_writes_nothing_when_the_state_is_unknown(self, project):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryHydrationUnavailable,
        )

        t1 = str(uuid.uuid4())
        with patch(
            self._READ_STATE,
            side_effect=TrajectoryHydrationUnavailable("read_state_probe_failed"),
        ):
            n = mark_traces_failed([t1], str(project.id), SWEEP_ABANDON_REASON)

        assert n == 0
        assert not TraceScanResult.no_workspace_objects.filter(trace_id=t1).exists()

    def test_other_terminal_reasons_still_write_under_the_kill_switch(self, project):
        # Only the max-lag abandon is deferred. A root that resolves no spans
        # is a real terminal failure whatever the read state.
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
        )

        t1 = str(uuid.uuid4())
        with patch(
            self._READ_STATE, return_value=TrajectoryReadState.KILLED
        ) as read_state:
            n = mark_traces_failed([t1], str(project.id), "scan: no span data resolved")

        assert n == 1
        row = TraceScanResult.no_workspace_objects.get(trace_id=t1)
        assert row.status == TraceScanStatus.FAILED
        assert row.error_message == "scan: no span data resolved"
        read_state.assert_not_called()

    def test_a_sweep_abandon_still_writes_when_content_is_readable(self, project):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
        )

        t1 = str(uuid.uuid4())
        with patch(self._READ_STATE, return_value=TrajectoryReadState.READY):
            n = mark_traces_failed([t1], str(project.id), SWEEP_ABANDON_REASON)

        assert n == 1
        row = TraceScanResult.no_workspace_objects.get(trace_id=t1)
        assert row.status == TraceScanStatus.FAILED
        assert row.error_message == SWEEP_ABANDON_REASON


class TestScanAndWriteMarksUnresolved:
    """``mark_unresolved`` is the sweep's at-source terminal mark for a
    CH-confirmed root with no resolvable spans — gated so the inline path is
    untouched."""

    _MOD = "tracer.utils.trace_scanner"

    def _run(self, *, mark_unresolved, resolved_data):
        from tracer.utils.trace_scanner import scan_and_write

        tids = [str(uuid.uuid4()), str(uuid.uuid4())]
        with (
            patch(
                f"{self._MOD}.get_scan_config",
                return_value=ScanConfig(
                    sampling_rate=1.0,
                    scan_version="v7.2",
                    enabled=True,
                    org_id="org-1",
                ),
            ),
            patch(
                f"{self._MOD}.check_scanner_admission",
                return_value=ScannerAdmission.ALLOWED,
            ),
            patch(f"{self._MOD}.apply_sampling", side_effect=lambda x, r: x),
            patch(f"{self._MOD}.filter_already_scanned", side_effect=lambda x: x),
            patch(f"{self._MOD}.fetch_trace_data", return_value=resolved_data(tids)),
            patch(f"{self._MOD}.TraceScanner") as scanner_cls,
            patch(f"{self._MOD}.write_scan_results", return_value=0),
            patch(f"{self._MOD}._emit_scanner_billing"),
            patch(f"{self._MOD}.mark_traces_failed") as mock_mark,
        ):
            scanner_cls.return_value.scan_batch.return_value = []
            scan_and_write(tids, "proj-1", mark_unresolved=mark_unresolved)
        return tids, mock_mark

    def test_marks_all_when_none_resolve(self):
        tids, mark = self._run(mark_unresolved=True, resolved_data=lambda t: [])
        mark.assert_called_once()
        assert set(mark.call_args.args[0]) == set(tids)

    def test_marks_only_the_unresolved_subset(self):
        # First trace resolves spans; the second is the deletion-race gap.
        tids, mark = self._run(
            mark_unresolved=True,
            resolved_data=lambda t: [TraceData(trace_id=t[0], spans=[])],
        )
        mark.assert_called_once()
        assert mark.call_args.args[0] == [tids[1]]

    def test_inline_path_never_marks(self):
        # mark_unresolved=False (inline): an unresolved trace may just be
        # PeerDB-lagged; leave it for the sweep, never mark it terminal.
        _, mark = self._run(mark_unresolved=False, resolved_data=lambda t: [])
        mark.assert_not_called()

    def _run_refused(self, *, mark_unresolved=True, **read_state):
        """Three traces: the first resolves, the second is refused because a
        span's full content could not be read, the third resolves nothing.
        ``read_state`` configures the patched ``trajectory_read_state``."""
        from tracer.utils.trace_scanner import scan_and_write

        tids = [str(uuid.uuid4()) for _ in range(3)]

        def fetch(trace_ids, project_id, *, refused=None):
            refused.append(tids[1])
            return [TraceData(trace_id=tids[0], spans=[])]

        with (
            patch(
                f"{self._MOD}.get_scan_config",
                return_value=ScanConfig(
                    sampling_rate=1.0,
                    scan_version="v7.2",
                    enabled=True,
                    org_id="org-1",
                ),
            ),
            patch(
                f"{self._MOD}.check_scanner_admission",
                return_value=ScannerAdmission.ALLOWED,
            ),
            patch(f"{self._MOD}.apply_sampling", side_effect=lambda x, r: x),
            patch(f"{self._MOD}.filter_already_scanned", side_effect=lambda x: x),
            patch(f"{self._MOD}.fetch_trace_data", side_effect=fetch),
            patch(f"{self._MOD}.TraceScanner") as scanner_cls,
            patch(f"{self._MOD}.write_scan_results", return_value=0) as write,
            patch(f"{self._MOD}._emit_scanner_billing"),
            patch(f"{self._MOD}.mark_traces_failed") as mock_mark,
            patch(
                "tracer.services.clickhouse.v2.trajectory_hydration."
                "trajectory_read_state",
                **read_state,
            ),
        ):
            scanner_cls.return_value.scan_batch.return_value = []
            scan_and_write(tids, "proj-1", mark_unresolved=mark_unresolved)
        scanned = [
            [t["trace_id"] for t in c.args[0]]
            for c in scanner_cls.return_value.scan_batch.call_args_list
        ]
        assert scanned == [[tids[0]]]
        assert write.call_count == 1
        return tids, mock_mark

    def test_refused_trace_is_marked_content_unavailable(self):
        from unittest.mock import call

        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
        )

        tids, mark = self._run_refused(return_value=TrajectoryReadState.READY)
        assert mark.call_args_list == [
            call([tids[2]], "proj-1", "scan: no span data resolved"),
            call([tids[1]], "proj-1", "scan: content_unavailable"),
        ]

    def test_refused_trace_gets_no_terminal_row_under_the_kill_switch(self):
        # Under KILLED every compacted side reads as unavailable: a FAILED row
        # would retire the trace for good once the switch is released.
        from unittest.mock import call

        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
        )

        tids, mark = self._run_refused(return_value=TrajectoryReadState.KILLED)
        assert mark.call_args_list == [
            call([tids[2]], "proj-1", "scan: no span data resolved")
        ]

    def test_refused_trace_gets_no_terminal_row_when_the_state_is_unknown(self):
        from unittest.mock import call

        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryHydrationUnavailable,
        )

        tids, mark = self._run_refused(
            side_effect=TrajectoryHydrationUnavailable("read_state_probe_failed")
        )
        assert mark.call_args_list == [
            call([tids[2]], "proj-1", "scan: no span data resolved")
        ]

    def test_inline_path_never_marks_a_refused_trace(self):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
        )

        _, mark = self._run_refused(
            mark_unresolved=False, return_value=TrajectoryReadState.READY
        )
        mark.assert_not_called()


@pytest.mark.django_db
class TestAnUnfinishedScanIsNotPersisted:
    """A scan that could not run must leave no row behind.

    ``filter_already_scanned`` treats ANY row as terminal — FAILED exactly like
    COMPLETED — so a row written while the gateway was down retires that trace
    from every later sweep. The result carries ``retryable`` to say the scan did
    not happen rather than that the trace is clean, and nothing is written for
    it. Traces that fail forever are still bounded: the sweep abandons them past
    the lag bound via ``mark_traces_failed`` above.

    Deliberately typed structurally rather than importing the scanner's
    ``ScanResult``: that dataclass lives in the EE package, which OSS builds do
    not ship, and the guard reads the attribute with ``getattr``.
    """

    @staticmethod
    def _result(trace_id, *, retryable):
        return SimpleNamespace(
            trace_id=trace_id,
            has_issues=False,
            issues=[],
            key_moments=[],
            meta=SimpleNamespace(tools_called=[], tools_available=[], turn_count=0),
            error="gateway unreachable",
            retryable=retryable,
        )

    def test_a_retryable_result_writes_no_row(self, project):
        trace_id = str(uuid.uuid4())

        written = write_scan_results(
            [self._result(trace_id, retryable=True)], str(project.id), "v8"
        )

        assert written == 0
        assert not TraceScanResult.objects.filter(trace_id=trace_id).exists()
        # The point of writing nothing: the trace stays visible to the sweep.
        assert filter_already_scanned([trace_id]) == [trace_id]

    def test_a_finished_scan_still_writes(self, project):
        """The guard must not swallow ordinary results."""
        trace_id = str(uuid.uuid4())

        written = write_scan_results(
            [self._result(trace_id, retryable=False)], str(project.id), "v8"
        )

        assert written == 1
        assert filter_already_scanned([trace_id]) == []


@pytest.mark.django_db
class TestSweepAbandonUnderTheKillSwitch:
    """The sweep's max-lag abandon writes no FAILED row while content is unreadable.

    Under KILLED, or when the read state is unknown, ``scan_and_write`` leaves a
    trace with a compacted side unscanned, so it ages past the 24 h lag bound.
    The sweep runs here against the real ``mark_traces_failed`` and Postgres,
    which also pins the sweep's literal reason to ``SWEEP_ABANDON_REASON``. Only
    the CH reader, the config model and the dispatch are mocked.
    """

    _READ_STATE = (
        "tracer.services.clickhouse.v2.trajectory_hydration.trajectory_read_state"
    )

    def _sweep(self, project, **read_state):
        from datetime import UTC, datetime, timedelta
        from unittest.mock import MagicMock

        from tracer.tasks import trace_scanner as sweep

        now = datetime(2026, 6, 24, 12, 0, 0, tzinfo=UTC)
        lag_floor = now - timedelta(seconds=sweep._SWEEP_MAX_LAG_SECONDS)
        stuck, live = str(uuid.uuid4()), str(uuid.uuid4())

        reader = MagicMock()
        reader.ch_now.return_value = now
        reader.root_trace_candidates.return_value = [
            (stuck, lag_floor - timedelta(hours=1)),  # unscanned past the bound
            (live, now - timedelta(minutes=2)),
        ]
        cm = MagicMock()
        cm.__enter__.return_value = reader
        cm.__exit__.return_value = False

        cfg = MagicMock()
        configs = cfg.no_workspace_objects.filter.return_value.order_by.return_value
        configs.values.return_value = [
            {
                "project_id": project.id,
                "sampling_rate": 1.0,
                "last_swept_at": lag_floor - timedelta(hours=2),
            }
        ]
        with (
            patch.object(sweep, "get_reader", return_value=cm),
            patch.object(sweep, "TraceScanConfig", cfg),
            patch.object(sweep, "scan_traces_task") as task,
            patch(self._READ_STATE, **read_state),
        ):
            sweep.sweep_scannable_traces._original_func()

        # The sweep swallows a per-project error, so prove this project ran to
        # the end: the live trace was dispatched and the watermark written.
        assert task.apply_async.call_count == 1
        assert task.apply_async.call_args.kwargs["args"][0] == [live]
        cfg.no_workspace_objects.filter.return_value.update.assert_called_once_with(
            last_swept_at=lag_floor
        )
        return stuck

    def test_no_failed_row_past_the_lag_under_the_kill_switch(self, project):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
        )

        stuck = self._sweep(project, return_value=TrajectoryReadState.KILLED)

        assert not TraceScanResult.no_workspace_objects.filter(
            project_id=project.id
        ).exists()
        assert filter_already_scanned([stuck]) == [stuck]

    def test_no_failed_row_past_the_lag_when_the_state_is_unknown(self, project):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryHydrationUnavailable,
        )

        stuck = self._sweep(
            project,
            side_effect=TrajectoryHydrationUnavailable("read_state_probe_failed"),
        )

        assert not TraceScanResult.no_workspace_objects.filter(
            project_id=project.id
        ).exists()
        assert filter_already_scanned([stuck]) == [stuck]

    def test_a_stuck_trace_is_still_failed_when_content_is_readable(self, project):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
        )

        stuck = self._sweep(project, return_value=TrajectoryReadState.READY)

        row = TraceScanResult.no_workspace_objects.get(project_id=project.id)
        assert str(row.trace_id) == stuck
        assert row.status == TraceScanStatus.FAILED
        assert row.error_message == SWEEP_ABANDON_REASON
