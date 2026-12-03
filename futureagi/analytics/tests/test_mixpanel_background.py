"""track_mixpanel_event_in_background: same event, sent off the caller's thread.

Server-side product events go to PostHog (TH-11673); the function keeps its
name. The caller must get control back before the tracker returns, every
event must still be sent exactly once with the caller's properties, and no
analytics or pool failure may reach the caller. No database or network needed.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from unittest.mock import MagicMock, create_autospec, patch

import pytest
from django.test import override_settings
from posthog import Posthog
from structlog.testing import capture_logs

EVENT = "Eval_run_started"
PROPERTIES = {
    "$user_id": "user-1",
    "email": "lead@example.com",
    "org_id": ["org-1"],
    "org_name": "Acme",
    "count": 1,
    "eval_id": "42",
    "source": "sdk",
}


@pytest.fixture(autouse=True)
def _capturable_module_loggers(monkeypatch):
    """Fresh structlog proxies, so capture_logs() sees what these modules log."""
    import structlog

    import analytics.product_events as product_events
    import analytics.utils as analytics_utils

    for module in (product_events, analytics_utils):
        monkeypatch.setattr(module, "logger", structlog.get_logger(module.__name__))


@pytest.fixture
def sender(monkeypatch):
    """A private pool and backlog per test, drained when the test ends."""
    import analytics.utils as analytics_utils

    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="test-mixpanel")
    monkeypatch.setattr(analytics_utils, "_background_sender", pool)
    monkeypatch.setattr(
        analytics_utils,
        "_background_slots",
        threading.BoundedSemaphore(analytics_utils.MIXPANEL_BACKGROUND_BACKLOG),
    )
    yield pool
    pool.shutdown(wait=True)


@pytest.fixture
def enabled_tracker():
    """Analytics on (a PostHog key), with track_event replaced by the test."""
    from analytics.mixpanel_util import mixpanel_tracker
    from analytics.posthog_util import posthog_tracker

    client = create_autospec(Posthog, instance=True)
    with (
        patch.object(posthog_tracker, "client", client),
        patch.object(mixpanel_tracker, "track_event") as track_event,
    ):
        yield track_event


def _free_slots(semaphore) -> int:
    taken = 0
    while semaphore.acquire(blocking=False):
        taken += 1
    for _ in range(taken):
        semaphore.release()
    return taken


class TestDisabled:
    def test_without_a_key_nothing_is_queued_or_sent(self, sender):
        from analytics.mixpanel_util import mixpanel_tracker
        from analytics.posthog_util import posthog_tracker
        from analytics.utils import track_mixpanel_event_in_background

        with (
            patch.object(posthog_tracker, "client", None),
            patch.object(mixpanel_tracker, "track_event") as track_event,
            patch.object(sender, "submit") as submit,
        ):
            assert track_mixpanel_event_in_background(EVENT, PROPERTIES) is None

        submit.assert_not_called()
        track_event.assert_not_called()


class TestQueued:
    def test_returns_before_the_tracker_returns_then_sends_once(
        self, sender, enabled_tracker
    ):
        from analytics.utils import track_mixpanel_event_in_background

        release = threading.Event()
        sending = threading.Event()
        enabled_tracker.side_effect = lambda *_: (
            sending.set(),
            release.wait(10),
        )
        caller_properties = dict(PROPERTIES)

        with patch("analytics.utils.time") as clock:
            clock.time.return_value = 1234.5
            future = track_mixpanel_event_in_background(EVENT, caller_properties)

        # Back in the caller while the send is still blocked.
        assert future is not None
        assert sending.wait(5)
        assert not future.done()

        release.set()
        assert future.result(timeout=5) is None
        enabled_tracker.assert_called_once_with(EVENT, {**PROPERTIES, "time": 1234.5})
        # The caller's dict is not the one handed to the worker.
        assert caller_properties == PROPERTIES

    def test_an_explicit_time_is_kept(self, sender, enabled_tracker):
        from analytics.utils import track_mixpanel_event_in_background

        future = track_mixpanel_event_in_background(EVENT, {**PROPERTIES, "time": 99.0})
        future.result(timeout=5)

        enabled_tracker.assert_called_once_with(EVENT, {**PROPERTIES, "time": 99.0})

    @override_settings(ERROR_LOGS_WEBHOOK="")
    def test_a_failing_send_is_logged_and_frees_its_slot(self, sender, enabled_tracker):
        import analytics.utils as analytics_utils
        from analytics.utils import track_mixpanel_event_in_background

        enabled_tracker.side_effect = RuntimeError("analytics down")
        with capture_logs() as records:
            futures = [
                track_mixpanel_event_in_background(EVENT, PROPERTIES) for _ in range(3)
            ]
            for future in futures:
                assert future.result(timeout=5) is None
            sender.shutdown(wait=True)

        assert enabled_tracker.call_count == 3
        errors = [r for r in records if r.get("log_level") == "error"]
        assert len(errors) == 3
        assert all(r["event"] == "product_event_track_failed" for r in errors)
        assert all(r["error"] == "analytics down" for r in errors)
        assert (
            _free_slots(analytics_utils._background_slots)
            == analytics_utils.MIXPANEL_BACKGROUND_BACKLOG
        )


class TestNotQueued:
    def test_full_backlog_sends_inline_exactly_once(
        self, sender, enabled_tracker, monkeypatch
    ):
        import analytics.utils as analytics_utils
        from analytics.utils import track_mixpanel_event_in_background

        full = threading.BoundedSemaphore(1)
        full.acquire()
        monkeypatch.setattr(analytics_utils, "_background_slots", full)

        with (
            patch.object(sender, "submit") as submit,
            capture_logs() as records,
        ):
            assert track_mixpanel_event_in_background(EVENT, PROPERTIES) is None

        submit.assert_not_called()
        enabled_tracker.assert_called_once()
        assert enabled_tracker.call_args.args[0] == EVENT
        assert [r["event"] for r in records] == ["mixpanel_background_backlog_full"]

    def test_pool_refusal_sends_inline_once_and_frees_the_slot(
        self, sender, enabled_tracker
    ):
        import analytics.utils as analytics_utils
        from analytics.utils import track_mixpanel_event_in_background

        sender.shutdown(wait=True)  # submit now raises RuntimeError
        with capture_logs() as records:
            assert track_mixpanel_event_in_background(EVENT, PROPERTIES) is None

        enabled_tracker.assert_called_once()
        assert [r["event"] for r in records] == ["mixpanel_background_submit_failed"]
        assert (
            _free_slots(analytics_utils._background_slots)
            == analytics_utils.MIXPANEL_BACKGROUND_BACKLOG
        )

    def test_never_raises(self, sender):
        from analytics.mixpanel_util import mixpanel_tracker
        from analytics.utils import track_mixpanel_event_in_background

        broken = MagicMock(side_effect=RuntimeError("broken"))
        with (
            patch.object(mixpanel_tracker, "_is_enabled", broken),
            capture_logs() as records,
        ):
            assert track_mixpanel_event_in_background(EVENT, PROPERTIES) is None

        assert [r["event"] for r in records] == ["mixpanel_background_track_failed"]


class TestOnTheClient:
    def test_same_client_calls_as_inline(self, sender, monkeypatch):
        """PostHog client autospecced from the installed SDK: the queued send
        makes the same calls the inline one makes, with the caller's event."""
        import analytics.utils as analytics_utils
        from analytics.posthog_util import posthog_tracker
        from analytics.product_events import product_event_tracker
        from analytics.utils import (
            track_mixpanel_event,
            track_mixpanel_event_in_background,
        )

        client = create_autospec(Posthog, instance=True)
        clock = MagicMock()
        clock.time.return_value = 1234.5
        monkeypatch.setattr(analytics_utils, "time", clock)

        with patch.object(posthog_tracker, "client", client):
            track_mixpanel_event(EVENT, {**PROPERTIES, "time": 1234.5})
            inline = list(client.mock_calls)
            client.reset_mock()
            # Profiles are written once per process; forget the inline ones.
            product_event_tracker.reset_profile_cache()
            track_mixpanel_event_in_background(EVENT, dict(PROPERTIES)).result(5)
            queued = list(client.mock_calls)

        assert queued == inline
        # The enqueue time is the event time, as it was on Mixpanel.
        client.capture.assert_called_once_with(
            EVENT,
            distinct_id="user-1",
            properties={**PROPERTIES, "time": 1234.5},
            groups={"organization": "org-1"},
            timestamp=datetime.fromtimestamp(1234.5, tz=UTC),
        )
