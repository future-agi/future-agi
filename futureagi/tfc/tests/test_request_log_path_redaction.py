"""Request logs and middleware drop span/trace update IDs and link tokens."""

import logging
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.http import HttpResponse
from django.test import RequestFactory
from structlog.testing import capture_logs

from ee.usage.middleware.ee import EEFeatureMiddleware
from tfc.middleware.auth_monitoring import AuthMonitoringMiddleware
from tfc.middleware.posthog_middleware import PostHogMiddleware
from tfc.middleware.query_timeout import QueryTimeoutMiddleware
from tfc.utils.path_redaction import TokenPathFilter

SPAN_ID = "span-opaque-detail-987654"
TRACE_UUID = "6f1c2a9e-4b7d-4e2f-9a1b-0c3d5e7f9a1b"
SHARE_TOKEN = "q7Vb2kXo9TzR4mWn8sLc1yHd6pEa3uJf0gKi5tNw"


@pytest.mark.unit
class TestTokenPathFilterUpdateDetailPaths:
    def test_django_request_4xx_redacts_span_and_trace_update_ids(self):
        rf = RequestFactory()
        filt = TokenPathFilter()

        for method, raw_path, expected_path, secret_part in [
            (
                "put",
                f"/tracer/observation-span/{SPAN_ID}/",
                "/tracer/observation-span/:id/",
                SPAN_ID,
            ),
            (
                "patch",
                f"/tracer/trace/{TRACE_UUID}/",
                "/tracer/trace/:id/",
                TRACE_UUID,
            ),
            (
                "get",
                f"/tracer/shared/{SHARE_TOKEN}/",
                "/tracer/shared/[token]/",
                SHARE_TOKEN,
            ),
        ]:
            req = getattr(rf, method)(raw_path)
            record = logging.LogRecord(
                name="django.request",
                level=logging.WARNING,
                pathname=__file__,
                lineno=1,
                msg="Bad Request: %s",
                args=(raw_path,),
                exc_info=None,
            )
            record.request = req

            assert filt.filter(record) is True
            rendered = record.getMessage()
            assert rendered == f"Bad Request: {expected_path}"
            assert secret_part not in rendered

    def test_django_request_get_span_detail_keeps_path_unchanged(self):
        rf = RequestFactory()
        filt = TokenPathFilter()
        raw_path = f"/tracer/observation-span/{SPAN_ID}/"
        record = logging.LogRecord(
            name="django.request",
            level=logging.WARNING,
            pathname=__file__,
            lineno=1,
            msg="Not Found: %s",
            args=(raw_path,),
            exc_info=None,
        )
        record.request = rf.get(raw_path)

        assert filt.filter(record) is True
        assert record.getMessage() == f"Not Found: {raw_path}"


