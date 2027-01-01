"""Internal-service managed routing. The gateway is the sole billing authority.

No admission HTTP call, wallet write or balance pre-check belongs here.
Routing is on by default wherever the service URL and token are configured,
self-hosted included; the explicit switch withdraws it.

The billed organization is always the credential's bound organization. On a
self-hosted install that is the license's organization claim from activation:
without it routing is off (``credential_org_unbound``, or
``license_token_not_cached`` before a live token is cached), and the request's
own organization is never billed. Hosted installs bill the request's own
organization. Only a port that defines ``billed_organization_id`` can set the
billed organization, and production enablement requires the gateway's
matching-organization check.
"""

from __future__ import annotations

import importlib
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
import structlog

from ee.usage.services import gateway_llm_client as gateway

try:
    from model_hub.services.model_route import (
        GatewayClientRouting,
        ManagedModelEligibility,
        ManagedRouteDenied,
        valid_gateway_service_id,
    )

    _MODEL_ROUTE_AVAILABLE = True
except ImportError:
    _MODEL_ROUTE_AVAILABLE = False

    class GatewayClientRouting:  # type: ignore[no-redef]
        pass

    @dataclass(frozen=True)
    class ManagedModelEligibility:  # type: ignore[no-redef]
        eligible: bool = False
        reason: str = ""

    class ManagedRouteDenied(Exception):  # type: ignore[no-redef]
        def __init__(self, code: str, *, retryable: bool = False):
            super().__init__(code)
            self.code = code
            self.retryable = retryable

    def valid_gateway_service_id(value: object) -> bool:
        return isinstance(value, str) and bool(value.strip())


_LEDGER_FACTORY = "ee.usage.services.gateway_metered_ledger:GatewayMeteredLedger"
_ELIGIBILITY_TTL = 30.0
_CACHE_SIZE = 1024
_ROUTE_UNAVAILABLE = frozenset({404, 405, 501, 502, 503, 504})

logger = structlog.get_logger(__name__)


def _switch_on(value):
    """Unset or empty is on (every install, self-hosted included). An explicit
    1/true/yes/on is on; an explicit false/0/no/off, or an unrecognised value,
    withdraws routing."""
    if value is None or value is True:
        return True
    text = str(value).strip().lower()
    if text == "":
        return True
    return text in {"1", "true", "yes", "on"}


def _off_reason():
    """Why managed routing is off for this request, or None.

    The configuration reasons, then, on a self-hosted install only, the
    credential's bound organization: ``license_token_not_cached`` without a
    live cached activation token, ``credential_org_unbound`` for a token
    without a valid organization claim. Reads only the cached token.
    """
    return _config_off_reason() or _credential_off_reason()


def _config_off_reason():
    if not _switch_on(gateway._get_setting("FI_MANAGED_ROUTING_ENABLED")):
        return "disabled"
    if not all(
        isinstance(value, str) and value.strip()
        for value in (
            gateway._get_setting("AGENTCC_INTERNAL_SERVICE_URL"),
            gateway._get_setting("AGENTCC_INTERNAL_SERVICE_TOKEN"),
        )
    ):
        return "service_unconfigured"
    try:
        gateway.require_gateway_access()
    except Exception:  # noqa: BLE001 - startup/request access probe boundary
        return "gateway_unavailable"
    return None


_DRAIN_ACTIVITY = "drain_managed_settlements_activity"


def _drain_scheduled() -> bool:
    """Whether the settlement drain is among the registered schedules."""
    try:
        from tfc.temporal import schedules
    except Exception:  # noqa: BLE001 - optional Temporal schedule registry probe
        return False
    return any(
        getattr(schedule, "activity_name", None) == _DRAIN_ACTIVITY
        for schedule in schedules.ALL_SCHEDULES
    )


