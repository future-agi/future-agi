"""track_mixpanel_event_in_background: same event, sent off the caller's thread.

The caller must get control back before Mixpanel answers, every event must
still be sent exactly once with the caller's properties, and no Mixpanel or
pool failure may reach the caller. No database or network needed.
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.test import override_settings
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

    import analytics.mixpanel_util as mixpanel_util
    import analytics.utils as analytics_utils

    for module in (mixpanel_util, analytics_utils):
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
    """Mixpanel on, with track_event replaced by the test."""
    from analytics.mixpanel_util import mixpanel_tracker

    with (
        patch.object(mixpanel_tracker, "mp", MagicMock()),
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
    def test_without_a_token_nothing_is_queued_or_sent(self, sender):
        from analytics.mixpanel_util import mixpanel_tracker
        from analytics.utils import track_mixpanel_event_in_background

        with (
            patch.object(mixpanel_tracker, "mp", None),
            patch.object(mixpanel_tracker, "track_event") as track_event,
            patch.object(sender, "submit") as submit,
        ):
            assert track_mixpanel_event_in_background(EVENT, PROPERTIES) is None

        submit.assert_not_called()
        track_event.assert_not_called()


class TestQueued:
    def test_returns_before_mixpanel_answers_then_sends_once(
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

        enabled_tracker.side_effect = RuntimeError("mixpanel down")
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
        assert all("mixpanel down" in r["event"] for r in errors)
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


class TestOnTheWire:
    def test_same_three_requests_and_payload_as_inline(self, sender, monkeypatch):
        """Real Mixpanel client, HTTP stubbed: the queued send makes the same
        group, people and track requests the inline call makes."""
        from mixpanel import Consumer, Mixpanel

        import analytics.utils as analytics_utils
        from analytics.mixpanel_util import mixpanel_tracker
        from analytics.utils import (
            track_mixpanel_event,
            track_mixpanel_event_in_background,
        )

        calls: list[tuple[str, dict]] = []

        def fake_request(self, method, url, *args, **kwargs):
            calls.append((str(url), json.loads(kwargs["data"]["data"])))
            response = requests.Response()
            response.status_code = 200
            response._content = b'{"status": 1}'
            return response

        monkeypatch.setattr(requests.sessions.Session, "request", fake_request)
        client = Mixpanel("tok", consumer=Consumer(retry_limit=0))
        clock = MagicMock()
        clock.time.return_value = 1234.5
        monkeypatch.setattr(analytics_utils, "time", clock)

        with patch.object(mixpanel_tracker, "mp", client):
            track_mixpanel_event(EVENT, {**PROPERTIES, "time": 1234.5})
            inline = list(calls)
            calls.clear()
            track_mixpanel_event_in_background(EVENT, dict(PROPERTIES)).result(5)
            queued = list(calls)

        def comparable(sent):
            out = []
            for url, body in sent:
                body = json.loads(json.dumps(body))
                body.get("properties", {}).pop("$insert_id", None)
                body.pop("$time", None)
                out.append((url, body))
            return out

        assert [url for url, _ in queued] == [
            "https://api.mixpanel.com/groups",
            "https://api.mixpanel.com/engage",
            "https://api.mixpanel.com/track",
        ]
        assert comparable(queued) == comparable(inline)
        track = queued[-1][1]
        assert track["event"] == EVENT
        assert track["properties"]["time"] == 1234.5
        for key, value in PROPERTIES.items():
            assert track["properties"][key] == value
