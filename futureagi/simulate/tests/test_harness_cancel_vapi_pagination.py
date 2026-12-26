"""Vapi cancel confirmation pagination, 429 backoff, and read-budget scaling tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests

from simulate.services import harness_cancel
from simulate.services.harness_cancel import (
    ProviderCalls,
    ProviderCallsActive,
    _call_read_budget_seconds,
    _known_calls,
    _vapi_calls,
    _vapi_list_page_limit,
)
from simulate.tasks.hosted_harness_cancel import confirm_hosted_harness_provider_cancel


def _ok(body, status_code=200, headers=None):
    return SimpleNamespace(
        status_code=status_code,
        headers=headers or {},
        json=lambda: body,
        raise_for_status=lambda: None,
    )


def _rate_limited(retry_after=None):
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}

    def raise_for_status():
        raise requests.HTTPError(
            response=SimpleNamespace(status_code=429, headers=headers)
        )

    return SimpleNamespace(
        status_code=429,
        headers=headers,
        json=lambda: {},
        raise_for_status=raise_for_status,
    )


def _make_vapi_pages(
    total: int, *, status: str = "ended", base: datetime | None = None
):
    origin = base or datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
    calls = [
        {
            "id": f"call-{i:04d}",
            "status": status,
            "type": "vapi.websocketCall",
            "createdAt": (origin - timedelta(seconds=i)).isoformat(),
        }
        for i in range(total)
    ]
    return calls


def test_known_vapi_calls_paginate_with_created_at_lt_without_per_call_gets():
    all_calls = _make_vapi_pages(250)
    call_ids = [c["id"] for c in all_calls]
    seen_urls: list[str] = []
    seen_cursors: list[str | None] = []

    def fake_get(url, *, params=None, headers=None, timeout=10):
        seen_urls.append(url)
        cursor = (params or {}).get("createdAtLt")
        seen_cursors.append(cursor)
        limit = int((params or {}).get("limit", 100))
        if cursor is None:
            page = all_calls[:limit]
        else:
            page = [c for c in all_calls if c["createdAt"] < cursor][:limit]
        return _ok(page)

    ended: set[str] = set()
    since = datetime(2026, 12, 18, 11, 0, 0, tzinfo=UTC)
    with patch.object(harness_cancel.requests, "get", side_effect=fake_get):
        outcome = _known_calls("vapi", "k", "asst-1", since, call_ids, ended)

    assert outcome is ProviderCalls.ENDED
    assert len(ended) == 250
    assert seen_urls == ["https://api.vapi.ai/call"] * 3
    assert seen_cursors[0] is None
    assert seen_cursors[1] == all_calls[99]["createdAt"]
    assert seen_cursors[2] == all_calls[199]["createdAt"]


def test_vapi_pagination_stops_early_once_all_known_calls_are_covered():
    all_calls = _make_vapi_pages(250)
    wanted = [c["id"] for c in all_calls[:5]]
    calls_made = 0

    def fake_get(url, *, params=None, headers=None, timeout=10):
        nonlocal calls_made
        calls_made += 1
        return _ok(all_calls[:100])

    ended: set[str] = set()
    since = datetime(2026, 12, 18, 11, 0, 0, tzinfo=UTC)
    with patch.object(harness_cancel.requests, "get", side_effect=fake_get):
        outcome = _known_calls("vapi", "k", "asst-1", since, wanted, ended)

    assert outcome is ProviderCalls.ENDED
    assert calls_made == 1
    assert ended == set(wanted)


def test_vapi_pagination_guards_against_stalled_cursor():
    same_ts = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC).isoformat()
    stalled_page = [
        {
            "id": f"call-{i:03d}",
            "status": "ended",
            "type": "vapi.websocketCall",
            "createdAt": same_ts,
        }
        for i in range(100)
    ]
    list_calls = 0

    def fake_get(url, *, params=None, headers=None, timeout=10):
        nonlocal list_calls
        if url == "https://api.vapi.ai/call":
            list_calls += 1
            return _ok(stalled_page)
        return _ok({"id": "missing-call", "status": "ended"})

    ended: set[str] = set()
    since = datetime(2026, 12, 18, 11, 0, 0, tzinfo=UTC)
    with patch.object(harness_cancel.requests, "get", side_effect=fake_get):
        outcome = _known_calls(
            "vapi", "k", "asst-1", since, ["call-000", "missing-call"], ended
        )

    assert outcome is ProviderCalls.ENDED
    assert list_calls == 2
    assert ended == {"call-000", "missing-call"}


def test_vapi_window_fallback_paginates_with_created_at_lt():
    all_calls = _make_vapi_pages(150)

    def fake_get(url, *, params=None, headers=None, timeout=10):
        cursor = (params or {}).get("createdAtLt")
        limit = int((params or {}).get("limit", 100))
        if cursor is None:
            return _ok(all_calls[:limit])
        return _ok([c for c in all_calls if c["createdAt"] < cursor][:limit])

    since = datetime(2026, 12, 18, 11, 0, 0, tzinfo=UTC)
    with patch.object(harness_cancel.requests, "get", side_effect=fake_get):
        assert _vapi_calls("k", "asst-1", since) is ProviderCalls.ENDED

    # Full page without timestamps still fails closed as TOO_MANY_CALLS.
    no_ts_page = [{"type": "vapi.websocketCall", "status": "ended"}] * 100
    with patch.object(harness_cancel.requests, "get", return_value=_ok(no_ts_page)):
        assert _vapi_calls("k", "asst-1", since) is ProviderCalls.TOO_MANY_CALLS


def test_vapi_429_retries_inline_with_short_retry_after_and_succeeds():
    responses = [
        _rate_limited(retry_after=1),
        _ok([{"id": "c1", "status": "ended"}]),
    ]
    sleeps: list[float] = []
    ended: set[str] = set()
    since = datetime(2026, 12, 18, 11, 0, 0, tzinfo=UTC)

    with (
        patch.object(harness_cancel.requests, "get", side_effect=responses),
        patch.object(harness_cancel.time, "sleep", side_effect=sleeps.append),
    ):
        outcome = _known_calls("vapi", "k", "asst-1", since, ["c1"], ended)

    assert outcome is ProviderCalls.ENDED
    assert sleeps == [1.0]
    assert ended == {"c1"}


def test_vapi_429_with_long_retry_after_returns_rate_limited_not_unreachable():
    job = SimpleNamespace(
        id="job-429",
        current_attempt_number=1,
        cancel_requested_at=datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC),
        payload={"agent": {"connector": "vapi", "config": {"assistant_id": "asst-1"}}},
    )
    attempt = SimpleNamespace(created_at=datetime(2026, 12, 18, 11, 55, 0, tzinfo=UTC))
    remembered: dict[str, object] = {}

    class FakeAttemptManager:
        def filter(self, **kwargs):
            return SimpleNamespace(first=lambda: attempt)

    with (
        patch.object(
            harness_cancel.HostedHarnessAttempt,
            "no_workspace_objects",
            FakeAttemptManager(),
        ),
        patch.object(
            harness_cancel, "_job_secrets", return_value={"VAPI_API_KEY": "k"}
        ),
        patch.object(harness_cancel, "run_call_ids", return_value=["c1"]),
        patch.object(harness_cancel, "check_memory", return_value={}),
        patch.object(
            harness_cancel,
            "remember_check",
            side_effect=lambda _j, **kw: remembered.update(kw),
        ),
        patch.object(
            harness_cancel.requests, "get", return_value=_rate_limited(retry_after=30)
        ),
        patch.object(harness_cancel.time, "sleep") as sleep_mock,
    ):
        outcome = harness_cancel.provider_calls(job)

    assert outcome is ProviderCalls.RATE_LIMITED
    assert remembered.get("retry_after") == 30.0
    sleep_mock.assert_not_called()


def test_call_read_budget_and_page_limit_scale_within_bounds():
    assert _call_read_budget_seconds(10) == 40.0
    assert _call_read_budget_seconds(100) == 40.0
    assert _call_read_budget_seconds(200) == 65.0
    assert _call_read_budget_seconds(2000) == 120.0

    with patch.object(harness_cancel, "_CALL_READ_BUDGET_SECONDS", 0):
        assert _call_read_budget_seconds(500) == 0.0

    assert _vapi_list_page_limit(50) == 10
    assert _vapi_list_page_limit(1200) == 14
    assert _vapi_list_page_limit(20000) == 50


def test_confirm_task_retries_rate_limited_within_check_window():
    now = datetime(2026, 12, 18, 12, 1, 0, tzinfo=UTC)
    job = SimpleNamespace(
        id="job-rl-1",
        state=harness_cancel.HostedHarnessJob.State.CANCELED,
        cancel_requested_at=now - timedelta(minutes=1),
        cancel_confirmed_by="",
    )

    class FakeJobManager:
        def get(self, **kwargs):
            return job

    recorded: list[tuple[str, str]] = []
    with (
        patch.object(
            harness_cancel.HostedHarnessJob, "no_workspace_objects", FakeJobManager()
        ),
        patch.object(
            harness_cancel, "provider_calls", return_value=ProviderCalls.RATE_LIMITED
        ),
        patch.object(harness_cancel, "check_memory", return_value={}),
        patch.object(harness_cancel, "forget_check"),
        patch.object(
            harness_cancel,
            "record_confirmation",
            side_effect=lambda jid, by: recorded.append((jid, by)),
        ),
        patch("django.utils.timezone.now", return_value=now),
    ):
        with pytest.raises(ProviderCallsActive):
            confirm_hosted_harness_provider_cancel._original_func("job-rl-1")
        assert recorded == []

        # After the check window elapses, RATE_LIMITED falls back to PROVIDER_UNCHECKED.
        job.cancel_requested_at = now - timedelta(minutes=6)
        result = confirm_hosted_harness_provider_cancel._original_func("job-rl-1")
        assert result == {"job_id": "job-rl-1", "confirmed": False}
        assert recorded == [
            ("job-rl-1", harness_cancel.Confirmation.PROVIDER_UNCHECKED)
        ]
