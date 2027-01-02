"""Bounded typed requests to TypeSafe's System One API (BYOK or managed credits).

In BYOK mode, requests go through the AgentCC gateway's /v1/systemone by
default: the backend authenticates with its internal key and hands the gateway
the org's TypeSafe key in x-agentcc-provider-key for that one call.
JEV_TRANSPORT=direct calls TypeSafe from the backend instead, for local dev
without a gateway.

In managed mode (Future AGI credits), requests always go through the internal
service gateway's /v1/systemone with ``x-agentcc-billing-mode: managed``,
``X-Org-Id``, ``X-Workspace-Id``, ``Idempotency-Key`` and
``x-agentcc-request-id`` — never ``x-agentcc-provider-key`` and never direct
to TypeSafe.
"""

import os
import random
import re
import threading
import time
from decimal import Decimal, InvalidOperation
from functools import lru_cache

import structlog
from django.conf import settings

from agentic_eval.core.utils.paid_dispatch import mark_paid_dispatch
from ee.jev.mapping import JevMappingError, check_input_size
from tfc.ee_gates import is_jev_model

logger = structlog.get_logger(__name__)

TYPESAFE_BASE_URL = "https://api.typesafe.ai"
PROVIDER_KEY_HEADER = "x-agentcc-provider-key"
BILLING_MODE_HEADER = "x-agentcc-billing-mode"
COST_HEADER = "x-agentcc-cost"
DISPATCHED_HEADER = "x-agentcc-dispatched"
TAGS_HEADER = "x-agentcc-tags"
_MAX_RESPONSE_BYTES = 10 * 1024 * 1024
# Gateway error codes are snake_case identifiers; anything else is not read.
_GATEWAY_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# The gateway's id for a request (a ULID), which its logs are found by.
REQUEST_ID_HEADER = "x-agentcc-request-id"
_REQUEST_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")
_COST_PATTERN = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,12})?")
_SAFE_META_TOKEN = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
# The gateway refused to carry the org's key, so the call never reached
# TypeSafe. These are deployment faults; no retry can fix them.
_GATEWAY_REFUSALS = frozenset(
    {
        "byok_required",
        "decision_provider_not_configured",
        "provider_key_header_not_allowed",
    }
)
_MANAGED_CREDIT_CODES = frozenset(
    {
        "managed_credits_exhausted",
        "managed_credits_insufficient",
        "agent_budget_exhausted",
        "budget_paused",
        "usage_paused",
        "balance_exhausted",
        "budget_exceeded",
        "org_budget_exceeded",
    }
)
_MANAGED_DENIED_CODES = frozenset(
    {
        "managed_not_enabled",
        "managed_model_not_allowed",
        "managed_model_not_offered",
        "model_not_permitted",
        "billing_mode_restricted",
        "org_policy_denied",
        "managed_data_collection_denied",
        "managed_org_mismatch",
        "internal_service_org_mismatch",
        "byok_required",
        "managed_route_denied",
        "permission_denied",
    }
)
_IDEMPOTENCY_PENDING_CODES = frozenset(
    {
        "idempotency_in_progress",
        "idempotency_unavailable",
        "idempotency_key_reused",
        "idempotency_stream_not_replayable",
        "idempotency_response_not_replayable",
    }
)
_IDENTITY_HEADER_NAMES = frozenset(
    {
        "authorization",
        "x-org-id",
        "x-workspace-id",
        "x-agentcc-request-id",
        "x-request-id",
        "x-agentcc-provider-key",
        "x-agentcc-billing-mode",
    }
)
_MANAGED_IN_FLIGHT_MAX_RETRIES = 2


class JevGatewayError(RuntimeError):
    def __init__(self, code="JEV_PROVIDER_ERROR", retryable=False, retry_after=None):
        self.code, self.retryable, self.retry_after = code, retryable, retry_after
        super().__init__(code)


@lru_cache(maxsize=1)
def _semaphore(limit):
    return threading.BoundedSemaphore(limit)


