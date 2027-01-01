"""Per-run model credentials for the agent reading and scenario-writer sandboxes.

These sandboxes run next to a customer's source, so they never hold the shared
platform gateway key. Each run gets its own token for the platform's model endpoint
(``simulate.views.reading_model``), which keeps the shared gateway key on the server
and checks every call against the token: its organization, its model allow-list, its
spend cap and its expiry. A reading's launch may also place a temporary, scoped
gateway key in ``simulator-secrets.json``; both credentials are revoked when the run
ends.

The token, what it has spent and its calls in flight live in the shared cache. Spend is
held per call in integer micro-USD with ``cache.incr``, so concurrent calls on several
web workers cannot overrun the cap by more than the calls already in flight.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any

import structlog
from django.conf import settings
from django.core.cache import cache

from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_ingress import public_base_url

logger = structlog.get_logger(__name__)

# The ``fagi_ep_`` prefix is matched by hosted_harness_diagnostics' redaction, so a bare
# echo of the token is scrubbed from diagnostics even without the exact value.
TOKEN_PREFIX = "fagi_ep_rd_"
ENDPOINT_PATH = "/simulate/api/agent-reading-model"
# The names a reading or authoring sandbox reads its model gateway from.
GATEWAY_URL_NAMES = ("ALK_CLAUDE_GATEWAY_URL", "AGENTCC_BASE_URL")
GATEWAY_KEY_NAMES = ("ALK_CLAUDE_GATEWAY_API_KEY", "AGENTCC_API_KEY")
# A token lasts the run's deadline plus this grace, and never longer than the maximum.
EXPIRY_GRACE_SECONDS = 15 * 60
MAX_LIFETIME_SECONDS = 2 * 60 * 60
_MICRO = Decimal(1_000_000)
# A stop for a runaway sandbox, not a price for a run: a large repository or suite
# finishes well below it.
_DEFAULT_SPEND_CAP_USD = "1000.00"
# A run that passes this is logged once, and goes on.
_HIGH_SPEND_MICRO = 5_000_000
_IN_FLIGHT = 8
_CACHE_SLACK_SECONDS = 60
_RUN_TOKEN_CACHE_PREFIX = "simulate:reading_model_run_token:"
_ACTIVE_RUN_TOKENS_LOCK = threading.Lock()
_ACTIVE_RUN_TOKENS: dict[str, str] = {}


def _setting(name: str, default: Any) -> Any:
    value = getattr(settings, name, None)
    if value is None:
        value = os.environ.get(name)
    return default if value is None or value == "" else value


def usd_to_micro(value: Any) -> int | None:
    """Whole micro-USD, rounded up; None when ``value`` is not a non-negative amount."""
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return int((amount * _MICRO).to_integral_value(rounding=ROUND_CEILING))


def _configured_micro(name: str, default: str) -> int:
    micro = usd_to_micro(_setting(name, default))
    if micro is None:
        raise _unavailable(f"{name} is not a valid USD amount")
    return micro


def spend_cap_micro() -> int:
    return _configured_micro(
        "AGENT_READING_SANDBOX_SPEND_CAP_USD", _DEFAULT_SPEND_CAP_USD
    )


def call_hold_micro() -> int:
    return _configured_micro("AGENT_READING_SANDBOX_CALL_HOLD_USD", "0.05")


def max_calls_in_flight() -> int:
    # A reading runs up to four readers beside its main session; a scenario writer runs
    # one session at a time. The limit bounds how far calls in flight can pass the cap.
    try:
        return max(
            1, int(_setting("AGENT_READING_SANDBOX_MAX_CALLS_IN_FLIGHT", _IN_FLIGHT))
        )
    except (TypeError, ValueError):
        return _IN_FLIGHT


def _unavailable(message: str) -> HostedHarnessError:
    return HostedHarnessError(
        "reading_model_credential_unavailable",
        f"The run's model credential could not be issued: {message}.",
        status_code=503,
        retryable=True,
    )


def _store_unavailable() -> HostedHarnessError:
    return HostedHarnessError(
        "reading_model_store_unavailable",
        "the run's model credential could not be checked; try again",
        status_code=503,
        retryable=True,
    )


def _refused(code: str, message: str) -> HostedHarnessError:
    return HostedHarnessError(code, message, status_code=401)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _record_key(digest: str) -> str:
    return f"agent-reading-model:{digest}"


def _spent_key(digest: str) -> str:
    return f"agent-reading-model:{digest}:spent"


def _in_flight_key(digest: str) -> str:
    return f"agent-reading-model:{digest}:in-flight"


def _high_spend_logged_key(digest: str) -> str:
    return f"agent-reading-model:{digest}:high-spend-logged"


def _direct_route_key(digest: str) -> str:
    return f"agent-reading-model:{digest}:direct-route"


def _direct_route_fallback_logged_key(digest: str) -> str:
    return f"agent-reading-model:{digest}:direct-route-logged"


@dataclass(frozen=True)
class Grant:
    """What one token may do."""

    digest: str
    organization_id: str
    models: tuple[str, ...]
    cap_micro: int
    expires_at: float
    label: str


@dataclass(frozen=True)
class Reservation:
    """One call's slot and the spend held for it until the call is settled."""

    grant: Grant
    hold_micro: int


