"""Run-scoped HTTP relay for managed sandbox callbacks.

Daytona can mint a no-header signed preview URL. E2B instead protects its public
host with a traffic-access-token header, so customer/provider traffic goes through
this platform URL. The relay signs only the attempt and port; it resolves the
sandbox and provider header server-side, reusing a recent lookup for a short time.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from time import monotonic, time
from typing import Any
from urllib.parse import quote, urlsplit

import requests
import urllib3
from django.conf import settings
from django.core import signing
from django.core.signing import BadSignature, SignatureExpired
from django.http import HttpResponse
from django.utils import timezone

from simulate.models import HostedHarnessAttempt
from simulate.services.hosted_harness import HostedHarnessError, attempt_displaced
from simulate.services.sandbox_relay import (
    HOP_BY_HOP_HEADERS,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    RelayDeadlineExceededError,
    RelayResponseTooLargeError,
    apply_relayed_response_headers,
    invalidate_sandbox_preview,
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


# Agent modes whose voice provider calls back into the sandbox: the provider's webhooks and
# tool calls reach the run through a public URL the guest asks the ingress endpoint for.
CALLBACK_AGENT_MODES = frozenset({"environment_backed", "provider_import"})


def refuse_callbacks_without_ingress(payload: Mapping[str, Any]) -> None:
    """Refuse a hosted job that needs provider callbacks into its sandbox when the selected
    sandbox provider has no public ingress. Admission and launch call this before anything is
    stored or any sandbox starts, so such a job never waits for a sandbox it cannot use."""
    agent = payload.get("agent")
    mode = agent.get("mode") if isinstance(agent, Mapping) else None
    if mode not in CALLBACK_AGENT_MODES:
        return
    from simulate.services.hosted_sandbox import (
        sandbox_provider_name,
        sandbox_supports_public_ingress,
    )

    if sandbox_supports_public_ingress():
        return
    raise HostedHarnessError(
        "ingress_unsupported",
        f"{mode} agents need provider callbacks into the sandbox, and public "
        f"callbacks are not supported on {sandbox_provider_name()} sandboxes",
        status_code=422,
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


_PUBLIC_BASE_URL_DOCS_PATH = "/docs/self-hosting/configuration/reference"
_PUBLIC_BASE_URL_MISSING_MESSAGE = (
    "Hosted Simulate environments require a public HTTPS callback URL configured "
    "by your workspace administrator. Set a public HTTPS API URL in your "
    "deployment configuration to enable hosted runs and environment design."
)
_PUBLIC_BASE_URL_INVALID_MESSAGE = (
    "The configured Simulate callback URL must use HTTPS with a valid hostname. "
    "Ask your workspace administrator to update the deployment configuration."
)
_SANDBOX_SDK_MISSING_MESSAGE = (
    "Hosted Simulate environments require the optional sandbox runtime package "
    "to be installed on this server. Ask your workspace administrator to install "
    "the sandbox extra or rebuild with sandbox support."
)
_SANDBOX_NOT_CONFIGURED_MESSAGE = (
    "Hosted Simulate environments require a configured sandbox provider "
    "(Daytona or E2B) and runtime template. Ask your workspace administrator "
    "to configure the sandbox provider in deployment settings."
)
_SIMULATOR_MODEL_UNCONFIGURED_MESSAGE = (
    "Hosted Simulate environments require a configured simulator model provider. "
    "Ask your workspace administrator to configure simulator model credentials "
    "or an AI Gateway model."
)


def hosted_runner_preflight_blockers() -> list[dict[str, object]]:
    """Return structured runner prerequisite blockers for hosted Simulate runs
    and environment builds, using product copy with no raw env var names."""
    import importlib.util

    blockers: list[dict[str, object]] = []
    try:
        _public_base_url(None)
    except HostedHarnessError as exc:
        if exc.code in ("public_base_url_missing", "public_base_url_invalid"):
            blockers.append(
                {
                    "code": exc.code,
                    "message": exc.message,
                    "docs_path": _PUBLIC_BASE_URL_DOCS_PATH,
                }
            )

    provider = (
        str(getattr(settings, "HOSTED_SANDBOX_PROVIDER", "daytona") or "daytona")
        .strip()
        .lower()
    )
    if provider == "e2b":
        sdk_installed = importlib.util.find_spec("e2b") is not None
        configured = bool(
            str(getattr(settings, "E2B_API_KEY", "") or "").strip()
            and str(getattr(settings, "ALK_E2B_TEMPLATE_REFERENCE", "") or "").strip()
        )
    elif provider == "daytona":
        sdk_installed = importlib.util.find_spec("daytona") is not None
        configured = bool(
            str(getattr(settings, "DAYTONA_API_KEY", "") or "").strip()
            and (
                str(getattr(settings, "ALK_DAYTONA_SNAPSHOT", "") or "").strip()
                or str(getattr(settings, "ALK_DAYTONA_DOCKERFILE", "") or "").strip()
            )
        )
    elif provider == "boxd":
        from simulate.services.hosted_sandbox.boxd import configuration_problem

        sdk_installed = importlib.util.find_spec("boxd") is not None
        configured = configuration_problem() is None
    else:
        sdk_installed = True
        configured = False

    if not sdk_installed:
        blockers.append(
            {
                "code": "sandbox_sdk_missing",
                "message": _SANDBOX_SDK_MISSING_MESSAGE,
                "docs_path": _PUBLIC_BASE_URL_DOCS_PATH,
            }
        )
    elif not configured:
        blockers.append(
            {
                "code": "sandbox_provider_not_configured",
                "message": _SANDBOX_NOT_CONFIGURED_MESSAGE,
                "docs_path": _PUBLIC_BASE_URL_DOCS_PATH,
            }
        )

    if not _simulator_model_configured():
        blockers.append(
            {
                "code": "simulator_model_not_configured",
                "message": _SIMULATOR_MODEL_UNCONFIGURED_MESSAGE,
                "docs_path": _PUBLIC_BASE_URL_DOCS_PATH,
            }
        )

    return blockers


def _simulator_model_configured() -> bool:
    """Return True when either the platform AI Gateway or direct simulator LLM
    credentials are configured in settings or the process environment."""
    import os

    def _val(name: str) -> str:
        return str(os.environ.get(name) or getattr(settings, name, "") or "").strip()

    gateway_url = _val("ALK_HOSTED_AGENTCC_BASE_URL") or _val("AGENTCC_BASE_URL")
    # The worker launches the sandbox and refuses without the harness key. This
    # check runs in the API process, which may hold only the internal key.
    gateway_key = _val("AGENTCC_HARNESS_API_KEY") or _val("AGENTCC_INTERNAL_API_KEY")
    if gateway_url and gateway_key:
        return True

    direct_keys = (
        "SIMULATOR_LLM_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "VERTEX_PROJECT",
        "GOOGLE_CLOUD_PROJECT",
        "AZURE_OPENAI_API_KEY",
    )
    return any(_val(name) for name in direct_keys)


def _trusted_self_hosted_https_fallback() -> str:
    """On a self-hosted deployment (no CLOUD_DEPLOYMENT), fall back to the
    operator's trusted server-side HTTPS API URL when no dedicated harness
    callback URL is set. Never reads request headers."""
    if str(getattr(settings, "CLOUD_DEPLOYMENT", "") or "").strip():
        return ""
    for attr in ("FI_API_PUBLIC_URL", "BASE_URL"):
        candidate = str(getattr(settings, attr, "") or "").strip().rstrip("/")
        if candidate.startswith("https://") and _hostname(candidate):
            return candidate
    return ""


def _public_base_url(
    request: object = None,
    *,
    status_code: int | None = None,
    error_status: int | None = None,
    raw: str | None = None,
) -> str:
    resolved_status = (
        error_status
        if error_status is not None
        else (status_code if status_code is not None else 400)
    )
    configured = (
        getattr(settings, "HARNESS_PUBLIC_BASE_URL", "") if raw is None else raw
    )
    value = str(configured or "").strip().rstrip("/") or (
        _trusted_self_hosted_https_fallback() if raw is None else ""
    )
    if not value:
        raise HostedHarnessError(
            "public_base_url_missing",
            _PUBLIC_BASE_URL_MISSING_MESSAGE,
            status_code=resolved_status,
            details={
                "action": "Configure a public HTTPS callback URL for Simulate in your deployment settings.",
                "docs_path": _PUBLIC_BASE_URL_DOCS_PATH,
            },
        )
    if not value.startswith("https://") or not _hostname(value):
        raise HostedHarnessError(
            "public_base_url_invalid",
            _PUBLIC_BASE_URL_INVALID_MESSAGE,
            status_code=resolved_status,
            details={
                "action": "Update the Simulate callback URL to a valid https:// address.",
                "docs_path": _PUBLIC_BASE_URL_DOCS_PATH,
            },
        )
    del request
    return value


def _hostname(url: str) -> str:
    """The host name of ``url``, or "" when it names none or does not parse."""
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def public_base_url(
    request: object = None,
    *,
    error_status: int = 500,
    status_code: int | None = None,
    raw: str | None = None,
) -> str:
    return _public_base_url(
        request,
        status_code=status_code,
        error_status=error_status if status_code is None else None,
        raw=raw,
    )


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
        attempt: HostedHarnessAttempt = (
            HostedHarnessAttempt.no_workspace_objects.using("default")
            .select_related("job")
            .get(id=grant.attempt_id)
        )
    except HostedHarnessAttempt.DoesNotExist as exc:
        raise HostedHarnessError(
            "ingress_not_found", "the hosted callback URL is invalid", status_code=404
        ) from exc
    if (
        attempt.state in _CLOSED_STATES
        or attempt_displaced(attempt, attempt.job)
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
    # Authorization and X-Api-Key pass on: the signed URL is what this route trusts,
    # so they are the secret the customer's agent told its voice provider to send.
    # A cookie can only be a browser's session with this platform.
    headers = {
        name: value
        for name, value in request.headers.items()
        if name.lower() not in HOP_BY_HOP_HEADERS
        and name.lower() not in {"cookie", "host", "content-length", "accept-encoding"}
    }
    headers["Accept-Encoding"] = "identity"
    headers.update(provider_headers)
    return headers


def _request_never_sent(exc: BaseException) -> bool:
    """Whether a relay failure happened before any request bytes reached the sandbox.

    True for a connect timeout or a connection that could not be opened (refused,
    unreachable, DNS failure). Everything else is False, including read timeouts, TLS
    errors and connections dropped mid-exchange: requests raises those while reading the
    response too, when the sandbox may already have received and acted on the body.
    """
    if isinstance(exc, requests.ConnectTimeout):
        return True
    if not isinstance(exc, requests.ConnectionError):
        return False
    seen: set[int] = set()
    pending: list[object] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, urllib3.exceptions.NewConnectionError):
            return True
        if isinstance(current, BaseException):
            pending.extend(current.args)
            pending.append(getattr(current, "reason", None))
            pending.append(current.__cause__)
            pending.append(current.__context__)
    return False


def proxy_ingress_request(request, token: str, target_path: str = "") -> HttpResponse:
    grant = _grant_from_token(token)
    attempt = _active_attempt(grant)
    # Inspect one extra byte to detect overflow without buffering the full request.
    body = request.read(MAX_REQUEST_BYTES + 1)
    if len(body) > MAX_REQUEST_BYTES:
        return HttpResponse("request body is too large", status=413)

    upstream = None
    try:
        deadline = monotonic() + _RELAY_DEADLINE_SECONDS
        preview_ttl = max(60, int(grant.expires_at - time()))
        for relay_attempt in range(2):
            if relay_attempt == 0:
                preview = sandbox_preview(
                    str(attempt.provider_ref),
                    grant.port,
                    expires_in_seconds=preview_ttl,
                )
            else:
                invalidate_sandbox_preview(str(attempt.provider_ref), grant.port)
                preview = sandbox_preview(
                    str(attempt.provider_ref),
                    grant.port,
                    expires_in_seconds=preview_ttl,
                    bypass_cache=True,
                )
            dest_url = target_url(
                preview.url,
                target_path,
                request.META.get("QUERY_STRING", ""),
            )
            headers = _request_headers(request, preview.headers)
            try:
                if requests.request is _DEFAULT_REQUESTS_REQUEST:
                    with (
                        requests.Session() as http,
                        relay_deadline_guard(
                            http, deadline, clock=monotonic
                        ) as aborted,
                    ):
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise RelayDeadlineExceededError(
                                "upstream response timed out"
                            )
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
                        if relay_attempt == 0 and upstream.status_code in (401, 403):
                            if callable(getattr(upstream, "close", None)):
                                upstream.close()
                            upstream = None
                            continue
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
                    if relay_attempt == 0 and upstream.status_code in (401, 403):
                        if callable(getattr(upstream, "close", None)):
                            upstream.close()
                        upstream = None
                        continue
                    content = read_bounded_response(
                        upstream,
                        method=request.method,
                        max_bytes=MAX_RESPONSE_BYTES,
                        deadline=deadline,
                        clock=monotonic,
                    )
                    status_code = upstream.status_code
                    upstream_headers = upstream.headers
                break
            except requests.RequestException as exc:
                if upstream is not None and callable(getattr(upstream, "close", None)):
                    upstream.close()
                    upstream = None
                # Retry only when the request provably never reached the sandbox. A read
                # timeout or a connection dropped after sending may mean the sandbox already
                # handled the body, and sending it again could make the agent act twice.
                if (
                    relay_attempt == 0
                    and _request_never_sent(exc)
                    and monotonic() < deadline
                ):
                    continue
                raise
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
    apply_relayed_response_headers(response, upstream_headers)
    return response