def _provider_error(status, retry_after=None):
    """Map a TypeSafe HTTP status to a typed, body-free error."""
    if status in (401, 403):
        # The org's key was rejected; retrying cannot help.
        return JevGatewayError("JEV_KEY_INVALID")
    if status == 429:
        return JevGatewayError("JEV_RATE_LIMITED", True, retry_after)
    if status in (408, 504):
        return JevGatewayError("JEV_TIMEOUT", True, retry_after)
    return JevGatewayError("JEV_PROVIDER_ERROR", status in (500, 502, 503), retry_after)


def _gateway_error(status, code=None, retry_after=None, upstream_status=None):
    """Map a gateway error to a typed, body-free error: its code first, then
    its status. The gateway itself never retries."""
    if code == "provider_key_rejected":
        # TypeSafe rejected the org's key; retrying cannot help.
        return JevGatewayError("JEV_KEY_INVALID")
    if code in _GATEWAY_REFUSALS:
        return JevGatewayError()
    if status == 429:
        return JevGatewayError("JEV_RATE_LIMITED", True, retry_after)
    if status == 504:
        return JevGatewayError("JEV_TIMEOUT", True, retry_after)
    if code == "upstream_invalid_response":
        # TypeSafe answered 200, so the org's key was billed; a retry would bill
        # it again. The same answer is final on the direct transport.
        return JevGatewayError()
    if status == 502 and upstream_status is not None:
        # TypeSafe answered with a status the gateway does not map (500, 501,
        # 415, a redirect...): retry only what the direct transport retries.
        # A 502 without one is the gateway getting no answer, and is retried.
        return JevGatewayError(
            "JEV_PROVIDER_ERROR", upstream_status in (500, 502, 503), retry_after
        )
    # 400, 402, 404, 413 and 422 are final, and so is any status the gateway
    # does not map: a 401 is the gateway refusing the internal key, not the
    # org's, and a retry after a gateway 500 could bill the org's key twice.
    return JevGatewayError("JEV_PROVIDER_ERROR", status in (502, 503), retry_after)


def _managed_gateway_error(
    status, code=None, retry_after=None, upstream_status=None, *, dispatched=None
):
    """Map a managed gateway refusal/error without ever authorizing a retry of
    an already-dispatched or ambiguous call."""
    if status == 402 or code in _MANAGED_CREDIT_CODES:
        return JevGatewayError("JEV_CREDITS_EXHAUSTED", False)
    if status == 403 or code in _MANAGED_DENIED_CODES:
        return JevGatewayError("JEV_MANAGED_DENIED", False)
    if code == "managed_billing_unavailable":
        return JevGatewayError("JEV_PROVIDER_ERROR", dispatched is False, retry_after)
    if code in _IDEMPOTENCY_PENDING_CODES:
        return JevGatewayError("JEV_PROVIDER_ERROR", False)
    if status == 429:
        return JevGatewayError("JEV_RATE_LIMITED", dispatched is False, retry_after)
    if status == 504:
        return JevGatewayError("JEV_TIMEOUT", False)
    error = _gateway_error(status, code, retry_after, upstream_status)
    if dispatched is not False:
        return JevGatewayError(error.code, False)
    return error


def _gateway_code(response):
    """The code from the gateway's error envelope. The message is never read:
    it may carry TypeSafe's text about the request."""
    if len(response.content) > _MAX_RESPONSE_BYTES:
        return None
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        return None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) and _GATEWAY_CODE.fullmatch(code) else None


def _gateway_error_metadata(response):
    """Extract allowlisted short metadata tokens (limit_source, remedy_hint)
    from a gateway error envelope. Never reads prose."""
    if len(response.content) > _MAX_RESPONSE_BYTES:
        return {}
    try:
        body = response.json()
    except (ValueError, AttributeError):
        return {}
    if not isinstance(body, dict):
        return {}
    error = body.get("error")
    sources = []
    if isinstance(error, dict):
        if isinstance(error.get("metadata"), dict):
            sources.append(error["metadata"])
        sources.append(error)
    if isinstance(body.get("metadata"), dict):
        sources.append(body["metadata"])
    out = {}
    for key in ("limit_source", "remedy_hint"):
        for src in sources:
            val = src.get(key)
            if isinstance(val, str) and _SAFE_META_TOKEN.fullmatch(val):
                out[key] = val
                break
    return out