def mint(
    *,
    organization_id: Any,
    models: Iterable[str],
    run_seconds: int,
    label: str,
) -> tuple[str, float]:
    """A new token bound to ``organization_id``, the ``models`` it may call and the spend
    cap, valid for the run plus the grace. Raises instead of returning a weaker credential."""
    if not organization_id:
        raise _unavailable("the run has no organization")
    allowed = tuple(
        sorted(
            {val for raw in models if (val := str(raw or "").strip()) and val != "*"}
        )
    )
    if not allowed:
        raise _unavailable("no harness model is configured")
    cap = spend_cap_micro()
    lifetime = min(
        max(0, int(run_seconds)) + EXPIRY_GRACE_SECONDS, MAX_LIFETIME_SECONDS
    )
    expires_at = time.time() + lifetime
    token = f"{TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    digest = _digest(token)
    record = {
        "organization_id": str(organization_id),
        "models": list(allowed),
        "cap_micro": cap,
        "expires_at": expires_at,
        "label": str(label)[:200],
    }
    timeout = lifetime + _CACHE_SLACK_SECONDS
    try:
        cache.set(_spent_key(digest), 0, timeout)
        cache.set(_in_flight_key(digest), 0, timeout)
        cache.set(_record_key(digest), record, timeout)
        stored = cache.get(_record_key(digest))
    except Exception as exc:  # noqa: BLE001 - any store failure refuses the run
        logger.warning("reading_model_credential_store_failed", label=label)
        raise _unavailable("the credential store is unavailable") from exc
    if stored != record:
        raise _unavailable("the credential store did not keep it")
    logger.info(
        "reading_model_credential_issued",
        label=label,
        organization_id=str(organization_id),
        models=list(allowed),
        cap_micro=cap,
        lifetime_seconds=lifetime,
    )
    return token, expires_at


def mark_direct_route(token: str, *, expires_at: float | None = None) -> bool:
    """Record beside ``token`` that its launch started with a temporary gateway key.

    TTL matches the token's remaining lifetime so the mark expires with the token.
    """
    if not token or not token.startswith(TOKEN_PREFIX):
        return False
    digest = _digest(token)
    try:
        resolved_expiry = expires_at
        if resolved_expiry is None:
            record = cache.get(_record_key(digest))
            if not isinstance(record, dict) or "expires_at" not in record:
                return False
            resolved_expiry = float(record["expires_at"])
        remaining = resolved_expiry - time.time()
        if remaining <= 0:
            return False
        timeout = max(1, int(math.ceil(remaining)))
        cache.set(_direct_route_key(digest), 1, timeout)
    except Exception:  # noqa: BLE001 - best-effort observability mark
        logger.warning("reading_model_direct_route_mark_failed", exc_info=True)
        return False
    return True