@pytest.mark.unit
class TestMiddlewareRequestPathRedaction:
    def test_query_timeout_middleware_redacts_update_detail_and_token_paths(self):
        rf = RequestFactory()
        middleware = QueryTimeoutMiddleware(lambda _req: HttpResponse("ok"))
        fake_cursor = MagicMock()
        fake_cursor.__enter__.return_value = fake_cursor

        for req, expected, secret_part in [
            (
                rf.put(f"/tracer/observation-span/{SPAN_ID}/"),
                "/tracer/observation-span/:id/",
                SPAN_ID,
            ),
            (
                rf.get(f"/tracer/shared/{SHARE_TOKEN}/"),
                "/tracer/shared/[token]/",
                SHARE_TOKEN,
            ),
        ]:
            with (
                patch(
                    "tfc.middleware.query_timeout.connection.cursor",
                    return_value=fake_cursor,
                ),
                patch(
                    "tfc.middleware.query_timeout.time.time",
                    side_effect=[0.0, 12.5],
                ),
                capture_logs() as logs,
            ):
                middleware(req)

            slow = [e for e in logs if e.get("event") == "slow_request"]
            assert len(slow) == 1
            assert slow[0]["path"] == expected
            assert secret_part not in slow[0]["path"]

    def test_auth_monitoring_middleware_redacts_update_detail_and_token_paths(self):
        rf = RequestFactory()
        middleware = AuthMonitoringMiddleware(
            lambda _req: HttpResponse("forbidden", status=403)
        )

        for req, expected, secret_part in [
            (
                rf.patch(f"/tracer/trace/{TRACE_UUID}/"),
                "/tracer/trace/:id/",
                TRACE_UUID,
            ),
            (
                rf.get(f"/tracer/shared/{SHARE_TOKEN}/"),
                "/tracer/shared/[token]/",
                SHARE_TOKEN,
            ),
        ]:
            req.user = SimpleNamespace(is_authenticated=True, username="alice")
            with capture_logs() as logs:
                middleware(req)

            assert len(logs) == 1
            assert expected in logs[0]["event"]
            assert secret_part not in logs[0]["event"]

    def test_ee_feature_middleware_redacts_update_detail_and_token_paths(
        self, monkeypatch
    ):
        rf = RequestFactory()
        middleware = EEFeatureMiddleware(lambda _req: HttpResponse("ok"))
        monkeypatch.setattr(
            "ee.usage.middleware.ee.DeploymentMode.is_cloud",
            staticmethod(lambda: False),
        )
        monkeypatch.setattr(
            "ee.usage.middleware.ee.DeploymentMode.is_ee",
            staticmethod(lambda: True),
        )
        monkeypatch.setattr(
            "ee.usage.middleware.ee.DeploymentMode.get_mode",
            staticmethod(lambda: "ee"),
        )
        monkeypatch.setattr(
            "ee.usage.middleware.ee.EE_FEATURE_PATHS",
            {"/tracer/": "tracer_ee"},
        )
        fake_entitlements = ModuleType("ee.usage.services.entitlements")
        fake_entitlements.Entitlements = SimpleNamespace(
            has_feature_unified=staticmethod(lambda _org_id, _feature: False)
        )
        monkeypatch.setitem(
            sys.modules, "ee.usage.services.entitlements", fake_entitlements
        )

        for req, expected, secret_part in [
            (
                rf.put(f"/tracer/observation-span/{SPAN_ID}/"),
                "/tracer/observation-span/:id/",
                SPAN_ID,
            ),
            (
                rf.get(f"/tracer/shared/{SHARE_TOKEN}/"),
                "/tracer/shared/[token]/",
                SHARE_TOKEN,
            ),
        ]:
            with capture_logs() as logs:
                resp = middleware(req)

            assert resp.status_code == 402
            blocked = [e for e in logs if e.get("event") == "ee_feature_blocked"]
            assert len(blocked) == 1
            assert blocked[0]["path"] == expected
            assert secret_part not in blocked[0]["path"]

    def test_posthog_middleware_redacts_update_detail_and_token_paths(self):
        rf = RequestFactory()
        middleware = PostHogMiddleware(lambda _req: HttpResponse("ok", status=200))
        captured = []
        fake_tracker = SimpleNamespace(
            is_enabled=True,
            capture=lambda **kwargs: captured.append(kwargs),
        )
        middleware._tracker = fake_tracker

        for idx, (req, expected, secret_part) in enumerate(
            [
                (
                    rf.patch(f"/tracer/trace/{TRACE_UUID}/"),
                    "/tracer/trace/:id/",
                    TRACE_UUID,
                ),
                (
                    rf.get(f"/tracer/shared/{SHARE_TOKEN}/"),
                    "/tracer/shared/[token]/",
                    SHARE_TOKEN,
                ),
            ]
        ):
            req.user = SimpleNamespace(
                id="user-1",
                email="alice@example.com",
                is_authenticated=True,
                organization=None,
            )
            middleware(req)
            assert captured[idx]["properties"]["path"] == expected
            assert secret_part not in captured[idx]["properties"]["path"]

        assert len(captured) == 2
