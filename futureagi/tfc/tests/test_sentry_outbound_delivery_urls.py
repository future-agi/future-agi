"""Outbound delivery URLs never reach Sentry (lens #4376).

Slack (slack_sdk/urllib) and generic webhooks (urllib3) both go through
http.client, which Sentry's default StdlibIntegration records as a breadcrumb
and an ``http.client`` span carrying the full URL, path and query. A Slack
webhook's path *is* its secret. Synthetic URLs to a local server only.
"""

import http.server
import json
import logging
import threading

import pytest
import sentry_sdk
import sentry_sdk.transport
import urllib3

from tfc.logging import sentry

SLACK_SECRET = "SYNTHSLACKPATH4497"
QUERY_SECRET = "SYNTHQUERY4497"
FRAGMENT_SECRET = "SYNTHFRAG4497"
FTP_SECRET = "SYNTHFTP4497"


class _Refuse(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - http.server API
        self.send_response(500)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def local_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Refuse)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


class _MemoryTransport(sentry_sdk.transport.Transport):
    """Keep every envelope item (error events *and* transactions) in memory."""

    def __init__(self, options=None, sink=None):
        super().__init__(options)
        self.sink = sink

    def capture_envelope(self, envelope):
        for item in envelope.items:
            payload = item.payload.json
            if payload is not None:
                self.sink.append(payload)


@pytest.fixture
def captured(monkeypatch):
    events = []
    real_init = sentry_sdk.init
    global_scope = sentry_sdk.get_global_scope()
    previous_client = global_scope.client

    def init(**options):
        options["traces_sampler"] = lambda context: 1.0
        # Default integrations stay on: StdlibIntegration is the leak path.
        return real_init(
            **options,
            transport=_MemoryTransport(sink=events),
            auto_enabling_integrations=False,
        )

    monkeypatch.setattr(sentry_sdk, "init", init)
    monkeypatch.setattr(sentry, "SENTRY_ENABLED", True)
    monkeypatch.setattr(sentry, "SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setattr(sentry, "IS_STAGING", False)
    monkeypatch.setattr(sentry, "_initialized_components", set())
    with sentry_sdk.isolation_scope():
        try:
            assert sentry.init_sentry(component="celery")
            yield events
        finally:
            client = sentry_sdk.get_client()
            client.flush()
            if global_scope.client is not previous_client:
                global_scope.client.close()
            global_scope.set_client(previous_client)


def _monitor(slack_webhook_url):
    # An unsaved model instance: its repr (a frame local) never shows the URL.
    from tracer.models.monitor import UserAlertMonitor

    return UserAlertMonitor(name="synthetic", slack_webhook_url=slack_webhook_url, slack_notes="")


def _dump(events):
    return json.dumps(events, default=str)


def test_delivery_urls_stay_out_of_breadcrumbs_spans_and_events(captured, local_server):
    from tracer.utils import monitor as monitor_utils

    monitor = _monitor(f"{local_server}/services/T0/B0/{SLACK_SECRET}")
    with sentry_sdk.start_transaction(name="monitor-delivery", op="task"):
        monitor_utils._send_slack_notification(monitor, "message", "critical")
        urllib3.PoolManager().request(
            "POST", f"{local_server}/hook/{SLACK_SECRET}?token={QUERY_SECRET}#{FRAGMENT_SECRET}"
        )
        logging.getLogger("tracer.delivery_probe").error("synthetic delivery failure")
    sentry_sdk.get_client().flush()

    dumped = _dump(captured)
    transactions = [e for e in captured if e.get("type") == "transaction"]
    errors = [e for e in captured if e.get("type") != "transaction"]
    assert transactions and errors, dumped
    # The capture path really ran: the destination origin is still recorded.
    assert local_server in dumped
    for secret in (SLACK_SECRET, QUERY_SECRET, FRAGMENT_SECRET):
        assert secret not in dumped, secret


def test_slack_failure_frame_locals_do_not_echo_the_url(captured):
    from tracer.utils import monitor as monitor_utils

    monitor = _monitor(f"ftp://hooks.example.test/services/{FTP_SECRET}")
    monitor_utils._send_slack_notification(monitor, "message", "critical")
    sentry_sdk.capture_message("after slack failure")
    sentry_sdk.get_client().flush()
    dumped = _dump(captured)
    assert captured, "no events captured"
    assert FTP_SECRET not in dumped
