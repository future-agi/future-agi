"""Public-destination and delivery contracts without any external HTTP calls."""

import json
import os
import socket
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import urllib3

from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked
from tfc.utils.webhook_delivery import (
    WebhookRejected,
    post_webhook,
    validate_webhook_url,
)


def address_info(*addresses):
    return [
        (
            socket.AF_INET6 if ":" in address else socket.AF_INET,
            socket.SOCK_STREAM,
            6,
            "",
            (address, 0),
        )
        for address in addresses
    ]


def read_request(connection):
    """Read one HTTP request from a loopback connection; return its body.

    Returns None if the connection closes or stalls before the full request.
    """
    connection.settimeout(10)
    data = b""
    try:
        while b"\r\n\r\n" not in data:
            chunk = connection.recv(65536)
            if not chunk:
                return None
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        while len(body) < length:
            chunk = connection.recv(65536)
            if not chunk:
                return None
            body += chunk
    except OSError:
        return None
    return body


class WebhookDestinationTests(unittest.TestCase):
    def test_rejects_nonpublic_addresses_before_connecting(self):
        for address in (
            "127.0.0.1",
            "10.1.2.3",
            "172.16.1.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.100.100.200",
            "168.63.129.16",
            "0.0.0.0",
            "224.0.0.1",
            "100.64.0.1",
            "::1",
            "fc00::1",
            "fe80::1",
            "::ffff:127.0.0.1",
            "fd00:ec2::254",
        ):
            with (
                self.subTest(address=address),
                patch(
                    "tfc.utils.ssrf_guard.socket.getaddrinfo",
                    return_value=address_info(address),
                ),
                patch("tfc.utils.webhook_delivery._open_pinned_pool") as pool,
            ):
                with self.assertRaises(SsrfBlocked):
                    post_webhook(
                        "http://receiver.invalid/event",
                        json={"event": "synthetic"},
                        headers={},
                        timeout=10,
                    )
                pool.assert_not_called()

    def test_rejects_mixed_public_private_dns_answer(self):
        with patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            return_value=address_info("93.184.216.34", "127.0.0.1"),
        ):
            with self.assertRaises(SsrfBlocked):
                validate_webhook_url("https://receiver.invalid/hook")

    def test_rejects_invalid_url_without_dns(self):
        for url in (
            "file:///etc/hosts",
            "ftp://receiver.invalid/x",
            "https:///x",
            "https://user:password@receiver.invalid/x",
            "https://receiver.invalid/x#secret",
            "https://receiver.invalid:bad/x",
            "https://receiver.invalid:0/x",
            "https://receiver.invalid:65536/x",
            "https://receiver.invalid\\@127.0.0.1/x",
            "https://receiver.invalid/\nsecret",
        ):
            with (
                self.subTest(url=url),
                patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as dns,
            ):
                with self.assertRaises(SsrfBlocked):
                    validate_webhook_url(url)
                dns.assert_not_called()

    def test_failure_message_does_not_contain_credentials_or_dns_diagnostics(self):
        with patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=socket.gaierror("secret-detail"),
        ):
            # Still an SsrfBlocked; a sender can tell that the host is not found.
            with self.assertRaises(HostNotResolved) as caught:
                validate_webhook_url("https://receiver.invalid/hook?token=secret-token")
            self.assertNotIn("secret", str(caught.exception))
            self.assertNotIn("receiver", str(caught.exception))

    def test_dns_is_pinned_once_and_headers_keep_original_authority(self):
        response = MagicMock(status=204)
        pool = MagicMock()
        pool.request.return_value = response
        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                side_effect=[address_info("93.184.216.34"), address_info("127.0.0.1")],
            ) as dns,
            patch(
                "tfc.utils.webhook_delivery._open_pinned_pool", return_value=pool
            ) as open_pool,
        ):
            post_webhook(
                "https://receiver.invalid:8443/hook?token=synthetic",
                json={"value": 4},
                headers={"Content-Type": "application/json", "Host": "wrong.invalid"},
                timeout=10,
            )
        dns.assert_called_once_with("receiver.invalid", None)
        open_pool.assert_called_once_with(
            "https", "93.184.216.34", "receiver.invalid", 8443, 10
        )
        args, kwargs = pool.request.call_args
        self.assertEqual(args, ("POST", "/hook?token=synthetic"))
        self.assertEqual(json.loads(kwargs["body"]), {"value": 4})
        self.assertEqual(kwargs["headers"]["Host"], "receiver.invalid:8443")
        self.assertFalse(kwargs["redirect"])
        self.assertFalse(kwargs["retries"])
        self.assertFalse(kwargs["preload_content"])
        response.close.assert_called_once()
        pool.close.assert_called_once()

    def test_validation_does_not_authorize_a_later_private_resolution(self):
        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                side_effect=[address_info("93.184.216.34"), address_info("10.0.0.1")],
            ),
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as pool,
        ):
            validate_webhook_url("https://receiver.invalid/hook")
            with self.assertRaises(SsrfBlocked):
                post_webhook(
                    "https://receiver.invalid/hook", json={}, headers={}, timeout=10
                )
            pool.assert_not_called()

    def test_redirects_and_non_success_are_refused_without_second_dispatch(self):
        for status in (301, 302, 303, 307, 308, 400, 500):
            with (
                self.subTest(status=status),
                patch(
                    "tfc.utils.ssrf_guard.socket.getaddrinfo",
                    return_value=address_info("93.184.216.34"),
                ),
                patch("tfc.utils.webhook_delivery._open_pinned_pool") as open_pool,
            ):
                pool = open_pool.return_value
                response = pool.request.return_value
                response.status = status
                response.headers = {"Location": "http://127.0.0.1/private"}
                with self.assertRaises(ValueError):
                    post_webhook(
                        "https://receiver.invalid/hook", json={}, headers={}, timeout=10
                    )
                pool.request.assert_called_once()
                open_pool.assert_called_once()
                response.close.assert_called_once()
                pool.close.assert_called_once()

    def test_rejection_carries_only_the_status(self):
        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                return_value=address_info("93.184.216.34"),
            ),
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as open_pool,
        ):
            open_pool.return_value.request.return_value.status = 503
            with self.assertRaises(WebhookRejected) as caught:
                post_webhook(
                    "https://receiver.invalid/hook?token=synthetic-token",
                    json={},
                    headers={},
                    timeout=10,
                )
        self.assertEqual(caught.exception.status, 503)
        self.assertIsInstance(caught.exception, ValueError)
        self.assertNotIn("synthetic-token", str(caught.exception))
        self.assertNotIn("receiver", str(caught.exception))

    def test_expected_status_rejection_preserves_the_actual_status(self) -> None:
        with (
            patch(
                "tfc.utils.webhook_delivery._resolve_pinned_ip",
                return_value="93.184.216.34",
            ),
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as open_pool,
        ):
            pool = open_pool.return_value
            response = pool.request.return_value
            response.status = 204
            with self.assertRaises(WebhookRejected) as caught:
                post_webhook(
                    "https://receiver.invalid/hook",
                    json={},
                    headers={},
                    timeout=10,
                    expected_status=200,
                )
        self.assertEqual(caught.exception.status, 204)
        self.assertIsInstance(caught.exception, ValueError)
        self.assertEqual(
            str(caught.exception),
            "Webhook destination did not accept the notification.",
        )
        pool.request.assert_called_once()
        response.close.assert_called_once()
        pool.close.assert_called_once()

    def test_returns_accepted_status_and_signs_exact_body(self) -> None:
        seen: list[bytes] = []

        def signer(body: bytes) -> dict[str, str]:
            seen.append(body)
            return {"X-Signature": "signed", "Host": "attacker.invalid"}

        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                return_value=address_info("93.184.216.34"),
            ),
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as open_pool,
        ):
            pool = open_pool.return_value
            pool.request.return_value.status = 202
            status = post_webhook(
                "https://receiver.invalid/hook",
                json={"b": 1, "a": "é"},
                headers={"Content-Type": "application/json"},
                timeout=10,
                signer=signer,
            )
        self.assertEqual(status, 202)
        _, kwargs = pool.request.call_args
        self.assertEqual(seen, [kwargs["body"]])
        self.assertEqual(kwargs["headers"]["X-Signature"], "signed")
        # A signer cannot redirect the request to another authority.
        self.assertEqual(kwargs["headers"]["Host"], "receiver.invalid")

    def test_signer_is_not_called_for_a_blocked_destination(self):
        signer = MagicMock(return_value={})
        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                return_value=address_info("10.0.0.1"),
            ),
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as pool,
        ):
            with self.assertRaises(SsrfBlocked):
                post_webhook(
                    "https://receiver.invalid/hook",
                    json={},
                    headers={},
                    timeout=10,
                    signer=signer,
                )
        signer.assert_not_called()
        pool.assert_not_called()

    def test_https_only_refuses_plain_http_before_any_lookup(self):
        with (
            patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as dns,
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as pool,
        ):
            with self.assertRaises(SsrfBlocked):
                validate_webhook_url("http://receiver.invalid/hook", require_https=True)
            with self.assertRaises(SsrfBlocked):
                post_webhook(
                    "http://receiver.invalid/hook",
                    json={},
                    headers={},
                    timeout=10,
                    require_https=True,
                )
        dns.assert_not_called()
        pool.assert_not_called()

    def test_plain_http_is_unchanged_for_existing_callers(self):
        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                return_value=address_info("93.184.216.34"),
            ),
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as open_pool,
        ):
            open_pool.return_value.request.return_value.status = 200
            validate_webhook_url("http://receiver.invalid/hook")
            post_webhook(
                "http://receiver.invalid/hook", json={}, headers={}, timeout=10
            )
        # Without a deadline the pool keeps urllib3's own connection class.
        open_pool.return_value.conn_kw.__setitem__.assert_not_called()

    def test_deadline_bounds_a_slow_lookup_without_connecting(self):
        release = threading.Event()

        def stalled(*args, **kwargs):
            release.wait(30)
            return address_info("93.184.216.34")

        try:
            with (
                patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=stalled),
                patch("tfc.utils.webhook_delivery._open_pinned_pool") as pool,
            ):
                started = time.monotonic()
                with self.assertRaises(TimeoutError):
                    post_webhook(
                        "https://receiver.invalid/hook",
                        json={},
                        headers={},
                        timeout=10,
                        deadline=time.monotonic() + 0.2,
                    )
                with self.assertRaises(TimeoutError):
                    validate_webhook_url(
                        "https://receiver.invalid/hook",
                        deadline=time.monotonic() + 0.2,
                    )
                self.assertLess(time.monotonic() - started, 5)
                pool.assert_not_called()
        finally:
            # Free the shared resolver slots the stalled lookups still hold.
            release.set()

    def test_deadline_bounds_slow_response_headers(self):
        """A receiver that accepts the connection and reads the whole request but
        never answers is cut off at the deadline, not after the much longer
        per-operation timeout."""
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(10)
        port = listener.getsockname()[1]
        body = json.dumps({"value": 1}).encode()
        accepted: list[socket.socket] = []
        request_read = threading.Event()

        def accept_read_and_stay_silent():
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            accepted.append(connection)
            if read_request(connection) == body:
                request_read.set()
            # Withhold the response headers.

        thread = threading.Thread(target=accept_read_and_stay_silent, daemon=True)
        thread.start()

        def local_pool(scheme, address, host, pool_port, timeout):
            # The pinned public address stands in for this local listener.
            return urllib3.HTTPConnectionPool(
                "127.0.0.1", port=port, timeout=timeout, retries=False
            )

        try:
            # Only the destination lookup is stubbed; the loopback connection
            # resolves its own address normally.
            with (
                patch(
                    "tfc.utils.webhook_delivery._resolve_before_deadline",
                    return_value="93.184.216.34",
                ) as resolve,
                patch(
                    "tfc.utils.webhook_delivery._open_pinned_pool",
                    side_effect=local_pool,
                ),
            ):
                started = time.monotonic()
                # A read-phase timeout only. A refused or unreachable connection
                # (urllib3's NewConnectionError) is neither of these.
                with self.assertRaises(
                    (TimeoutError, urllib3.exceptions.ReadTimeoutError)
                ) as caught:
                    post_webhook(
                        f"http://receiver.invalid:{port}/hook",
                        json={"value": 1},
                        headers={},
                        timeout=30,
                        deadline=time.monotonic() + 0.5,
                    )
                self.assertLess(time.monotonic() - started, 5)
            resolve.assert_called_once()
            self.assertTrue(request_read.wait(5), "The listener never read the request")
            self.assertNotIsInstance(
                caught.exception, urllib3.exceptions.ConnectTimeoutError
            )
            self.assertNotIsInstance(caught.exception, WebhookRejected)
        finally:
            for connection in accepted:
                connection.close()
            listener.close()
            thread.join(timeout=2)

    def test_connection_failure_closes_pool(self):
        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                return_value=address_info("93.184.216.34"),
            ),
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as open_pool,
        ):
            pool = open_pool.return_value
            pool.request.side_effect = TimeoutError("synthetic timeout")
            with self.assertRaises(TimeoutError):
                post_webhook(
                    "https://receiver.invalid/hook", json={}, headers={}, timeout=10
                )
            pool.close.assert_called_once()

    def test_private_webhooks_refused_when_opt_in_off(self):
        for env_value in (None, "", "false", "0"):
            env_patch = (
                {"INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS": env_value}
                if env_value is not None
                else {}
            )
            for address in ("10.1.2.3", "172.16.1.1", "192.168.1.1", "fc00::1"):
                with (
                    self.subTest(env=env_value, address=address),
                    patch.dict(os.environ, env_patch, clear=False),
                    patch(
                        "tfc.utils.webhook_delivery.is_managed_cloud_deployment",
                        return_value=False,
                    ),
                    patch(
                        "tfc.utils.ssrf_guard.socket.getaddrinfo",
                        return_value=address_info(address),
                    ),
                    patch("tfc.utils.webhook_delivery._open_pinned_pool") as open_pool,
                ):
                    if env_value is None:
                        os.environ.pop("INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS", None)
                    with self.assertRaises(SsrfBlocked):
                        validate_webhook_url("http://mattermost.internal/hooks/abc")
                    with self.assertRaises(SsrfBlocked):
                        post_webhook(
                            "http://mattermost.internal/hooks/abc",
                            json={"text": "alert"},
                            headers={"Content-Type": "application/json"},
                            timeout=10,
                        )
                    open_pool.assert_not_called()

    def test_private_webhooks_delivered_when_opt_in_on(self):
        for env_value in ("true", "1", "t"):
            for address in ("10.1.2.3", "172.16.1.1", "192.168.1.1", "fc00::1"):
                response = MagicMock(status=200)
                pool = MagicMock()
                pool.request.return_value = response
                with (
                    self.subTest(env=env_value, address=address),
                    patch.dict(
                        os.environ,
                        {"INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS": env_value},
                        clear=False,
                    ),
                    patch(
                        "tfc.utils.webhook_delivery.is_managed_cloud_deployment",
                        return_value=False,
                    ),
                    patch(
                        "tfc.utils.ssrf_guard.socket.getaddrinfo",
                        return_value=address_info(address),
                    ),
                    patch(
                        "tfc.utils.webhook_delivery._open_pinned_pool",
                        return_value=pool,
                    ) as open_pool,
                ):
                    validate_webhook_url("http://mattermost.internal:8065/hooks/abc")
                    post_webhook(
                        "http://mattermost.internal:8065/hooks/abc",
                        json={"text": "alert"},
                        headers={"Content-Type": "application/json"},
                        timeout=10,
                    )
                    open_pool.assert_called_once_with(
                        "http", address, "mattermost.internal", 8065, 10
                    )
                    args, kwargs = pool.request.call_args
                    self.assertEqual(args, ("POST", "/hooks/abc"))
                    self.assertEqual(json.loads(kwargs["body"]), {"text": "alert"})
                    self.assertEqual(
                        kwargs["headers"]["Host"], "mattermost.internal:8065"
                    )
                    response.close.assert_called_once()
                    pool.close.assert_called_once()

    def test_never_allowed_addresses_and_metadata_hosts_refused_even_when_opt_in_on(
        self,
    ):
        for address in (
            "127.0.0.1",
            "169.254.169.254",
            "100.100.100.200",
            "168.63.129.16",
            "0.0.0.0",
            "224.0.0.1",
            "::1",
            "fe80::1",
            "::ffff:127.0.0.1",
            "fd00:ec2::254",
        ):
            with (
                self.subTest(address=address),
                patch.dict(
                    os.environ,
                    {"INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS": "true"},
                    clear=False,
                ),
                patch(
                    "tfc.utils.webhook_delivery.is_managed_cloud_deployment",
                    return_value=False,
                ),
                patch(
                    "tfc.utils.ssrf_guard.socket.getaddrinfo",
                    return_value=address_info(address),
                ),
                patch("tfc.utils.webhook_delivery._open_pinned_pool") as open_pool,
            ):
                with self.assertRaises(SsrfBlocked):
                    post_webhook(
                        "http://receiver.internal/hooks/abc",
                        json={"text": "alert"},
                        headers={},
                        timeout=10,
                    )
                open_pool.assert_not_called()

        with (
            patch.dict(
                os.environ,
                {"INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS": "true"},
                clear=False,
            ),
            patch(
                "tfc.utils.webhook_delivery.is_managed_cloud_deployment",
                return_value=False,
            ),
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                return_value=address_info("10.1.2.3", "127.0.0.1"),
            ),
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as open_pool,
        ):
            with self.assertRaises(SsrfBlocked):
                post_webhook(
                    "http://mixed.internal/hooks/abc",
                    json={"text": "alert"},
                    headers={},
                    timeout=10,
                )
            open_pool.assert_not_called()

        with (
            patch.dict(
                os.environ,
                {"INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS": "true"},
                clear=False,
            ),
            patch(
                "tfc.utils.webhook_delivery.is_managed_cloud_deployment",
                return_value=False,
            ),
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                return_value=address_info("10.1.2.3"),
            ),
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as open_pool,
        ):
            with self.assertRaises(SsrfBlocked):
                post_webhook(
                    "http://metadata.google.internal/computeMetadata/v1/",
                    json={"text": "alert"},
                    headers={},
                    timeout=10,
                )
            open_pool.assert_not_called()

    def test_managed_cloud_ignores_private_webhook_opt_in(self):
        with (
            patch.dict(
                os.environ,
                {"INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS": "true"},
                clear=False,
            ),
            patch(
                "tfc.utils.webhook_delivery.is_managed_cloud_deployment",
                return_value=True,
            ),
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                return_value=address_info("10.1.2.3"),
            ),
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as open_pool,
        ):
            with self.assertRaises(SsrfBlocked):
                validate_webhook_url("http://mattermost.internal/hooks/abc")
            with self.assertRaises(SsrfBlocked):
                post_webhook(
                    "http://mattermost.internal/hooks/abc",
                    json={"text": "alert"},
                    headers={},
                    timeout=10,
                )
            open_pool.assert_not_called()