def register_managed_routing():
    """Return a value-free startup reason; install both ports or neither.

    Import the ledger only after the switch/access checks. F-1 can be loaded
    without the F-23 module, including during migrations and CE startup.
    The credential's bound organization is checked per request, never here:
    a cold token at startup turns each request off until a token is cached,
    not the whole process.
    """
    reason = _config_off_reason()
    if reason is not None:
        return reason
    if not _drain_scheduled():
        # The gateway bills each routed call; the drain is what settles it.
        return "settlement_drain_unscheduled"
    if not _MODEL_ROUTE_AVAILABLE:
        return "model_route_unavailable"
    module, _, name = _LEDGER_FACTORY.partition(":")
    try:
        factory = getattr(importlib.import_module(module), name)
        ledger = factory()
    except Exception:  # noqa: BLE001 - dynamic ledger factory startup boundary
        return "ledger_unavailable"

    try:
        from model_hub.services.credit_ledger_port import configure_credit_ledger
        from model_hub.services.model_route import set_managed_routing_port
    except ImportError:
        return "model_route_unavailable"

    port = CloudGatewayRouting()
    configure_credit_ledger(ledger)
    set_managed_routing_port(port)
    return "ready"


@dataclass(frozen=True, repr=False)
class CloudGatewayRoute:
    organization_id: str
    workspace_id: str
    model_name: str
    operation: str
    dispatch_id: str
    # Self-hosted: the credential's bound organization, the only one the
    # gateway bills. Hosted: None (the request's own organization).
    billed_organization_id: str | None


def _hosted() -> bool:
    """The explicit hosted marker, AGENTCC_DEPLOYMENT_PROFILE=hosted.

    Not ``_deployment_mode() == "cloud"``: every compose install carries the
    gateway key that classifies as cloud, so a self-hosted install would
    count as hosted. A malformed profile is not hosted (agentcc.hosted refuses
    it at startup, with its own message)."""
    from django.core.exceptions import ImproperlyConfigured

    try:
        from agentcc.hosted import deployment_profile
    except ImportError:
        return os.getenv("AGENTCC_DEPLOYMENT_PROFILE", "").strip().lower() == "hosted"

    try:
        return bool(deployment_profile() == "hosted")
    except ImproperlyConfigured:
        return False


_note_lock = threading.Lock()
_noted_reasons: set[str] = set()

_TOKEN_NOT_CACHED = "license_token_not_cached"
_ORG_UNBOUND = "credential_org_unbound"


def _bound_organization():
    """(the credential's bound organization, None) or (None, off reason).

    The bound organization is the activation's organization claim. Reads only
    the cached token: never activates or sends. A failed read is logged at
    debug with the exception class only, and counts as no cached token.
    """
    try:
        from ee.licensing import activation_client

        token = activation_client.cached_service_token()
    except Exception as exc:  # noqa: BLE001 - cached license token read boundary
        logger.debug(
            "managed_routing_license_read_failed", error_type=type(exc).__name__
        )
        return None, _TOKEN_NOT_CACHED
    if token is None:
        return None, _TOKEN_NOT_CACHED
    value = getattr(token, "organization_id", None)
    if valid_gateway_service_id(value):
        return value, None
    return None, _ORG_UNBOUND


def _note_off(reason):
    with _note_lock:
        if reason in _noted_reasons:
            return
        _noted_reasons.add(reason)
    logger.info("managed_routing_off", reason=reason)


def _credential_off_reason():
    """Hosted: None, and the license is never read. Self-hosted: None with a
    bound organization, else its off reason (noted once per process)."""
    if _hosted():
        return None
    _, reason = _bound_organization()
    if reason is not None:
        _note_off(reason)
    return reason


def _billed_organization():
    """The organization the gateway bills, or a refusal; never the request's
    organization on a self-hosted install.

    Hosted: None (the request's own organization is billed). Self-hosted: the
    credential's bound organization, re-read here so a token that went cold
    after the off check refuses instead of falling back.
    """
    if _hosted():
        return None
    bound, reason = _bound_organization()
    if bound is None:
        _note_off(reason)
        raise ManagedRouteDenied("MANAGED_ROUTE_UNAVAILABLE")
    return bound