def claim_direct_route_backend_log(grant: Grant) -> bool:
    """Atomically claim the one-shot backend-route log for a direct-marked token."""
    try:
        if not cache.get(_direct_route_key(grant.digest)):
            return False
        remaining = grant.expires_at - time.time()
        if remaining <= 0:
            return False
        timeout = max(1, int(math.ceil(remaining)))
        return bool(
            cache.add(_direct_route_fallback_logged_key(grant.digest), 1, timeout)
        )
    except Exception:  # noqa: BLE001 - observability never blocks a model call
        logger.warning("reading_model_direct_route_log_claim_failed", exc_info=True)
        return False


def revoke(token: str) -> None:
    """End the token now; calls on it are refused from here on."""
    digest = _digest(token)
    try:
        cache.delete_many(
            [
                _record_key(digest),
                _spent_key(digest),
                _in_flight_key(digest),
                _direct_route_key(digest),
                _direct_route_fallback_logged_key(digest),
            ]
        )
    except Exception:  # noqa: BLE001 - it still expires on its own
        logger.warning("reading_model_credential_revoke_failed", exc_info=True)


def authorize(token: str) -> Grant:
    """The grant of a live token; a 401 for an unknown, revoked or expired one."""
    if not token.startswith(TOKEN_PREFIX):
        raise _refused("authentication_invalid", "the run's model token is invalid")
    digest = _digest(token)
    try:
        record = cache.get(_record_key(digest))
    except Exception as exc:  # noqa: BLE001
        raise _store_unavailable() from exc
    if not isinstance(record, dict):
        raise _refused(
            "authentication_invalid", "the run's model token is invalid or revoked"
        )
    if time.time() >= float(record["expires_at"]):
        raise _refused("authentication_expired", "the run's model token has expired")
    return Grant(
        digest=digest,
        organization_id=str(record["organization_id"]),
        models=tuple(record["models"]),
        cap_micro=int(record["cap_micro"]),
        expires_at=float(record["expires_at"]),
        label=str(record.get("label") or ""),
    )


def checked_body(grant: Grant, body: bytes) -> tuple[bytes, str]:
    """The request body to forward and its model, when the token may call that model.

    The body is re-serialised from what was checked, so a duplicate ``model`` key cannot
    reach the gateway. A key that only differs in case from ``model`` is refused: the
    gateway's JSON decoder matches field names case-insensitively, and could take it."""
    try:
        request = json.loads(body)
    except ValueError as exc:
        raise HostedHarnessError(
            "reading_model_request_invalid", "the request is not JSON", status_code=400
        ) from exc
    if not isinstance(request, dict):
        raise HostedHarnessError(
            "reading_model_request_invalid",
            "the request is not a JSON object",
            status_code=400,
        )
    if any(key != "model" and str(key).casefold() == "model" for key in request):
        raise HostedHarnessError(
            "reading_model_request_invalid",
            "the request names its model more than once",
            status_code=400,
        )
    model = request.get("model")
    if not isinstance(model, str) or model not in grant.models:
        raise HostedHarnessError(
            "reading_model_not_allowed",
            f"this run may not call {model!r}",
            status_code=403,
        )
    return json.dumps(request).encode("utf-8"), model


def _decrement(key: str, delta: int) -> None:
    try:
        cache.decr(key, delta)
    except Exception:  # noqa: BLE001 - a missing key means the token was revoked
        logger.warning("reading_model_counter_release_failed", exc_info=True)