def _upstream_status(response):
    """The status TypeSafe answered with, when the gateway got an answer."""
    value = response.headers.get("x-agentcc-upstream-status", "")
    return int(value) if value.isdigit() and len(value) == 3 else None


def _request_id(response):
    """The gateway's id for the call, when it is one; nothing else of the
    header is kept."""
    value = response.headers.get(REQUEST_ID_HEADER, "")
    return value if _REQUEST_ID.fullmatch(value) else None


def _response_dispatched(response):
    """Tri-state attestation from ``x-agentcc-dispatched``: True, False, or None."""
    value = response.headers.get(DISPATCHED_HEADER)
    if value == "true":
        return True
    if value == "false":
        return False
    return None


def _response_cost_usd(response):
    """Validated non-negative Decimal cost from ``x-agentcc-cost``, or None."""
    value = response.headers.get(COST_HEADER, "")
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _COST_PATTERN.fullmatch(text):
        return None
    try:
        cost = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return cost if cost.is_finite() and cost >= 0 else None


def _internal_api_key():
    return str(
        getattr(settings, "AGENTCC_INTERNAL_API_KEY", "")
        or os.environ.get("AGENTCC_INTERNAL_API_KEY")
        or ""
    ).strip()


def _gateway_metered_ledger():
    """Return the active GatewayMeteredLedger if configured, else None."""
    try:
        from model_hub.services import credit_ledger_port

        ledger = credit_ledger_port.get_credit_ledger()
    except Exception:  # noqa: BLE001 - optional ledger boundary
        return None
    if getattr(ledger, "ledger_kind", None) == "gateway_metered":
        return ledger
    return None


def _billed_org_for_route(port, gateway_route, fallback_org_id):
    """Return the X-Org-Id the gateway bills: license-bound org on self-hosted
    EE when the port names a valid one, else the request organization."""
    from model_hub.services.model_route import valid_gateway_service_id

    billed = getattr(port, "billed_organization_id", None)
    if not callable(billed):
        return str(fallback_org_id)
    value = billed(gateway_route)
    if value is None:
        return str(fallback_org_id)
    if valid_gateway_service_id(value):
        return value
    logger.warning(
        "jev_managed_billed_org_invalid_using_request_org",
        value_type=type(value).__name__,
    )
    return str(fallback_org_id)


def _retry_after_seconds(raw, *, maximum=10.0):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if 0 <= value <= maximum:
        return value
    return None