def _unavailable():
    return ManagedRouteDenied("MANAGED_ROUTE_UNAVAILABLE", retryable=True)


def _require_identity(organization_id, workspace_id):
    if not all(
        isinstance(value, str)
        and value
        and value == value.strip()
        and "\r" not in value
        and "\n" not in value
        for value in (organization_id, workspace_id)
    ):
        raise ManagedRouteDenied("MANAGED_ROUTE_SCOPE_INVALID")


class CloudGatewayRouting(GatewayClientRouting):
    """Service-credential transport with org-level, short-lived eligibility."""

    def __init__(self):
        self._lock = threading.Lock()
        self._eligible = OrderedDict()
        self._clients = {}

    def before_send(self):
        if _off_reason() is not None:
            raise ManagedRouteDenied("MANAGED_ROUTE_UNAVAILABLE")

    def systemone_endpoint(self) -> tuple[str, str]:
        """(URL, Bearer token) for internal-service /v1/systemone managed calls."""
        self.before_send()
        url = gateway._get_setting("AGENTCC_INTERNAL_SERVICE_URL").rstrip("/")
        token = gateway._get_setting("AGENTCC_INTERNAL_SERVICE_TOKEN")
        return f"{url}/v1/systemone", token

    def client(self, *, is_async):
        self.before_send()
        from openai import (
            AsyncOpenAI,
            DefaultAsyncHttpxClient,
            DefaultHttpxClient,
            OpenAI,
        )

        url = gateway._get_setting("AGENTCC_INTERNAL_SERVICE_URL").rstrip("/")
        token = gateway._get_setting("AGENTCC_INTERNAL_SERVICE_TOKEN")
        config = (url, token)
        with self._lock:
            cached = self._clients.get(is_async)
            if cached is not None and cached[0] == config:
                return cached[1]
            client: Any
            if is_async:
                client = AsyncOpenAI(
                    base_url=f"{url}/v1",
                    api_key=token,
                    timeout=300.0,
                    max_retries=0,
                    # Never forward the internal credential through a redirect.
                    http_client=DefaultAsyncHttpxClient(follow_redirects=False),
                )
            else:
                client = OpenAI(
                    base_url=f"{url}/v1",
                    api_key=token,
                    timeout=300.0,
                    max_retries=0,
                    # Never forward the internal credential through a redirect.
                    http_client=DefaultHttpxClient(follow_redirects=False),
                )
            self._clients[is_async] = (config, client)
            return client

    def authorize(
        self, *, organization_id, workspace_id, model_name, operation, request_id
    ):
        self.before_send()
        _require_identity(organization_id, workspace_id)
        if not isinstance(request_id, str) or not request_id:
            raise ManagedRouteDenied("MANAGED_ROUTE_SCOPE_INVALID")
        # ManagedCall.request_id is UUID5(logical call, dispatch id). Its ledger
        # idempotency key is dsx:<request_id>, not the caller's logical identity.
        return CloudGatewayRoute(
            organization_id,
            workspace_id,
            model_name,
            operation,
            f"dsx:{request_id}",
            _billed_organization(),
        )

    def release(self, gateway_route):
        # Nothing is admitted at the gateway until the actual completion send.
        return None

    def request_headers(self, gateway_route):
        return {
            "x-agentcc-billing-mode": "managed",
            "Idempotency-Key": gateway_route.dispatch_id,
        }

    def billed_organization_id(self, gateway_route):
        return gateway_route.billed_organization_id

    def eligible_models(self, *, organization_id, workspace_id, model_names):
        self.before_send()
        _require_identity(organization_id, workspace_id)
        models = tuple(model_names)
        if not models or not all(isinstance(m, str) and m for m in models):
            raise _unavailable()
        requested = frozenset(models)
        billed = _billed_organization() or organization_id
        key = (billed, requested)
        now = time.monotonic()
        with self._lock:
            cached = self._eligible.get(key)
            if cached is not None and cached[0] > now:
                self._eligible.move_to_end(key)
                return cached[1]
            self._eligible.pop(key, None)
        url = gateway._get_setting("AGENTCC_INTERNAL_SERVICE_URL").rstrip("/")
        url += f"/-/orgs/{quote(billed, safe='')}"
        headers = {
            "Authorization": f"Bearer {gateway._get_setting('AGENTCC_INTERNAL_SERVICE_TOKEN')}",
            "X-Org-Id": billed,
            "X-Workspace-Id": workspace_id,
            "x-agentcc-billing-mode": "managed",
        }
        # The gateway limit is per HTTP request, not per catalog. Publish/cache
        # only the combined, validated result; one failed batch fails the read.
        ordered = sorted(requested)
        accepted = set()
        refused = {}
        for start in range(0, len(ordered), 100):
            self.before_send()
            batch = ordered[start : start + 100]
            batch_set = frozenset(batch)
            try:
                response = httpx.post(
                    f"{url}/managed/eligibility",
                    headers=headers,
                    json={"workspace_id": workspace_id, "models": batch},
                    timeout=10.0,
                    follow_redirects=False,
                )
            except httpx.TransportError:
                response = None
            if response is None or response.status_code in _ROUTE_UNAVAILABLE:
                accepted.update(self._catalog_eligible(url, headers, batch_set))
            elif response.status_code == 200:
                result = self._read_eligibility(
                    response, billed, workspace_id, batch_set
                )
                accepted.update(result)
                refused.update(result.refused)
            else:
                # An explicit refusal is not evidence that the route is missing.
                raise _unavailable()
        eligible = ManagedModelEligibility(accepted, refused=refused)
        with self._lock:
            # Start TTL before the request, so slow HTTP cannot extend it.
            self._eligible[key] = (now + _ELIGIBILITY_TTL, eligible)
            self._eligible.move_to_end(key)
            while len(self._eligible) > _CACHE_SIZE:
                self._eligible.popitem(last=False)
        return eligible

    @staticmethod
    def _read_eligibility(response, organization_id, workspace_id, requested):
        try:
            body = response.json()
            if not isinstance(body, dict) or body.get("org_id") != organization_id:
                raise ValueError
            if "workspace_id" in body and body["workspace_id"] != workspace_id:
                raise ValueError
            eligible, refused = body.get("eligible"), body.get("refused")
            if not isinstance(eligible, list) or not isinstance(refused, dict):
                raise ValueError
            if not all(isinstance(m, str) for m in eligible):
                raise ValueError
            if not all(
                isinstance(m, str) and isinstance(code, str) and code
                for m, code in refused.items()
            ):
                raise ValueError
            accepted = frozenset(eligible)
            if len(accepted) != len(eligible) or accepted.intersection(refused):
                raise ValueError
            if accepted.union(refused) != requested:
                raise ValueError
            return ManagedModelEligibility(accepted, refused=refused)
        except (ValueError, TypeError):
            pass
        raise _unavailable()

    def _catalog_eligible(self, url, headers, requested):
        self.before_send()
        try:
            response = httpx.get(
                f"{url}/catalog/access",
                headers=headers,
                timeout=10.0,
                follow_redirects=False,
            )
            if response.status_code != 200:
                raise ValueError
            body = response.json()
            rows = body.get("data") if isinstance(body, dict) else None
            if not isinstance(rows, list):
                raise ValueError
            managed = {}
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError
                name, allowed = row.get("id"), row.get("managed")
                if (
                    not isinstance(name, str)
                    or not name
                    or type(allowed) is not bool
                    or name in managed
                ):
                    raise ValueError
                managed[name] = allowed
            return frozenset(m for m in requested if managed.get(m) is True)
        except (httpx.TransportError, ValueError, TypeError):
            pass
        raise _unavailable()