PATH_SENTINEL = "path-sentinel-9d41"
QUERY_SENTINEL = "query-sentinel-9d41"


class LoopbackReceiver:
    """Answer each connection with ``status_line`` after reading its request."""

    def __init__(self, status_line: bytes, connections: int):
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(connections)
        self.listener.settimeout(10)
        self.port = self.listener.getsockname()[1]
        self.request_lines: list[str] = []
        self._status_line = status_line
        self._thread = threading.Thread(
            target=self._serve, args=(connections,), daemon=True
        )
        self._thread.start()

    def _serve(self, connections):
        for _ in range(connections):
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            with connection:
                connection.settimeout(10)
                first = b""
                try:
                    while b"\r\n" not in first:
                        chunk = connection.recv(1)
                        if not chunk:
                            break
                        first += chunk
                except OSError:
                    return
                self.request_lines.append(first.strip().decode("latin-1"))
                rest = read_request_rest(connection)
                if rest is None:
                    return
                try:
                    connection.sendall(
                        self._status_line
                        + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                except OSError:
                    return

    def close(self):
        self.listener.close()
        self._thread.join(timeout=2)


def read_request_rest(connection):
    """Read the headers and body that follow an already-read request line."""
    data = b"\r\n"
    try:
        while b"\r\n\r\n" not in data:
            chunk = connection.recv(65536)
            if not chunk:
                return None
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n"):
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        while len(body) < length:
            chunk = connection.recv(65536)
            if not chunk:
                return None
            body += chunk
    except OSError:
        return None
    return body


class WebhookSendIsNotTracedTests(unittest.TestCase):
    """With urllib3 tracing on (as in workers), a send with suppress_tracing (as
    Skills delivery makes) exports no span that could carry the receiver's path
    or query token, on success or failure.
    A control request through the same instrumentation must export a span, so
    the absence below is not an artifact of tracing being off."""

    def setUp(self):
        from opentelemetry.instrumentation.urllib3 import URLLib3Instrumentor
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
            InMemorySpanExporter,
        )

        self.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.instrumentor = URLLib3Instrumentor()
        was_instrumented = self.instrumentor.is_instrumented_by_opentelemetry
        if was_instrumented:
            self.instrumentor.uninstrument()
        self.instrumentor.instrument(tracer_provider=provider)

        def restore():
            self.instrumentor.uninstrument()
            if was_instrumented:
                self.instrumentor.instrument()

        self.addCleanup(restore)

    def spans_text(self):
        return [span.to_json() for span in self.exporter.get_finished_spans()]

    def control_request(self, port):
        pool = urllib3.HTTPConnectionPool("127.0.0.1", port=port, retries=False)
        try:
            pool.request("GET", "/control", preload_content=True)
        finally:
            pool.close()
        self.assertTrue(
            self.exporter.get_finished_spans(),
            "urllib3 instrumentation did not export the control span",
        )
        self.exporter.clear()

    def send(self, port, *, deadline=None):
        def local_pool(scheme, address, host, pool_port, timeout):
            return urllib3.HTTPConnectionPool(
                "127.0.0.1", port=pool_port, timeout=timeout, retries=False
            )

        with (
            patch(
                "tfc.utils.webhook_delivery._resolve_pinned_ip",
                return_value="93.184.216.34",
            ),
            patch(
                "tfc.utils.webhook_delivery._resolve_before_deadline",
                return_value="93.184.216.34",
            ),
            patch(
                "tfc.utils.webhook_delivery._open_pinned_pool",
                side_effect=local_pool,
            ),
        ):
            return post_webhook(
                f"http://receiver.invalid:{port}/hooks/{PATH_SENTINEL}"
                f"?t={QUERY_SENTINEL}",
                json={"value": 1},
                headers={"Content-Type": "application/json"},
                timeout=5,
                deadline=deadline,
                suppress_tracing=True,
            )

    def assert_no_sentinel_in_spans(self):
        for text in self.spans_text():
            self.assertNotIn(PATH_SENTINEL, text)
            self.assertNotIn(QUERY_SENTINEL, text)
            self.assertNotIn("receiver.invalid", text)

    def test_successful_send_exports_no_target(self):
        receiver = LoopbackReceiver(b"HTTP/1.1 204 No Content", connections=3)
        try:
            self.control_request(receiver.port)
            self.assertEqual(self.send(receiver.port), 204)
            self.assertEqual(
                self.send(receiver.port, deadline=time.monotonic() + 5), 204
            )
        finally:
            receiver.close()
        # The sends really reached the receiver with the token-bearing target.
        sent = [line for line in receiver.request_lines if PATH_SENTINEL in line]
        self.assertEqual(len(sent), 2)
        self.assertTrue(all(QUERY_SENTINEL in line for line in sent))
        self.assertEqual(self.exporter.get_finished_spans(), ())
        self.assert_no_sentinel_in_spans()

    def test_rejected_send_exports_no_target(self):
        receiver = LoopbackReceiver(b"HTTP/1.1 500 Internal Server Error", 2)
        try:
            self.control_request(receiver.port)
            with self.assertRaises(WebhookRejected):
                self.send(receiver.port, deadline=time.monotonic() + 5)
        finally:
            receiver.close()
        self.assertTrue(any(PATH_SENTINEL in line for line in receiver.request_lines))
        self.assertEqual(self.exporter.get_finished_spans(), ())
        self.assert_no_sentinel_in_spans()

    def test_connection_failure_exports_no_target(self):
        receiver = LoopbackReceiver(b"HTTP/1.1 204 No Content", connections=1)
        try:
            self.control_request(receiver.port)
        finally:
            receiver.close()
        # Nothing listens on this port any more: the send fails to connect.
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        with self.assertRaises(urllib3.exceptions.HTTPError):
            self.send(port, deadline=time.monotonic() + 5)
        self.assertEqual(self.exporter.get_finished_spans(), ())
        self.assert_no_sentinel_in_spans()