class JevSystemOneClient:
    def __init__(
        self,
        *,
        api_key=None,
        managed_route=None,
        sleep=time.sleep,
        clock=time.monotonic,
        jitter=None,
    ):
        if api_key is not None and managed_route is not None:
            raise ValueError("api_key and managed_route are mutually exclusive")
        self.api_key = api_key
        self.managed_route = managed_route
        self.sleep, self.clock = sleep, clock
        self.jitter = jitter or (lambda upper: random.uniform(0, upper))
        self.attempt = 0
        self.attempts = []
        # The gateway's id for the last call, success or error (None on the
        # direct transport).
        self.gateway_request_id = None
        # Gateway-billed inference cost in USD from x-agentcc-cost on managed runs.
        self.last_cost_usd = None

    @property
    def is_managed(self) -> bool:
        return self.managed_route is not None

    def _gateway_url(self):
        from agentcc.services.gateway_client import resolve_gateway_internal_url

        base_url = resolve_gateway_internal_url()
        # Only whether the internal key is set: an error raised here keeps
        # this frame, and so its locals, for Sentry.
        internal_key_set = bool(_internal_api_key())
        if not (base_url and internal_key_set):
            # Never fall back to calling TypeSafe directly: that would take the
            # org's key off the gateway without anyone choosing it.
            logger.error(
                "jev_gateway_not_configured",
                gateway_url_set=bool(base_url),
                internal_key_set=internal_key_set,
            )
            raise JevGatewayError()
        return base_url.rstrip("/") + "/v1/systemone"

    def _managed_endpoint(self):
        """Return ``(url, token)`` for managed /v1/systemone calls.

        Never honors ``JEV_TRANSPORT=direct`` and never falls back to BYOK.
        """
        from model_hub.services.model_route import (
            InsufficientCreditError,
            ManagedRouteDenied,
            ModelRouteError,
        )

        port = self.managed_route.port
        endpoint = getattr(port, "systemone_endpoint", None)
        try:
            if callable(endpoint):
                url, token = endpoint()
            else:
                port.before_send()
                base = (
                    str(
                        getattr(settings, "AGENTCC_INTERNAL_SERVICE_URL", "")
                        or os.environ.get("AGENTCC_INTERNAL_SERVICE_URL")
                        or ""
                    )
                    .strip()
                    .rstrip("/")
                )
                token = str(
                    getattr(settings, "AGENTCC_INTERNAL_SERVICE_TOKEN", "")
                    or os.environ.get("AGENTCC_INTERNAL_SERVICE_TOKEN")
                    or ""
                ).strip()
                if not (base and token):
                    logger.error(
                        "jev_managed_gateway_not_configured",
                        service_url_set=bool(base),
                        service_token_set=bool(token),
                    )
                    raise JevGatewayError()
                url = f"{base}/v1/systemone"
        except InsufficientCreditError:
            raise JevGatewayError("JEV_CREDITS_EXHAUSTED", False) from None
        except ManagedRouteDenied as exc:
            if exc.code in ("MANAGED_ROUTE_UNAVAILABLE", "MANAGED_GATEWAY_UNAVAILABLE"):
                raise JevGatewayError("JEV_PROVIDER_ERROR", exc.retryable) from None
            raise JevGatewayError("JEV_MANAGED_DENIED", False) from None
        except ModelRouteError as exc:
            raise JevGatewayError("JEV_PROVIDER_ERROR", exc.retryable) from None
        if not (isinstance(url, str) and url and isinstance(token, str) and token):
            raise JevGatewayError()
        return url, token

    def _managed_headers(
        self, gateway_route, port_headers, request_id, *, credit_repeat=False
    ):
        """Build managed /v1/systemone headers without binding secrets in caller locals."""
        _, token = self._managed_endpoint()
        port = self.managed_route.port
        headers = {}
        for name, value in dict(port_headers or {}).items():
            if str(name).strip().lower() in _IDENTITY_HEADER_NAMES:
                continue
            headers[str(name)] = str(value)
        has_idem = any(k.lower() == "idempotency-key" for k in headers)
        if not has_idem:
            headers["Idempotency-Key"] = f"dsx:{request_id}"
        billed_org = _billed_org_for_route(
            port, gateway_route, self.managed_route.organization_id
        )
        headers["Authorization"] = f"Bearer {token}"
        headers["Content-Type"] = "application/json"
        headers["X-Org-Id"] = billed_org
        headers["X-Workspace-Id"] = str(self.managed_route.workspace_id)
        headers[BILLING_MODE_HEADER] = "managed"
        headers[REQUEST_ID_HEADER] = str(request_id)
        if credit_repeat:
            tag_key = next(
                (k for k in headers if k.lower() == TAGS_HEADER), TAGS_HEADER
            )
            tags = [t for t in headers.get(tag_key, "").split(",") if t]
            if "credit-repeat" not in tags:
                headers[tag_key] = ",".join([*tags, "credit-repeat"])
        return headers

    def _headers(self, gateway):
        if not gateway:
            return {
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            }
        return {
            "Authorization": f"Bearer {_internal_api_key()}",
            # The org's own key, for this one call. The gateway never uses an
            # operator key for an internal-key decision call.
            PROVIDER_KEY_HEADER: self.api_key,
            "Content-Type": "application/json",
        }

    def invalid_response(self, reason, code="JEV_PROVIDER_ERROR"):
        """A 200 whose body can't be used (``reason``: too_large, not_json,
        not_object or error_body; a caller whose own check rejects the answer
        reports it the same way), logged with the gateway's id for the call,
        which finds what came back in the gateway's logs. Returns the error to
        raise. Nothing of the body is logged."""
        logger.warning(
            "jev_invalid_response",
            reason=reason,
            code=code,
            attempt=self.attempt,
            gateway_request_id=self.gateway_request_id,
        )
        return JevGatewayError(code)

    def _transport(self, payload):
        if self.is_managed:
            url, _ = self._managed_endpoint()
            return (
                url,
                {**payload, "model": self.managed_route.gateway_model},
                True,
            )
        # Only an explicit "direct" leaves the gateway.
        gateway = getattr(settings, "JEV_TRANSPORT", "gateway") != "direct"
        if gateway:
            return (
                self._gateway_url(),
                {**payload, "model": "typesafe/" + payload["model"]},
                True,
            )
        base_url = getattr(settings, "TYPESAFE_BASE_URL", "") or TYPESAFE_BASE_URL
        return base_url.rstrip("/") + "/v1/systemone", payload, False

    def _request(self, payload, timeout):
        import httpx

        self.gateway_request_id = None
        if not self.api_key:
            raise JevGatewayError("JEV_KEY_MISSING")
        url, body, gateway = self._transport(payload)
        try:
            # The headers are built in the call and never bound to a name: the
            # errors raised below keep this frame, and Sentry reports a
            # frame's locals, where its scrubber knows only some key names.
            mark_paid_dispatch()
            response = httpx.post(
                url,
                json=body,
                timeout=timeout,
                follow_redirects=False,
                headers=self._headers(gateway),
            )
        except httpx.TimeoutException:
            raise JevGatewayError("JEV_TIMEOUT", True) from None
        except httpx.HTTPError:
            raise JevGatewayError("JEV_PROVIDER_ERROR", True) from None
        if gateway:
            self.gateway_request_id = _request_id(response)
        if response.status_code != 200:
            retry_after = response.headers.get("Retry-After")
            if gateway:
                code = _gateway_code(response)
                upstream_status = _upstream_status(response)
                # Only the gateway's status, code and request id: never its
                # message, the body or another header. A refusal by the gateway
                # itself (a rotated internal key, a gateway without
                # /v1/systemone) shows here.
                logger.warning(
                    "jev_gateway_error",
                    status=response.status_code,
                    code=code,
                    upstream_status=upstream_status,
                    gateway_request_id=self.gateway_request_id,
                )
                raise _gateway_error(
                    response.status_code, code, retry_after, upstream_status
                )
            raise _provider_error(response.status_code, retry_after)
        if len(response.content) > _MAX_RESPONSE_BYTES:
            raise self.invalid_response("too_large")
        try:
            return response.json()
        except ValueError:
            raise self.invalid_response("not_json") from None

    def _admit_managed(self, request_id):
        from model_hub.services.model_route import (
            InsufficientCreditError,
            ManagedRouteDenied,
            ModelRouteError,
        )

        port = self.managed_route.port
        try:
            gateway_route = port.authorize(
                organization_id=self.managed_route.organization_id,
                workspace_id=self.managed_route.workspace_id,
                model_name=self.managed_route.gateway_model,
                operation=self.managed_route.operation,
                request_id=request_id,
            )
        except InsufficientCreditError:
            raise JevGatewayError("JEV_CREDITS_EXHAUSTED", False) from None
        except ManagedRouteDenied as exc:
            if exc.code in ("MANAGED_ROUTE_UNAVAILABLE", "MANAGED_GATEWAY_UNAVAILABLE"):
                raise JevGatewayError("JEV_PROVIDER_ERROR", exc.retryable) from None
            raise JevGatewayError("JEV_MANAGED_DENIED", False) from None
        except ModelRouteError as exc:
            raise JevGatewayError("JEV_PROVIDER_ERROR", exc.retryable) from None
        except Exception as exc:  # noqa: BLE001 - port admission boundary
            logger.warning(
                "jev_managed_admission_failed", error_type=type(exc).__name__
            )
            raise JevGatewayError("JEV_PROVIDER_ERROR", True) from None
        if gateway_route is None:
            raise JevGatewayError("JEV_MANAGED_DENIED", False)
        return gateway_route

    def _release_port_route(self, gateway_route):
        try:
            self.managed_route.port.release(gateway_route)
        except Exception as exc:  # noqa: BLE001 - best-effort release
            logger.warning("jev_managed_release_failed", error_type=type(exc).__name__)

    def _evaluate_managed(self, payload, timeout, deadline):
        import httpx

        from model_hub.services import model_route

        if payload["model"] != self.managed_route.model:
            raise JevGatewayError("JEV_MANAGED_DENIED", False)
        if not self.managed_route.workspace_id:
            raise JevGatewayError("JEV_MANAGED_DENIED", False)

        url, body, _ = self._transport(payload)
        request_id = model_route.new_request_id()
        gateway_route = self._admit_managed(request_id)
        try:
            port_headers = dict(
                self.managed_route.port.request_headers(gateway_route) or {}
            )
        except Exception as exc:  # noqa: BLE001 - header build failure releases route
            self._release_port_route(gateway_route)
            logger.warning("jev_managed_headers_failed", error_type=type(exc).__name__)
            raise JevGatewayError("JEV_PROVIDER_ERROR", True) from None

        dispatch_id = next(
            (
                str(val)
                for key, val in port_headers.items()
                if str(key).strip().lower() == "idempotency-key" and str(val).strip()
            ),
            f"dsx:{request_id}",
        )
        ledger = _gateway_metered_ledger()
        hold_id = None
        if ledger is not None:
            try:
                hold_id = ledger.hold(
                    org=self.managed_route.organization_id,
                    workspace=self.managed_route.workspace_id,
                    amount_estimate=Decimal("0"),
                    idempotency_key=dispatch_id,
                    purpose="jev_eval",
                    metadata={
                        "model": self.managed_route.gateway_model,
                        "operation": self.managed_route.operation,
                    },
                )
                if ledger.mark_sent(hold_id) is not True:
                    ledger.release(hold_id)
                    hold_id = None
                    self._release_port_route(gateway_route)
                    raise JevGatewayError("JEV_PROVIDER_ERROR", False)
            except JevGatewayError:
                raise
            except Exception as exc:  # noqa: BLE001 - ledger fence failure fails closed
                if hold_id is not None:
                    try:
                        ledger.release(hold_id)
                    except Exception as release_exc:  # noqa: BLE001 - best-effort cleanup
                        logger.warning(
                            "jev_managed_ledger_release_failed",
                            error_type=type(release_exc).__name__,
                        )
                self._release_port_route(gateway_route)
                logger.warning(
                    "jev_managed_ledger_fence_failed", error_type=type(exc).__name__
                )
                raise JevGatewayError("JEV_PROVIDER_ERROR", False) from None

        in_flight_retries = 0
        idempotency_retries = 0
        idempotency_pending = False
        credit_repeat = False
        attempt = 0

        while True:
            attempt += 1
            remaining = deadline - self.clock()
            if remaining <= 0:
                if ledger is not None and hold_id is not None:
                    ledger.mark_pending_hold(hold_id)
                self.attempts.append(
                    {
                        "attempt": attempt,
                        "outcome": "error",
                        "usage": {},
                        "code": "JEV_TIMEOUT",
                        "gateway_request_id": None,
                        "billing_mode": "managed",
                    }
                )
                raise JevGatewayError("JEV_TIMEOUT", False)

            self.attempt = attempt
            self.gateway_request_id = None
            self.last_cost_usd = None
            try:
                mark_paid_dispatch()
                response = httpx.post(
                    url,
                    json=body,
                    timeout=min(timeout, remaining),
                    follow_redirects=False,
                    headers=self._managed_headers(
                        gateway_route,
                        port_headers,
                        request_id,
                        credit_repeat=credit_repeat,
                    ),
                )
            except httpx.TimeoutException:
                if ledger is not None and hold_id is not None:
                    ledger.mark_pending_hold(hold_id)
                self.attempts.append(
                    {
                        "attempt": attempt,
                        "outcome": "error",
                        "usage": {},
                        "code": "JEV_TIMEOUT",
                        "gateway_request_id": None,
                        "billing_mode": "managed",
                    }
                )
                raise JevGatewayError("JEV_TIMEOUT", False) from None
            except httpx.HTTPError:
                if ledger is not None and hold_id is not None:
                    ledger.mark_pending_hold(hold_id)
                self.attempts.append(
                    {
                        "attempt": attempt,
                        "outcome": "error",
                        "usage": {},
                        "code": "JEV_PROVIDER_ERROR",
                        "gateway_request_id": None,
                        "billing_mode": "managed",
                    }
                )
                raise JevGatewayError("JEV_PROVIDER_ERROR", False) from None

            self.gateway_request_id = _request_id(response)
            dispatched = _response_dispatched(response)
            cost_decimal = _response_cost_usd(response)

            if response.status_code == 200:
                self.last_cost_usd = (
                    float(cost_decimal) if cost_decimal is not None else None
                )
                if ledger is not None and hold_id is not None:
                    if self.gateway_request_id:
                        try:
                            ledger.link_response(
                                hold_id,
                                gateway_request_id=self.gateway_request_id,
                                billed_cost_hint=cost_decimal,
                            )
                        except Exception as exc:  # noqa: BLE001 - never discard paid 200
                            logger.warning(
                                "jev_managed_ledger_link_failed",
                                error_type=type(exc).__name__,
                                gateway_request_id=self.gateway_request_id,
                            )
                            try:
                                ledger.mark_pending_hold(
                                    hold_id,
                                    gateway_request_id=self.gateway_request_id,
                                )
                            except Exception as pending_exc:  # noqa: BLE001 - best-effort bookkeeping
                                logger.warning(
                                    "jev_managed_ledger_pending_failed",
                                    error_type=type(pending_exc).__name__,
                                    gateway_request_id=self.gateway_request_id,
                                )
                    else:
                        ledger.mark_pending_hold(hold_id)
                if len(response.content) > _MAX_RESPONSE_BYTES:
                    error = self.invalid_response("too_large")
                else:
                    try:
                        data = response.json()
                    except ValueError:
                        error = self.invalid_response("not_json")
                    else:
                        if not isinstance(data, dict):
                            error = self.invalid_response("not_object")
                        elif "error" in data:
                            error = self.invalid_response("error_body")
                        else:
                            record = {
                                "attempt": attempt,
                                "outcome": "success",
                                "usage": data.get("usage", {}),
                                "gateway_request_id": self.gateway_request_id,
                                "billing_mode": "managed",
                            }
                            if self.last_cost_usd is not None:
                                record["gateway_cost_usd"] = self.last_cost_usd
                            self.attempts.append(record)
                            return data
                self.attempts.append(
                    {
                        "attempt": attempt,
                        "outcome": "error",
                        "usage": {},
                        "code": error.code,
                        "gateway_request_id": self.gateway_request_id,
                        "billing_mode": "managed",
                    }
                )
                raise error

            retry_after = response.headers.get("Retry-After")
            code = _gateway_code(response)
            upstream_status = _upstream_status(response)
            metadata = _gateway_error_metadata(response)
            logger.warning(
                "jev_managed_gateway_error",
                status=response.status_code,
                code=code,
                upstream_status=upstream_status,
                dispatched=dispatched,
                gateway_request_id=self.gateway_request_id,
            )

            # Bounded same-key retry for pre-upstream in-flight credit holds.
            if (
                response.status_code == 402
                and code == "managed_credits_insufficient"
                and dispatched is False
                and not idempotency_pending
                and metadata.get("limit_source") == "agentcc_in_flight"
                and metadata.get("remedy_hint") == "retry"
                and in_flight_retries < _MANAGED_IN_FLIGHT_MAX_RETRIES
            ):
                delay = _retry_after_seconds(retry_after, maximum=10.0)
                if delay is None:
                    delay = self.jitter(2**in_flight_retries)
                if self.clock() + delay < deadline:
                    self.attempts.append(
                        {
                            "attempt": attempt,
                            "outcome": "error",
                            "usage": {},
                            "code": "JEV_CREDITS_EXHAUSTED",
                            "gateway_request_id": self.gateway_request_id,
                            "billing_mode": "managed",
                        }
                    )
                    self.sleep(delay)
                    in_flight_retries += 1
                    credit_repeat = True
                    continue

            # Bounded same-key retry (once) for exact idempotency-in-progress/unavailable.
            if (
                (response.status_code, code)
                in {
                    (409, "idempotency_in_progress"),
                    (503, "idempotency_unavailable"),
                }
                and dispatched is not True
                and idempotency_retries < 1
            ):
                idempotency_pending = True
                delay = _retry_after_seconds(retry_after, maximum=1.0)
                if delay is None:
                    delay = min(1.0, self.jitter(1.0))
                if self.clock() + delay < deadline:
                    self.attempts.append(
                        {
                            "attempt": attempt,
                            "outcome": "error",
                            "usage": {},
                            "code": "JEV_PROVIDER_ERROR",
                            "gateway_request_id": self.gateway_request_id,
                            "billing_mode": "managed",
                        }
                    )
                    self.sleep(delay)
                    idempotency_retries += 1
                    continue

            if code in _IDEMPOTENCY_PENDING_CODES:
                idempotency_pending = True

            if ledger is not None and hold_id is not None:
                if dispatched is False and not idempotency_pending:
                    ledger.release(hold_id)
                else:
                    ledger.mark_pending_hold(
                        hold_id, gateway_request_id=self.gateway_request_id
                    )

            error = _managed_gateway_error(
                response.status_code,
                code,
                retry_after,
                upstream_status,
                dispatched=dispatched,
            )
            self.attempts.append(
                {
                    "attempt": attempt,
                    "outcome": "error",
                    "usage": {},
                    "code": error.code,
                    "gateway_request_id": self.gateway_request_id,
                    "billing_mode": "managed",
                }
            )
            raise error from None

    def _validate_model(self, model):
        if not is_jev_model(model):
            raise JevMappingError(
                "JEV_MODEL_UNKNOWN", "model", "Unsupported Jev model."
            )

    def evaluate(self, model, state, questions, *, timeout=35):
        self._validate_model(model)
        payload = {"model": model, "state": state, "questions": questions}
        check_input_size(payload)
        self.attempt, self.attempts = 0, []
        self.gateway_request_id = None
        self.last_cost_usd = None
        deadline = self.clock() + min(getattr(settings, "JEV_TOTAL_DEADLINE", 90), 90)
        semaphore = _semaphore(max(1, int(getattr(settings, "JEV_MAX_CONCURRENT", 8))))
        if not semaphore.acquire(timeout=max(0, deadline - self.clock())):
            raise JevGatewayError("JEV_TIMEOUT", True)
        try:
            if self.is_managed:
                return self._evaluate_managed(payload, timeout, deadline)
            for attempt in range(
                1, min(int(getattr(settings, "JEV_MAX_RETRIES", 2)), 2) + 2
            ):
                remaining = deadline - self.clock()
                if remaining <= 0:
                    raise JevGatewayError("JEV_TIMEOUT", True)
                self.attempt = attempt
                try:
                    response = self._request(payload, min(timeout, remaining))
                    if not isinstance(response, dict):
                        raise self.invalid_response("not_object")
                    if "error" in response:
                        raise self.invalid_response("error_body")
                    # A returned 200 is final even when its read ran a little
                    # past the deadline: the org's key was charged for it, and
                    # the deadline is checked before every send.
                    # Only allowlisted accounting fields are retained; never the body.
                    self.attempts.append(
                        {
                            "attempt": attempt,
                            "outcome": "success",
                            "usage": response.get("usage", {}),
                            "gateway_request_id": self.gateway_request_id,
                        }
                    )
                    return response
                except JevGatewayError as exc:
                    error = exc
                except (ValueError, TypeError):
                    error = JevGatewayError()
                self.attempts.append(
                    {
                        "attempt": attempt,
                        "outcome": "error",
                        "usage": {},
                        "code": error.code,
                        "gateway_request_id": self.gateway_request_id,
                    }
                )
                if (
                    not error.retryable
                    or attempt
                    >= min(int(getattr(settings, "JEV_MAX_RETRIES", 2)), 2) + 1
                ):
                    raise error from None
                delay = self.jitter(2 ** (attempt - 1))
                try:
                    retry_after = float(error.retry_after)
                    if 0 <= retry_after <= 10:
                        delay = retry_after
                except (TypeError, ValueError):
                    pass
                if self.clock() + delay >= deadline:
                    raise JevGatewayError("JEV_TIMEOUT", True) from None
                self.sleep(delay)
            raise JevGatewayError()
        finally:
            semaphore.release()
