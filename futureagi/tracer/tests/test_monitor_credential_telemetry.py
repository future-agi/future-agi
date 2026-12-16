"""Monitor delivery credentials never reach telemetry, Sentry or delivery logs.

Sol 6.2 lens #3482 P1: monitor writes carry two webhook URLs and a PagerDuty
routing key, at the root (create/update) and nested under a fresh duplicate's
``definition``. Synthetic values only.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import RequestFactory

from tfc.logging.sentry import _get_before_send
from tfc.telemetry.middleware import OTelContextMiddleware, _mask_sensitive

SLACK = "https://hooks.slack.example/services/SYNTH-SLACK-3482"
WEBHOOK = "https://hooks.example.test/SYNTH-WEBHOOK-3482"
ROUTING = "SYNTHROUTING3482KEY"
SECRETS = (SLACK, WEBHOOK, ROUTING, "SYNTH-SLACK-3482", "SYNTH-WEBHOOK-3482")

CREDENTIALS = {
    "slack_webhook_url": SLACK,
    "webhook_url": WEBHOOK,
    "pagerduty_routing_key": ROUTING,
}
ROOT = {"name": "synthetic monitor", **CREDENTIALS}
NESTED = {
    "id": "00000000-0000-0000-0000-000000000001",
    "name": "copy",
    "definition": {"name": "copy", **CREDENTIALS},
}
MONITOR_ID = "00000000-0000-0000-0000-000000000002"
MUTATIONS = [
    ("post", "/tracer/user-alerts/", ROOT),
    ("put", f"/tracer/user-alerts/{MONITOR_ID}/", ROOT),
    ("patch", f"/tracer/user-alerts/{MONITOR_ID}/", ROOT),
    ("post", "/tracer/user-alerts/duplicate/", NESTED),
    ("post", "/tracer/alerts/", {"kind": "metric", **ROOT}),
    ("patch", f"/tracer/alerts/metric/{MONITOR_ID}/", ROOT),
]


def _leaks(value):
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return [s for s in SECRETS if s in text]


@pytest.mark.parametrize("method,path,body", MUTATIONS)
def test_monitor_mutation_body_not_captured_on_spans(settings, method, path, body):
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    request = getattr(RequestFactory(), method)(
        path, data=json.dumps(body), content_type="application/json"
    )
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    OTelContextMiddleware(lambda req: None)._capture_request(span, request)
    attributes = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}
    assert _leaks(attributes) == []


@pytest.mark.parametrize("body", [ROOT, NESTED])
def test_masker_redacts_monitor_credential_names(body):
    assert _leaks(_mask_sensitive(body)) == []


@pytest.mark.parametrize("method,path,body", MUTATIONS)
def test_monitor_mutation_sentry_event_carries_no_credentials(method, path, body):
    event = {
        "request": {
            "url": f"https://app.example.test{path}",
            "method": method.upper(),
            "data": body,
        },
        "exception": {
            "values": [
                {
                    "type": "RuntimeError",
                    "value": "synthetic failure",
                    "stacktrace": {
                        "frames": [
                            {
                                "module": "tracer.views.monitor",
                                "function": "duplicate",
                                "vars": {"data": body, "credentials": CREDENTIALS},
                            }
                        ]
                    },
                }
            ]
        },
    }
    scrubbed = _get_before_send()(event, {})
    assert scrubbed is not None
    assert _leaks(scrubbed) == []


def test_sentry_redacts_monitor_credential_names_off_route():
    event = {
        "request": {"url": "https://app.example.test/elsewhere/", "data": NESTED},
        "extra": {"payload": ROOT},
    }
    assert _leaks(_get_before_send()(event, {})) == []


def test_slack_delivery_failure_log_omits_transport_error_text():
    from tracer.utils import monitor as monitor_utils

    monitor = SimpleNamespace(
        id="m-3482", name="synthetic", slack_webhook_url=SLACK, slack_notes=""
    )
    failing = MagicMock()
    failing.send.side_effect = RuntimeError(f"connection refused for {SLACK}")
    with (
        patch.object(monitor_utils, "WebhookClient", return_value=failing),
        patch.object(monitor_utils, "logger") as log,
    ):
        monitor_utils._send_slack_notification(monitor, "message", "critical")
    assert log.error.called
    assert _leaks(str(log.mock_calls)) == []


def test_slack_client_failure_logs_never_carry_the_webhook_url(caplog):
    """slack_sdk's own logger records the request URL on retries and failures;
    those records reach logs and Sentry breadcrumbs/events (review of #3654)."""
    import logging

    from tracer.utils import monitor as monitor_utils

    secret = "http://127.0.0.1:9/services/T0/B0/SYNTHSECRETTOKEN3654"
    monitor = SimpleNamespace(
        id="m-3654", name="synthetic", slack_webhook_url=secret, slack_notes=""
    )
    caplog.set_level(logging.DEBUG)
    monitor_utils._send_slack_notification(monitor, "message", "critical")
    rendered = [
        f"{r.name} {r.getMessage()} {r.exc_text or ''} {r.exc_info or ''}"
        for r in caplog.records
    ]
    assert not [line for line in rendered if "SYNTHSECRETTOKEN3654" in line]
