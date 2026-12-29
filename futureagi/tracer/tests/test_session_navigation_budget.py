"""Tests for page-0-only session navigation and server execution cap."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services.clickhouse.read_budget import ReadDeadline, WallCappedAnalytics
from tracer.utils import session as session_utils


@pytest.mark.unit
def test_no_context_navigation_wraps_service_with_wall_capped_analytics():
    captured: dict = {}

    class FakeService:
        def execute_ch_query(self, query, params=None, timeout_ms=None, **kwargs):
            captured["kwargs"] = kwargs
            captured["timeout_ms"] = timeout_ms
            return SimpleNamespace(data=[])

    class FakeBuilder:
        def __init__(self, **kwargs):
            pass

        def build_session_navigation_query(self, message_refs=False):
            return "SELECT 1", {}

    request = SimpleNamespace(query_params={}, data={})
    deadline = ReadDeadline.start(30_000)

    with (
        patch(
            "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
            return_value=FakeService(),
        ),
        patch(
            "tracer.services.clickhouse.v2.query_builders.session_analytics."
            "SessionAnalyticsQueryBuilderV2",
            FakeBuilder,
        ),
        patch(
            "tracer.services.clickhouse.read_budget.WallCappedAnalytics",
            wraps=WallCappedAnalytics,
        ) as wrapped_cls,
    ):
        result = session_utils._try_session_navigation_ch(
            request, "proj-1", "sess-1", {}, deadline=deadline
        )

    assert result is None
    assert wrapped_cls.call_count == 1
    cap = captured["kwargs"].get("server_execution_cap_ms")
    assert cap is not None
    assert cap <= session_utils.NAVIGATION_SCAN_CAP_MS
