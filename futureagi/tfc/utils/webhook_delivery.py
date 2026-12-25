"""Deliver one webhook to a DNS-pinned destination without redirects."""

import json as json_module
from collections.abc import Callable
from contextlib import nullcontext
from urllib.parse import urlsplit

from integrations.services.outbound import private_hosts_allowed
from tfc.utils.api_call_policy import is_managed_cloud_deployment
from tfc.utils.redaction import http_client_span_url_scope
from tfc.utils.ssrf_guard import (
    METADATA_HOSTNAMES,
    HostNotResolved,
    SsrfBlocked,
    _DeadlineHTTPConnection,
    _DeadlineHTTPSConnection,
    _open_pinned_pool,
    _resolve_before_deadline,
    _resolve_pinned_ip,
)


class WebhookRejected(ValueError):
    """The destination answered with a non-2xx status. Carries only the status."""

    def __init__(self, status: int):
        super().__init__("Webhook destination did not accept the notification.")
        self.status = status


def _untraced_http():
    """Keep HTTP client instrumentation off this send.

    The request target can hold a receiver's token in its path or query, and an
    instrumented client copies the URL (and exception text that may repeat it)
    onto its span. Suppressing the client span keeps both out of traces. Without
    the instrumentation package nothing is instrumented, so nothing is needed.
    """
    try:
        from opentelemetry.instrumentation.utils import suppress_instrumentation
    except ImportError:
        return nullcontext()
    return suppress_instrumentation()


def webhook_private_hosts_allowed() -> bool:
    """Return whether webhook delivery may target private/LAN hosts.

    Defaults to ``False`` (public hosts only). Self-hosted deployments opt in
    via ``INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS`` (``1``, ``t``, or ``true``).
    Managed cloud deployments always refuse private hosts; loopback,
    link-local, metadata, multicast, and unspecified targets stay refused
    regardless.
    """
    if is_managed_cloud_deployment():
        return False
    return private_hosts_allowed()


def validate_webhook_url(
    url: str,
    *,
    resolve: bool = True,
    https_only: bool = False,
    require_https: bool = False,
    deadline: float | None = None,
) -> None:
    """Validate stored destinations; delivery must resolve and pin them again.

    ``resolve=False`` checks the URL without any DNS lookup. ``https_only`` and
    ``require_https`` each refuse plain HTTP. ``deadline`` (a time.monotonic()
    value) bounds the DNS lookup; past it, TimeoutError is raised. The defaults
    keep the original behaviour for existing callers.
    """
    _destination(
        url,
        resolve=resolve,
        https_only=https_only or require_https,
        deadline=deadline,
    )


def _destination(
    url,
    *,
    resolve: bool = True,
    https_only: bool = False,
    deadline: float | None = None,
):
    allowed_schemes = ("https",) if https_only else ("http", "https")
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in allowed_schemes
            or not parsed.hostname
            or parsed.hostname.rstrip(".").lower() in METADATA_HOSTNAMES
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or "\\" in url
            or any(ord(char) <= 32 or ord(char) == 127 for char in url)
        ):
            raise ValueError
        port = parsed.port
        if port is None:
            port = 443 if parsed.scheme == "https" else 80
        if not 1 <= port <= 65535:
            raise ValueError
        if not resolve:
            address = None
        else:
            allow_private = webhook_private_hosts_allowed()
            if deadline is None:
                address = (
                    _resolve_pinned_ip(parsed.hostname, allow_private=True)
                    if allow_private
                    else _resolve_pinned_ip(parsed.hostname)
                )
            else:
                address = (
                    _resolve_before_deadline(
                        parsed.hostname, deadline, allow_private=True
                    )
                    if allow_private
                    else _resolve_before_deadline(parsed.hostname, deadline)
                )
    except (ValueError, UnicodeError) as exc:
        # Neither credentials in a URL nor DNS diagnostics belong in API errors.
        # A host without an address keeps its own class, with the same words.
        kind = HostNotResolved if isinstance(exc, HostNotResolved) else SsrfBlocked
        raise kind(
            "Webhook URL must resolve only to public HTTP(S) destinations."
        ) from None
    return parsed, port, address


def post_webhook(
    url: str,
    *,
    json: dict,
    headers: dict,
    timeout: float,
    expected_status: int | None = None,
    signer: Callable[[bytes], dict] | None = None,
    require_https: bool = False,
    deadline: float | None = None,
    suppress_tracing: bool = False,
) -> int:
    """POST once, refusing every redirect so the payload cannot change audience.

    Reuse the same address classification, DNS pinning, TLS hostname
    verification and proxy-independent connection pool as safe_fetch. Responses
    are not consumed; their contents are not part of the notification contract.
    ``signer`` receives the exact body bytes sent and returns extra headers.
    ``require_https`` refuses plain HTTP before any lookup. ``deadline`` (a
    time.monotonic() value) bounds DNS, connection setup, TLS, sending and
    reading the response headers together, as safe_fetch's deadline does; past
    it a timeout is raised. Without it, ``timeout`` applies per operation only.
    Returns the accepted 2xx status; any other status raises WebhookRejected.
    With ``expected_status``, any other status raises the plain ValueError its
    callers already handle.
    The HTTP client span keeps the logical host and hides the path and query.
    ``suppress_tracing`` drops the client span entirely, so no span records the
    target or a failure's text.
    """
    parsed, port, address = _destination(
        url, https_only=require_https, deadline=deadline
    )
    host = parsed.hostname
    host_header = f"[{host}]" if ":" in host else host
    default_port = 443 if parsed.scheme == "https" else 80
    if port != default_port:
        host_header = f"{host_header}:{port}"
    path = parsed.path or "/"
    if parsed.query:
        path += f"?{parsed.query}"
    body = json_module.dumps(json, allow_nan=False).encode("utf-8")
    if signer is not None:
        headers = {**headers, **signer(body)}
    pool = _open_pinned_pool(parsed.scheme, address, host, port, timeout)
    if deadline is not None:
        pool.ConnectionCls = (
            _DeadlineHTTPSConnection
            if parsed.scheme == "https"
            else _DeadlineHTTPConnection
        )
        pool.conn_kw["deadline"] = deadline
    response = None
    try:
        with (
            http_client_span_url_scope(
                redact_path=True, host_override=str(host_header)
            ),
            _untraced_http() if suppress_tracing else nullcontext(),
        ):
            response = pool.request(
                "POST",
                path,
                body=body,
                headers={**headers, "Host": host_header},
                redirect=False,
                retries=False,
                preload_content=False,
            )
        status: int = response.status
        if expected_status is not None and status != expected_status:
            raise ValueError("Webhook destination did not accept the notification.")
        if not 200 <= status < 300:
            raise WebhookRejected(status)
        return status
    finally:
        if response is not None:
            response.close()
        pool.close()
