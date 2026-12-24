"""Server-side analytics and alert webhooks stay off the network without a key.

PostHog (POSTHOG_API_KEY), which also carries the product events that went to
Mixpanel before TH-11673, and the internal-alert Slack webhook
(ERROR_LOGS_WEBHOOK) run inline on signup and login. A self-hosted install
leaves both empty, so each must then make no request and log nothing above
debug; and each must still send once its key is set. No database or network
needed.
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.test import override_settings
from slack_sdk import WebhookClient
from structlog.testing import capture_logs


@pytest.fixture
def outbound_calls(monkeypatch):
    """Record every outbound ``requests`` / Slack webhook call instead of sending it."""
    calls: list[tuple[str, str, str]] = []

    def fake_session_request(self, method, url, *args, **kwargs):
        calls.append(("requests", str(method).upper(), str(url)))
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"status": 1}'
        response.url = str(url)
        return response

    def fake_webhook_send(self, *args, **kwargs):
        calls.append(("slack", "POST", str(getattr(self, "url", ""))))
        return MagicMock(status_code=200, body="ok")

    monkeypatch.setattr(requests.sessions.Session, "request", fake_session_request)
    monkeypatch.setattr(WebhookClient, "send", fake_webhook_send)
    return calls


@pytest.fixture(autouse=True)
def _capturable_module_loggers(monkeypatch):
    """Give each module under test a fresh structlog proxy.

    posthog_util builds its tracker at import, which logs. When a full session
    imports it during collection, structlog is still configured to cache, so
    the module loggers keep the processors of that moment and
    ``capture_logs()`` would see nothing they log afterwards.
    """
    import structlog

    import analytics.posthog_util as posthog_util
    import analytics.product_events as product_events
    import analytics.utils as analytics_utils

    for module in (product_events, posthog_util, analytics_utils):
        monkeypatch.setattr(module, "logger", structlog.get_logger(module.__name__))


def _above_debug(records):
    return [r for r in records if r.get("log_level") not in ("debug", None)]


@pytest.fixture
def fresh_token_notice(monkeypatch):
    """Let the tracker emit its one-time "no key" notice again."""
    import analytics.posthog_util as posthog_util

    monkeypatch.setattr(posthog_util, "_token_warning_logged", False)


def _user_and_org():
    user = MagicMock()
    user.id = "user-1"
    user.email = "lead@example.com"
    user.name = "Ada Lovelace"
    org = MagicMock()
    org.id = "org-1"
    org.display_name = "Analytical Engines"
    return user, org


class TestProductEvents:
    """The server-side product events (formerly Mixpanel) ride on PostHog."""

    def test_no_key_no_client_no_request_no_noise(
        self, monkeypatch, outbound_calls, fresh_token_notice
    ):
        from analytics.posthog_util import PostHogTracker
        from analytics.product_events import ProductEventTracker

        monkeypatch.delenv("POSTHOG_API_KEY", raising=False)
        user, org = _user_and_org()
        with (
            patch("analytics.posthog_util.Posthog") as client,
            capture_logs() as records,
        ):
            tracker = ProductEventTracker(posthog=PostHogTracker())
            tracker.set_details(user)
            tracker.track_event("Login_clicked", {"$user_id": "user-1"})
            tracker.update_org_details(
                org.id, org.display_name, "self-hosted", user_id=user.id
            )

        client.assert_not_called()
        assert tracker.client is None
        assert outbound_calls == []
        assert _above_debug(records) == []

    def test_a_blank_key_counts_as_unset(self, monkeypatch, outbound_calls):
        from analytics.posthog_util import PostHogTracker
        from analytics.product_events import ProductEventTracker

        monkeypatch.setenv("POSTHOG_API_KEY", "   ")
        with patch("analytics.posthog_util.Posthog") as client:
            tracker = ProductEventTracker(posthog=PostHogTracker())
            tracker.track_event("Login_clicked", {"$user_id": "user-1"})

        client.assert_not_called()
        assert tracker.client is None
        assert outbound_calls == []

    def test_a_mixpanel_token_alone_sends_nothing(self, monkeypatch, outbound_calls):
        """MIX_PANEL_TOKEN is no longer read: only a PostHog key turns
        server-side product events on."""
        from analytics.posthog_util import PostHogTracker
        from analytics.product_events import ProductEventTracker

        monkeypatch.delenv("POSTHOG_API_KEY", raising=False)
        monkeypatch.setenv("MIX_PANEL_TOKEN", "mp-test-token")
        with patch("analytics.posthog_util.Posthog") as client:
            tracker = ProductEventTracker(posthog=PostHogTracker())
            tracker.track_event("Login_clicked", {"$user_id": "user-1"})

        client.assert_not_called()
        assert outbound_calls == []

    def test_with_a_key_events_go_to_the_posthog_client(self, monkeypatch):
        from analytics.posthog_util import PostHogTracker
        from analytics.product_events import ProductEventTracker

        monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
        with patch("analytics.posthog_util.Posthog") as client:
            tracker = ProductEventTracker(posthog=PostHogTracker())
            tracker.track_event(
                "Login_clicked",
                {"$user_id": "user-1", "org_id": ["org-1"], "org_name": "Acme"},
            )

        client.return_value.capture.assert_called_once_with(
            "Login_clicked",
            distinct_id="user-1",
            properties={"$user_id": "user-1", "org_id": ["org-1"], "org_name": "Acme"},
            groups={"organization": "org-1"},
        )

    def test_set_details_never_fails_the_signup(self, monkeypatch):
        """``first_signup`` calls this inline; an analytics fault must not
        turn into a failed signup."""
        from analytics.posthog_util import PostHogTracker
        from analytics.product_events import ProductEventTracker

        monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
        with patch("analytics.posthog_util.Posthog"):
            tracker = ProductEventTracker(posthog=PostHogTracker())
        tracker.client.group_identify.side_effect = RuntimeError("rejected")
        user, org = _user_and_org()

        with (
            patch(
                "analytics.product_events.get_current_organization", return_value=org
            ),
            patch("analytics.product_events.OrganizationSubscription", None),
            capture_logs() as records,
        ):
            tracker.set_details(user)

        assert [r["event"] for r in records if r["log_level"] == "error"] == [
            "product_analytics_set_details_failed"
        ]


class TestPostHog:
    @pytest.mark.parametrize(
        ("self_hosted", "do_not_track", "analytics", "expected"),
        [
            (True, "1", "on", False),
            (True, "0", "off", False),
            (True, "0", "on", True),
            (False, "1", "on", True),
        ],
    )
    def test_opt_out_only_disables_self_hosted_tracker(
        self,
        monkeypatch,
        self_hosted,
        do_not_track,
        analytics,
        expected,
    ):
        from analytics.posthog_util import posthog_tracker
        from tfc.deployment_telemetry import config

        monkeypatch.setattr(posthog_tracker, "client", object())
        monkeypatch.setattr(config, "is_self_hosted_deployment", lambda: self_hosted)
        monkeypatch.setenv("DO_NOT_TRACK", do_not_track)
        monkeypatch.setenv("FUTURE_AGI_ANALYTICS", analytics)
        monkeypatch.delenv("FUTURE_AGI_TELEMETRY_DISABLED", raising=False)

        assert posthog_tracker.is_enabled is expected

    def test_no_key_no_client_no_request_no_noise(
        self, monkeypatch, outbound_calls, fresh_token_notice
    ):
        from analytics.posthog_util import PostHogTracker

        monkeypatch.delenv("POSTHOG_API_KEY", raising=False)
        user, org = _user_and_org()
        with (
            patch("analytics.posthog_util.Posthog") as client,
            capture_logs() as records,
        ):
            tracker = PostHogTracker()
            tracker.identify_user(user, org=org)
            tracker.capture("user-1", "api_request")
            assert tracker.is_feature_enabled("flag", "user-1") is False

        client.assert_not_called()
        assert tracker.is_enabled is False
        assert outbound_calls == []
        assert _above_debug(records) == []

    def test_with_a_key_the_client_is_built(self, monkeypatch):
        from analytics.posthog_util import PostHogTracker

        monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
        monkeypatch.setenv("POSTHOG_HOST", "https://eu.i.posthog.com")
        with patch("analytics.posthog_util.Posthog") as client:
            tracker = PostHogTracker()
            tracker.capture("user-1", "api_request")

        client.assert_called_once()
        assert client.call_args.args == ("phc_test",)
        kwargs = client.call_args.kwargs
        assert set(kwargs) == {"host", "on_error"}
        assert kwargs["host"] == "https://eu.i.posthog.com"
        assert callable(kwargs["on_error"])
        client.return_value.capture.assert_called_once()

    def test_the_installed_client_accepts_on_error(self):
        """The tracker is built at import, so an unknown keyword would fail
        worker startup; the other tests replace the client with a mock."""
        import inspect

        from posthog import Posthog

        assert "on_error" in inspect.signature(Posthog).parameters

    def test_dropped_batch_logs_a_warning_without_its_contents(self):
        from analytics.posthog_util import _log_upload_failure

        batch = [
            {
                "event": "synthetic_event_marker",
                "distinct_id": "synthetic-distinct-marker",
                "properties": {"email": "synthetic@example.invalid"},
            },
            {"event": "synthetic_event_marker", "api_key": "phc_test"},
        ]
        error = ConnectionError("synthetic upload failure detail")
        with capture_logs() as records:
            _log_upload_failure(error, batch)

        assert records == [
            {
                "event": "posthog_upload_failed",
                "log_level": "warning",
                "error_class": "ConnectionError",
                "batch_size": 2,
            }
        ]
        logged = repr(records)
        for marker in (
            "synthetic_event_marker",
            "synthetic-distinct-marker",
            "synthetic@example.invalid",
            "phc_test",
            "synthetic upload failure detail",
        ):
            assert marker not in logged

    def test_dropped_batch_callback_never_raises(self):
        from analytics.posthog_util import _log_upload_failure

        with capture_logs() as records:
            _log_upload_failure(RuntimeError("x"), None)
            _log_upload_failure(RuntimeError("x"), object())

        assert [r["batch_size"] for r in records] == [0, None]
        with patch("analytics.posthog_util.logger") as broken_logger:
            broken_logger.warning.side_effect = RuntimeError("x")
            _log_upload_failure(RuntimeError("x"), [])
        broken_logger.warning.assert_called_once()

    def test_dropped_batch_logs_http_status_without_message_or_contents(self):
        from posthog.request import APIError

        from analytics.posthog_util import _log_upload_failure

        batch = [
            {
                "event": "synthetic_event_marker",
                "distinct_id": "synthetic-distinct-marker",
                "properties": {"email": "synthetic@example.invalid"},
            }
        ]
        response_error = RuntimeError("synthetic response failure detail")
        response_error.response = type("Resp", (), {"status_code": 429})()
        errors = [
            (APIError(401, "synthetic refused key detail"), 401),
            (APIError("400", "synthetic bad payload detail"), 400),
            (response_error, 429),
        ]

        with capture_logs() as records:
            for err, _ in errors:
                _log_upload_failure(err, batch)

        assert [r["log_level"] for r in records] == ["warning", "warning", "warning"]
        assert [r["event"] for r in records] == [
            "posthog_upload_failed",
            "posthog_upload_failed",
            "posthog_upload_failed",
        ]
        assert [r["status_code"] for r in records] == [401, 400, 429]
        assert all(type(r["status_code"]) is int for r in records)
        assert [r["batch_size"] for r in records] == [1, 1, 1]

        logged = repr(records)
        for marker in (
            "synthetic_event_marker",
            "synthetic-distinct-marker",
            "synthetic@example.invalid",
            "synthetic refused key detail",
            "synthetic bad payload detail",
            "synthetic response failure detail",
        ):
            assert marker not in logged

    def test_dropped_batch_omits_non_http_status_values(self):
        from posthog.request import APIError

        from analytics.posthog_util import _log_upload_failure

        bool_status_err = RuntimeError("bool status")
        bool_status_err.status = True
        out_of_range_err = RuntimeError("bad status")
        out_of_range_err.status_code = 999

        with capture_logs() as records:
            _log_upload_failure(APIError("N/A", "synthetic text"), [])
            _log_upload_failure(bool_status_err, [])
            _log_upload_failure(out_of_range_err, [])

        assert [r["log_level"] for r in records] == ["warning", "warning", "warning"]
        assert all("status_code" not in r for r in records)

    def test_identify_user_keys_the_person_by_user_id_not_email(self, monkeypatch):
        """The frontend calls posthog.identify(user.id); the backend must use
        the same distinct id or its events land on a separate person."""
        from analytics.posthog_util import PostHogTracker

        monkeypatch.setenv("POSTHOG_API_KEY", "phc_test")
        user, org = _user_and_org()
        user.id = uuid.uuid4()
        with patch("analytics.posthog_util.Posthog") as client:
            tracker = PostHogTracker()
            tracker.identify_user(user, org=org)

        client.return_value.set.assert_called_once()
        kwargs = client.return_value.set.call_args.kwargs
        assert kwargs["distinct_id"] == str(user.id)
        assert kwargs["distinct_id"] != user.email
        assert kwargs["properties"]["email"] == "lead@example.com"
        assert kwargs["properties"]["organization_id"] == "org-1"


class TestTrackMixpanelEvent:
    def test_disabled_tracker_sends_nothing(self, outbound_calls):
        from analytics.posthog_util import posthog_tracker
        from analytics.utils import track_mixpanel_event

        with (
            patch.object(posthog_tracker, "client", None),
            patch.object(posthog_tracker, "capture") as capture,
        ):
            track_mixpanel_event("Signup_details_submitted", {"$user_id": "u"})

        capture.assert_not_called()
        assert outbound_calls == []


class TestErrorLogsWebhook:
    @override_settings(ERROR_LOGS_WEBHOOK="")
    @patch.dict("os.environ", {"ENV_TYPE": "production"})
    def test_unset_webhook_posts_nothing(self, outbound_calls):
        from analytics.utils import mixpanel_slack_notfy

        with (
            patch("analytics.utils.WebhookClient") as client,
            capture_logs() as records,
        ):
            mixpanel_slack_notfy("HubSpot update failed")

        client.assert_not_called()
        assert outbound_calls == []
        assert _above_debug(records) == []

    @override_settings(ERROR_LOGS_WEBHOOK="https://hooks.slack.test/T/B/E")
    @patch.dict("os.environ", {"ENV_TYPE": "local"})
    def test_local_env_posts_nothing_even_with_a_webhook(self, outbound_calls):
        from analytics.utils import mixpanel_slack_notfy

        with patch("analytics.utils.WebhookClient") as client:
            mixpanel_slack_notfy("HubSpot update failed")

        client.assert_not_called()
        assert outbound_calls == []

    @override_settings(ERROR_LOGS_WEBHOOK="https://hooks.slack.test/T/B/E")
    @patch.dict("os.environ", {"ENV_TYPE": "production"})
    def test_posts_once_configured(self):
        from analytics.utils import mixpanel_slack_notfy

        with patch("analytics.utils.WebhookClient") as client:
            mixpanel_slack_notfy("HubSpot update failed")

        client.assert_called_once_with("https://hooks.slack.test/T/B/E", timeout=10)
        sent = client.return_value.send.call_args.kwargs["text"]
        assert sent.startswith("HubSpot update failed")
