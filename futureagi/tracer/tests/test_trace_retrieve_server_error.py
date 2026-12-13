"""Regression tests for TraceView.retrieve unexpected exception handling."""

import inspect
from types import SimpleNamespace
from unittest.mock import patch

from rest_framework import status

from tracer.views.trace import TraceView


def test_trace_retrieve_returns_500_on_unexpected_exception():
    view = TraceView()
    request = SimpleNamespace(
        user=SimpleNamespace(id=1, is_authenticated=True),
        organization=SimpleNamespace(id=1),
        query_params={},
        validated_query_data={},
        META={},
    )
    raw_retrieve = inspect.unwrap(TraceView.retrieve)
    with patch(
        "tracer.services.clickhouse.v2.query_builders.trace_detail.TraceDetailHandlerV2",
        side_effect=RuntimeError("boom"),
    ):
        response = raw_retrieve(
            view, request, pk="00000000-0000-0000-0000-000000000001"
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.status_code != status.HTTP_400_BAD_REQUEST
