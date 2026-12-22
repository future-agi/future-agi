"""Unit tests for bounded Vapi call-detail retries when call attributes are missing."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import requests

from tracer.constants.external_endpoints import ObservabilityRoutes
from tracer.services.observability_providers import (
    VAPI_DETAIL_RETRY_ATTEMPTS,
    VAPI_DETAIL_RETRY_BUDGET_SECONDS,
    VAPI_DETAIL_RETRY_DELAYS_SECONDS,
    VAPI_DETAIL_RETRY_MAX_CALLS_PER_BATCH,
    ObservabilityService,
    _vapi_call_missing_attributes,
)


def _fake_response(status_code: int = 200, *, payload=None, headers=None):
    resp = SimpleNamespace(
        status_code=status_code,
        headers=headers or {},
        json=lambda: payload,
    )

    def _raise_for_status():
        if status_code >= 400:
            raise requests.HTTPError(f"HTTP {status_code}", response=resp)

    resp.raise_for_status = _raise_for_status
    return resp


def test_ended_vapi_call_missing_attributes_retries_and_recovers_on_second_attempt():
    provider = SimpleNamespace(id=uuid.uuid4())
    config = SimpleNamespace(api_key="vapi-key", assistant_id="asst-1")
    sparse_call = {
        "id": "call-missing-1",
        "status": "ended",
        "updatedAt": "2026-12-22T00:00:00Z",
    }
    still_sparse = {
        "id": "call-missing-1",
        "status": "ended",
        "updatedAt": "2026-12-22T00:00:01Z",
    }
    hydrated_call = {
        "id": "call-missing-1",
        "status": "ended",
        "updatedAt": "2026-12-22T00:00:02Z",
        "messages": [{"role": "user", "message": "Hello"}],
        "artifact": {"recordingUrl": "https://cdn.example/call-missing-1.wav"},
    }
    sleeps: list[float] = []

    with (
        patch(
            "tracer.services.observability_providers.requests.get",
            side_effect=[
                _fake_response(200, payload=[sparse_call]),
                _fake_response(200, payload=still_sparse),
                _fake_response(200, payload=hydrated_call),
            ],
        ) as mock_get,
        patch(
            "tracer.services.observability_providers._sleep",
            side_effect=sleeps.append,
        ),
    ):
        logs = ObservabilityService._fetch_vapi_logs(provider, config)

    assert logs == [hydrated_call]
    assert mock_get.call_count == 3
    assert (
        mock_get.call_args_list[1].args[0]
        == f"{ObservabilityRoutes.VAPI_CALL_URL.value}/call-missing-1"
    )
    assert sleeps == list(VAPI_DETAIL_RETRY_DELAYS_SECONDS[:2])


def test_ended_vapi_call_with_attributes_or_non_ended_call_skips_detail_retry():
    provider = SimpleNamespace(id=uuid.uuid4())
    config = SimpleNamespace(api_key="vapi-key", assistant_id="asst-1")
    complete_call = {
        "id": "call-complete",
        "status": "ended",
        "messages": [{"role": "assistant", "message": "Hi"}],
    }
    in_progress_call = {
        "id": "call-live",
        "status": "in-progress",
    }
    sleeps: list[float] = []

    with (
        patch(
            "tracer.services.observability_providers.requests.get",
            return_value=_fake_response(200, payload=[complete_call, in_progress_call]),
        ) as mock_get,
        patch(
            "tracer.services.observability_providers._sleep",
            side_effect=sleeps.append,
        ),
    ):
        logs = ObservabilityService._fetch_vapi_logs(provider, config)

    assert logs == [complete_call, in_progress_call]
    assert mock_get.call_count == 1
    assert sleeps == []


def test_vapi_missing_attributes_retry_is_bounded_and_tolerates_detail_errors():
    provider = SimpleNamespace(id=uuid.uuid4())
    config = SimpleNamespace(api_key="vapi-key", assistant_id="asst-1")
    sparse_call = {"id": "call-err", "status": "ended"}
    sleeps: list[float] = []

    with (
        patch(
            "tracer.services.observability_providers.requests.get",
            side_effect=[
                _fake_response(200, payload=[sparse_call]),
                requests.ConnectionError("transient network error"),
                _fake_response(502, payload={"error": "bad gateway"}),
            ],
        ) as mock_get,
        patch(
            "tracer.services.observability_providers._sleep",
            side_effect=sleeps.append,
        ),
    ):
        logs = ObservabilityService._fetch_vapi_logs(provider, config)

    assert logs == [sparse_call]
    assert mock_get.call_count == 1 + VAPI_DETAIL_RETRY_ATTEMPTS
    assert len(sleeps) == VAPI_DETAIL_RETRY_ATTEMPTS


def test_vapi_detail_identity_mismatch_is_rejected():
    provider = SimpleNamespace(id=uuid.uuid4())
    config = SimpleNamespace(api_key="vapi-key", assistant_id="asst-1")
    sparse_call = {"id": "call-expected", "status": "ended"}
    wrong_call = {
        "id": "call-other",
        "status": "ended",
        "messages": [{"role": "user", "message": "Wrong call"}],
    }

    with (
        patch(
            "tracer.services.observability_providers.requests.get",
            side_effect=[
                _fake_response(200, payload=[sparse_call]),
                _fake_response(200, payload=wrong_call),
                _fake_response(200, payload=wrong_call),
            ],
        ),
        patch("tracer.services.observability_providers._sleep"),
    ):
        logs = ObservabilityService._fetch_vapi_logs(provider, config)

    assert logs == [sparse_call]


def test_vapi_missing_attributes_retry_respects_per_batch_cap():
    provider = SimpleNamespace(id=uuid.uuid4())
    config = SimpleNamespace(api_key="vapi-key", assistant_id="asst-1")
    batch_size = VAPI_DETAIL_RETRY_MAX_CALLS_PER_BATCH + 3
    sparse_calls = [{"id": f"call-{i}", "status": "ended"} for i in range(batch_size)]

    def _side_effect(url, **kwargs):
        if url == ObservabilityRoutes.VAPI_CALL_URL.value:
            return _fake_response(200, payload=sparse_calls)
        call_id = url.rsplit("/", 1)[-1]
        return _fake_response(
            200,
            payload={
                "id": call_id,
                "status": "ended",
                "costs": [{"type": "model", "promptTokens": 5}],
            },
        )

    with (
        patch(
            "tracer.services.observability_providers.requests.get",
            side_effect=_side_effect,
        ) as mock_get,
        patch("tracer.services.observability_providers._sleep"),
    ):
        logs = ObservabilityService._fetch_vapi_logs(provider, config)

    assert len(logs) == batch_size
    assert mock_get.call_count == 1 + VAPI_DETAIL_RETRY_MAX_CALLS_PER_BATCH
    assert all(
        not _vapi_call_missing_attributes(logs[i])
        for i in range(VAPI_DETAIL_RETRY_MAX_CALLS_PER_BATCH)
    )
    assert all(
        _vapi_call_missing_attributes(logs[i])
        for i in range(VAPI_DETAIL_RETRY_MAX_CALLS_PER_BATCH, batch_size)
    )


def test_unsafe_vapi_call_ids_are_rejected_with_zero_http_calls():
    provider = SimpleNamespace(id=uuid.uuid4())
    config = SimpleNamespace(api_key="vapi-key", assistant_id="asst-1")
    unsafe_ids = ["..", "../x", ".", "a/b", "a\\b", "a?b", "a#b", "a b", "a\nb"]
    sparse_calls = [{"id": cid, "status": "ended"} for cid in unsafe_ids]

    for cid in unsafe_ids:
        assert not _vapi_call_missing_attributes({"id": cid, "status": "ended"})

    with (
        patch(
            "tracer.services.observability_providers.requests.get",
            return_value=_fake_response(200, payload=sparse_calls),
        ) as mock_get,
        patch("tracer.services.observability_providers._sleep") as mock_sleep,
    ):
        logs = ObservabilityService._fetch_vapi_logs(provider, config)
        assert logs == sparse_calls
        assert mock_get.call_count == 1
        mock_sleep.assert_not_called()

    with patch("tracer.services.observability_providers.requests.get") as direct_get:
        for cid in ("..", "../x"):
            assert (
                ObservabilityService._fetch_vapi_call_detail(
                    cid, headers={"Authorization": "Bearer vapi-key"}
                )
                is None
            )
        direct_get.assert_not_called()


def test_vapi_missing_attributes_retry_stops_when_monotonic_budget_exhausted():
    provider = SimpleNamespace(id=uuid.uuid4())
    config = SimpleNamespace(api_key="vapi-key", assistant_id="asst-1")
    sparse_calls = [
        {"id": "call-budget-1", "status": "ended"},
        {"id": "call-budget-2", "status": "ended"},
    ]
    hydrated_first = {
        "id": "call-budget-1",
        "status": "ended",
        "messages": [{"role": "user", "message": "Recovered"}],
    }
    now = [100.0]

    def _fake_monotonic():
        return now[0]

    def _fake_sleep(seconds):
        now[0] += seconds

    def _side_effect(url, **kwargs):
        if url == ObservabilityRoutes.VAPI_CALL_URL.value:
            return _fake_response(200, payload=sparse_calls)
        now[0] += VAPI_DETAIL_RETRY_BUDGET_SECONDS
        return _fake_response(200, payload=hydrated_first)

    with (
        patch(
            "tracer.services.observability_providers.requests.get",
            side_effect=_side_effect,
        ) as mock_get,
        patch(
            "tracer.services.observability_providers.time.monotonic",
            side_effect=_fake_monotonic,
        ),
        patch(
            "tracer.services.observability_providers._sleep",
            side_effect=_fake_sleep,
        ),
    ):
        logs = ObservabilityService._fetch_vapi_logs(provider, config)

    assert logs == [hydrated_first, sparse_calls[1]]
    assert mock_get.call_count == 2
