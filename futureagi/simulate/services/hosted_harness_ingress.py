"""Run-scoped HTTP relay for managed sandbox callbacks.

Daytona can mint a no-header signed preview URL. E2B instead protects its public
host with a traffic-access-token header, so customer/provider traffic goes through
this platform URL. The relay signs only the attempt and port; it resolves the
sandbox and provider header server-side on every request.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from time import monotonic, time
from urllib.parse import quote, urlsplit

import requests
from django.conf import settings
from django.core import signing
from django.core.signing import BadSignature, SignatureExpired
from django.http import HttpResponse
from django.utils import timezone

from simulate.models import HostedHarnessAttempt
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.sandbox_relay import (
    HOP_BY_HOP_HEADERS,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    RESPONSE_HEADERS_TO_SKIP,
    RelayDeadlineExceededError,
    RelayResponseTooLargeError,
    read_bounded_response,
    relay_deadline_guard,
    sandbox_preview,
    target_url,
)

logger = logging.getLogger("simulate.hosted_harness_ingress")

_TOKEN_SALT = "futureagi.hosted-harness-ingress.v1"
_TOKEN_MAX_AGE_SECONDS = 86400
_RELAY_TIMEOUT = (10.0, 30.0)
_RELAY_DEADLINE_SECONDS = 60.0
_DEFAULT_REQUESTS_REQUEST = requests.request
_CLOSED_STATES = frozenset(
    {
        HostedHarnessAttempt.State.CLEANING_UP,
        HostedHarnessAttempt.State.SUPERSEDED,
        HostedHarnessAttempt.State.COMPLETED,
        HostedHarnessAttempt.State.FAILED,
        HostedHarnessAttempt.State.CANCELED,
    }
)


@dataclass(frozen=True)
class IngressGrant:
    attempt_id: uuid.UUID
    port: int
    expires_at: float


def _raise_closed(code: str = "ingress_closed") -> None:
    raise HostedHarnessError(
        code,
        "the hosted callback URL is no longer active",
        status_code=410,
    )


def _public_base_url(
    request: object = None,
    *,
    error_status: int = 500,
    raw: str | None = None,
) -> str:
    configured = (
        getattr(settings, "HARNESS_PUBLIC_BASE_URL", "") if raw is None else raw
    )
    value = str(configured or "").strip().rstrip("/")
    if not value:
        raise HostedHarnessError(
            "public_base_url_missing",
            "HARNESS_PUBLIC_BASE_URL is required for hosted callback URLs",
            status_code=error_status,
        )
    if not value.startswith("https://") or not _hostname(value):
        raise HostedHarnessError(
            "public_base_url_invalid",
            "HARNESS_PUBLIC_BASE_URL must be an HTTPS URL",
            status_code=error_status,
        )
    del request
    return value


def _hostname(url: str) -> str:
    """The host name of ``url``, or "" when it names none or does not parse."""
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


public_base_url = _public_base_url


def create_ingress_proxy_url(
    request,
    attempt: HostedHarnessAttempt,
    port: int,
    *,
    expires_in_seconds: int,
) -> str:
    """Create a URL capability for one attempt and one guest-selected HTTP port."""
    expires_at = time() + expires_in_seconds
    token = signing.dumps(
        {
            "attempt_id": str(attempt.id),
            "port": port,
            "expires_at": expires_at,
        },
        salt=_TOKEN_SALT,
        compress=True,
    )
    return (
        f"{_public_base_url(request)}/simulate/api/harness/ingress/"
        f"{quote(token, safe='')}/"
    )


def _grant_from_token(token: str) -> IngressGrant:
    try:
        payload = signing.loads(
            token,
            salt=_TOKEN_SALT,
            max_age=_TOKEN_MAX_AGE_SECONDS,
        )
    except (BadSignature, SignatureExpired) as exc:
        raise HostedHarnessError(
            "ingress_not_found",
            "the hosted callback URL is invalid",
            status_code=404,
        ) from exc
    if not isinstance(payload, dict):
        raise HostedHarnessError(
            "ingress_not_found", "the hosted callback URL is invalid", status_code=404
        )
    try:
        attempt_id = uuid.UUID(str(payload["attempt_id"]))
        port = int(payload["port"])
        expires_at = float(payload["expires_at"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HostedHarnessError(
            "ingress_not_found",
            "the hosted callback URL is invalid",
            status_code=404,
        ) from exc
    if isinstance(payload.get("port"), bool) or not 1 <= port <= 65535:
        raise HostedHarnessError(
            "ingress_not_found", "the hosted callback URL is invalid", status_code=404
        )
    if expires_at <= time():
        _raise_closed("ingress_expired")
    return IngressGrant(attempt_id=attempt_id, port=port, expires_at=expires_at)


def _active_attempt(grant: IngressGrant) -> HostedHarnessAttempt:
    try:
        attempt = HostedHarnessAttempt.no_workspace_objects.get(id=grant.attempt_id)
    except HostedHarnessAttempt.DoesNotExist as exc:
        raise HostedHarnessError(
            "ingress_not_found", "the hosted callback URL is invalid", status_code=404
        ) from exc
    if (
        attempt.state in _CLOSED_STATES
        or attempt.cleanup_verified_at is not None
        or timezone.now() >= attempt.expires_at
    ):
        _raise_closed()
    if not attempt.provider_ref:
        raise HostedHarnessError(
            "sandbox_not_ready",
            "the hosted sandbox has not been created",
            status_code=409,
        )
    return attempt


def _request_headers(request, provider_headers) -> dict[str, str]:
    headers = {
        name: value
        for name, value in request.headers.items()
        if name.lower() not in HOP_BY_HOP_HEADERS
        and name.lower() not in {"host", "content-length", "accept-encoding"}
    }
    headers["Accept-Encoding"] = "identity"
    headers.update(provider_headers)
    return headers


def proxy_ingress_request(request, token: str, target_path: str = "") -> HttpResponse:
    grant = _grant_from_token(token)
    attempt = _active_attempt(grant)
    # Inspect one extra byte to detect overflow without buffering the full request.
    body = request.read(MAX_REQUEST_BYTES + 1)
    if len(body) > MAX_REQUEST_BYTES:
        return HttpResponse("request body is too large", status=413)

    upstream = None
    try:
        preview = sandbox_preview(
            str(attempt.provider_ref),
            grant.port,
            expires_in_seconds=max(60, int(grant.expires_at - time())),
        )
        deadline = monotonic() + _RELAY_DEADLINE_SECONDS
        dest_url = target_url(
            preview.url,
            target_path,
            request.META.get("QUERY_STRING", ""),
        )
        headers = _request_headers(request, preview.headers)
        if requests.request is _DEFAULT_REQUESTS_REQUEST:
            with (
                requests.Session() as http,
                relay_deadline_guard(http, deadline, clock=monotonic) as aborted,
            ):
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise RelayDeadlineExceededError("upstream response timed out")
                connect_to = min(_RELAY_TIMEOUT[0], remaining)
                read_to = min(_RELAY_TIMEOUT[1], remaining)
                try:
                    upstream = http.request(
                        request.method,
                        dest_url,
                        headers=headers,
                        data=body,
                        timeout=(connect_to, read_to),
                        allow_redirects=False,
                        stream=True,
                    )
                except (requests.RequestException, OSError) as exc:
                    if aborted.is_set() or monotonic() >= deadline:
                        raise RelayDeadlineExceededError(
                            "upstream response timed out"
                        ) from exc
                    raise
                content = read_bounded_response(
                    upstream,
                    method=request.method,
                    max_bytes=MAX_RESPONSE_BYTES,
                    deadline=deadline,
                    aborted=aborted,
                    clock=monotonic,
                )
                status_code = upstream.status_code
                upstream_headers = upstream.headers
        else:
            upstream = requests.request(
                request.method,
                dest_url,
                headers=headers,
                data=body,
                timeout=_RELAY_TIMEOUT,
                allow_redirects=False,
                stream=True,
            )
            content = read_bounded_response(
                upstream,
                method=request.method,
                max_bytes=MAX_RESPONSE_BYTES,
                deadline=deadline,
                clock=monotonic,
            )
            status_code = upstream.status_code
            upstream_headers = upstream.headers
    except RelayResponseTooLargeError:
        return HttpResponse("upstream response is too large", status=502)
    except RelayDeadlineExceededError:
        return HttpResponse("upstream response timed out", status=504)
    except HostedHarnessError:
        raise
    except requests.RequestException as exc:
        logger.warning(
            "hosted ingress upstream failed attempt=%s provider_ref=%s: %s",
            attempt.id,
            attempt.provider_ref,
            exc,
        )
        raise HostedHarnessError(
            "ingress_unavailable",
            "the hosted callback service could not be reached",
            status_code=502,
            retryable=True,
        ) from exc
    except Exception as exc:
        logger.warning(
            "hosted ingress relay failed attempt=%s provider_ref=%s: %s: %s",
            attempt.id,
            attempt.provider_ref,
            type(exc).__name__,
            exc,
        )
        raise HostedHarnessError(
            "ingress_unavailable",
            "the hosted callback service could not be reached",
            status_code=502,
            retryable=True,
        ) from exc
    finally:
        if upstream is not None and callable(getattr(upstream, "close", None)):
            upstream.close()

    response = HttpResponse(content, status=status_code)
    for name, value in upstream_headers.items():
        if name.lower() not in RESPONSE_HEADERS_TO_SKIP:
            response[name] = value
    return response