def reserve(grant: Grant) -> Reservation:
    """Take a call slot and hold spend for one call, or refuse: 429 with too many calls in
    flight, 402 once the cap would be passed, 401 once the token is revoked."""
    hold = call_hold_micro()
    in_flight_key = _in_flight_key(grant.digest)
    spent_key = _spent_key(grant.digest)
    try:
        in_flight = cache.incr(in_flight_key)
    except ValueError as exc:
        raise _refused(
            "authentication_invalid", "the run's model token was revoked"
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise _store_unavailable() from exc
    if in_flight > max_calls_in_flight():
        _decrement(in_flight_key, 1)
        raise HostedHarnessError(
            "reading_model_busy",
            "too many model calls are in flight for this run; try again",
            status_code=429,
            retryable=True,
        )
    try:
        spent = cache.incr(spent_key, hold)
    except ValueError as exc:
        _decrement(in_flight_key, 1)
        raise _refused(
            "authentication_invalid", "the run's model token was revoked"
        ) from exc
    except Exception as exc:  # noqa: BLE001
        _decrement(in_flight_key, 1)
        raise _store_unavailable() from exc
    if spent > grant.cap_micro:
        _decrement(spent_key, hold)
        _decrement(in_flight_key, 1)
        logger.warning(
            "reading_model_spend_cap_reached",
            label=grant.label,
            organization_id=grant.organization_id,
            cap_micro=grant.cap_micro,
        )
        raise HostedHarnessError(
            "reading_model_spend_cap_reached",
            "this run has used its model spend",
            status_code=402,
        )
    if spent > _HIGH_SPEND_MICRO:
        _log_high_spend(grant)
    return Reservation(grant=grant, hold_micro=hold)


def _log_high_spend(grant: Grant) -> None:
    """Log once per run that its model spend is high. Never raises."""
    try:
        first = cache.add(
            _high_spend_logged_key(grant.digest),
            True,
            MAX_LIFETIME_SECONDS + _CACHE_SLACK_SECONDS,
        )
    except Exception:  # noqa: BLE001 - a notice never stops a call
        return
    if first:
        logger.warning(
            "reading_model_spend_high",
            label=grant.label,
            organization_id=grant.organization_id,
            cap_micro=grant.cap_micro,
        )


def charge_for(status_code: int, cost_micro: int | None, hold_micro: int) -> int:
    """What a finished call counts against the cap: its reported cost; else its hold when
    it succeeded (an unpriced or cut-off reply still cost something), else nothing."""
    if cost_micro:
        return cost_micro
    return hold_micro if 200 <= status_code < 300 else 0


def settle(reservation: Reservation, charge_micro: int) -> None:
    """Replace the call's hold with what it cost and free its slot. Never raises."""
    digest = reservation.grant.digest
    delta = int(charge_micro) - reservation.hold_micro
    try:
        if delta:
            cache.incr(_spent_key(digest), delta)
    except Exception:  # noqa: BLE001 - the token was revoked or the store is down
        logger.warning("reading_model_settle_failed", exc_info=True)
    finally:
        _decrement(_in_flight_key(digest), 1)


def stream_cost(tail: bytes) -> int | None:
    """The cost the gateway put on a stream's last event (``agentcc_metadata.cost``,
    sent when ``x-agentcc-include-metadata`` asks for it), from the stream's tail."""
    cost = None
    for line in tail.split(b"\n"):
        line = line.strip()
        if not line.startswith(b"data:") or b"agentcc_metadata" not in line:
            continue
        try:
            event = json.loads(line[len(b"data:") :])
        except ValueError:
            continue
        meta = event.get("agentcc_metadata") if isinstance(event, dict) else None
        if isinstance(meta, dict) and "cost" in meta:
            cost = usd_to_micro(meta["cost"])
    return cost


def endpoint_base_url() -> str:
    """Where a sandbox reaches the model endpoint; 503 without a public HTTPS base URL."""
    return f"{public_base_url(error_status=503)}{ENDPOINT_PATH}"


def remember_run_token(run_id: str, token: str, ttl_seconds: int) -> None:
    """Track the per-run reading-model token so cleanup can revoke it by run_id."""
    run_key = str(run_id)
    with _ACTIVE_RUN_TOKENS_LOCK:
        _ACTIVE_RUN_TOKENS[run_key] = token
    timeout = (
        min(max(0, int(ttl_seconds)) + EXPIRY_GRACE_SECONDS, MAX_LIFETIME_SECONDS)
        + _CACHE_SLACK_SECONDS
    )
    try:
        cache.set(f"{_RUN_TOKEN_CACHE_PREFIX}{run_key}", token, timeout=timeout)
    except Exception:  # noqa: BLE001 - token still expires on its own
        logger.debug("reading_model_run_token_cache_store_failed", run_id=run_key)


def _peek_run_token(run_key: str) -> str | None:
    with _ACTIVE_RUN_TOKENS_LOCK:
        token = _ACTIVE_RUN_TOKENS.get(run_key)
    if token:
        return token
    try:
        cached = cache.get(f"{_RUN_TOKEN_CACHE_PREFIX}{run_key}")
    except Exception:  # noqa: BLE001
        logger.debug("reading_model_run_token_cache_read_failed", run_id=run_key)
        return None
    if isinstance(cached, str) and cached.strip():
        return cached.strip()
    return None


def revoke_run_token(
    run_id: str,
    *,
    expected_token: str | None = None,
    has_other_live_lease: Callable[[], bool] | None = None,
) -> bool:
    """Revoke the tracked reading-model token for ``run_id`` (best-effort, idempotent)."""
    run_key = str(run_id)
    if expected_token is None and has_other_live_lease is not None:
        captured = _peek_run_token(run_key)
        if not captured or has_other_live_lease():
            return False
        expected_token = captured
    cache_key = f"{_RUN_TOKEN_CACHE_PREFIX}{run_key}"
    token: str | None = None
    with _ACTIVE_RUN_TOKENS_LOCK:
        if expected_token is not None:
            if _ACTIVE_RUN_TOKENS.get(run_key) == expected_token:
                _ACTIVE_RUN_TOKENS.pop(run_key, None)
            token = expected_token
        else:
            token = _ACTIVE_RUN_TOKENS.pop(run_key, None)
    if expected_token is not None:
        try:
            cached = cache.get(cache_key)
            if isinstance(cached, str) and cached == expected_token:
                cache.delete(cache_key)
        except Exception:  # noqa: BLE001
            logger.debug("reading_model_run_token_cache_delete_failed", run_id=run_key)
    else:
        if token is None:
            try:
                cached = cache.get(cache_key)
                if isinstance(cached, str) and cached.strip():
                    token = cached.strip()
            except Exception:  # noqa: BLE001
                logger.debug(
                    "reading_model_run_token_cache_read_failed", run_id=run_key
                )
        try:
            cache.delete(cache_key)
        except Exception:  # noqa: BLE001
            logger.debug("reading_model_run_token_cache_delete_failed", run_id=run_key)
    if not token:
        return False
    revoke(token)
    return True


def sandbox_model_material(
    material: Mapping[str, str],
    *,
    organization_id: Any,
    run_seconds: int,
    label: str,
    models: Iterable[str] | None = None,
    base_url: str | None = None,
) -> tuple[dict[str, str], str]:
    """``material`` with its gateway URL and key replaced by the model endpoint and a new
    token for this run, and the token (to revoke when the run ends)."""
    explicit_base = str(base_url or "").strip()
    if explicit_base.lower().startswith("https://"):
        resolved_base = f"{explicit_base.rstrip('/')}{ENDPOINT_PATH}"
    else:
        resolved_base = endpoint_base_url()
    allowed_models = (
        tuple(models)
        if models is not None
        else (str(material.get("ALK_HARNESS_MODEL") or ""),)
    )
    token, _expires_at = mint(
        organization_id=organization_id,
        models=allowed_models,
        run_seconds=run_seconds,
        label=label,
    )
    replaced = dict(material)
    for name in GATEWAY_URL_NAMES:
        replaced[name] = resolved_base
    for name in GATEWAY_KEY_NAMES:
        replaced[name] = token
    return replaced, token
