"""The span time that picks a custom model's price is parsed and defaulted once."""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from tracer.utils import otel
from tracer.views import observation_span as span_view

NANOS = 1_700_000_000 * 10**9


def _near_now(value):
    return abs(timezone.now() - value) < timedelta(minutes=1)


@pytest.mark.parametrize("otel_span", [{}, {"start_time": 0}, {"start_time": None}])
def test_a_span_without_a_start_time_is_priced_now(otel_span):
    assert _near_now(otel.otel_span_start(otel_span))


def test_a_span_start_time_in_nanoseconds_is_kept():
    start = otel.otel_span_start({"start_time": NANOS})

    assert timezone.is_aware(start)
    assert start.timestamp() == 1_700_000_000


def test_a_request_start_time_is_parsed_to_an_aware_datetime():
    parsed = span_view.request_span_time("2026-03-01T10:00:00Z")

    assert isinstance(parsed, datetime)
    assert timezone.is_aware(parsed)
    assert parsed.year == 2026 and parsed.month == 3


def test_a_naive_request_start_time_is_made_aware():
    assert timezone.is_aware(span_view.request_span_time("2026-03-01T10:00:00"))


def test_a_missing_request_start_time_means_now():
    assert span_view.request_span_time(None) is None


@pytest.mark.parametrize("bad", ["garbage", "2026-13-45", 12.5, {"a": 1}])
def test_a_malformed_request_start_time_is_refused(bad):
    with pytest.raises(ValueError):
        span_view.request_span_time(bad)


@pytest.mark.integration
@pytest.mark.api
def test_bulk_create_prices_with_a_parsed_start_time(auth_client, project, trace):
    with patch(
        "tracer.views.observation_span.calculate_cost_from_tokens", return_value=0.5
    ) as priced:
        response = auth_client.post(
            "/tracer/observation-span/bulk_create/",
            {
                "spans": [
                    {
                        "project": str(project.id),
                        "trace": str(trace.id),
                        "name": "Priced span",
                        "observation_type": "llm",
                        "model": "m",
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "start_time": "2026-03-01T10:00:00Z",
                    }
                ]
            },
            format="json",
        )

    assert response.status_code == 200, response.content
    assert isinstance(priced.call_args.kwargs["span_time"], datetime)


@pytest.mark.integration
@pytest.mark.api
def test_bulk_create_refuses_a_malformed_start_time_before_pricing(
    auth_client, project, trace
):
    with patch(
        "tracer.views.observation_span.calculate_cost_from_tokens", return_value=0.5
    ) as priced:
        response = auth_client.post(
            "/tracer/observation-span/bulk_create/",
            {
                "spans": [
                    {
                        "project": str(project.id),
                        "trace": str(trace.id),
                        "name": "Bad time",
                        "observation_type": "llm",
                        "model": "m",
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "start_time": "garbage",
                    }
                ]
            },
            format="json",
        )

    assert response.status_code == 400, response.content
    priced.assert_not_called()
