"""Authoring accounting keyed by identities issued outside the sandbox.

The gateway's authenticated request identity, resolved model, and provider token
counts are authoritative. Guest ledgers remain diagnostics for legacy attempts.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import shlex
import time
from datetime import timedelta
from uuid import UUID, uuid5

import httpx
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from agentcc.services.auth_bridge import (
    KEY_NOT_HELD_TOMBSTONED,
    REVOCATION_NOT_BROADCAST,
)
from agentcc.services.credential_manager import decrypt_token, encrypt_token
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from simulate.models import HarnessAuthoringKey, HarnessAuthoringRequest
from simulate.services.hosted_harness import HostedHarnessError
from tfc.ee_gating import is_oss

logger = logging.getLogger(__name__)
KEY_PREFIX = "harness_authoring_"

# How a gateway answers an import when it cannot meter authoring at all: it has no
# authenticated log delivery, or it predates the key_type field and refuses the body.
_METER_UNSUPPORTED_CODES = frozenset({"authoring_meter_unavailable", "invalid_json"})
_INSTALL_RETRY_DELAYS_SECONDS = (0.5, 1.0, 2.0, 4.0)
# Each admin call opens its own connection, which may reach any gateway replica: this
# many imports usually reach each of two or three. Any other gets the key when it next
# pulls its key list.
_INSTALL_IMPORTS = 12


def key_id(key):
    return KEY_PREFIX + str(key.id)


def key_payload(key):
    return {
        "id": key_id(key),
        "name": "Hosted authoring",
        "owner": "harness",
        "key_hash": key.key_hash,
        "key_type": "internal",
        "key_prefix": "",
        "providers": [],
        "models": key.allowed_models,
        "metadata": {"access_groups": "internal"},
        "metadata_enforcement": "off",
        "expires_at": key.expires_at.isoformat(),
    }


def loadable_keys():
    return [
        key_payload(key)
        for key in HarnessAuthoringKey.no_workspace_objects.filter(
            revoked_at__isnull=True, expires_at__gt=timezone.now(), deleted=False
        )
    ]


def scope_is_metered(scope):
    """Whether the gateway meters the execution with this exact scope."""
    return HarnessAuthoringKey.no_workspace_objects.filter(scope=scope).exists()


# The ALK function that keeps the scoped key inside authoring processes; a runtime
# without it would hand the key to the run phase's customer and judge.
_ALK_AUTHORING_SCOPE = "authoring_api_key"


def authoring_preflight(values):
    """Refuse a runtime that cannot keep the scoped key to authoring processes."""
    if not values.get("ALK_AUTHORING_GATEWAY_API_KEY"):
        return ""
    code = (
        "from fi import agentcc; import sys; "
        f"callable(getattr(agentcc, {_ALK_AUTHORING_SCOPE!r}, None)) or "
        "sys.exit('Update the ALK runtime to support scoped authoring usage.')"
    )
    return "python -c " + shlex.quote(code) + " && "


def _import_on_replicas(client, key):
    """Import the key often enough to likely reach each of a few gateway replicas.

    A replica holds an imported key alone until the others pull it, and answers 401 to
    a sandbox whose calls reach it before then. A repeated import changes nothing.
    """
    payload = [key_payload(key)]
    client.import_keys(payload)
    for _ in range(_INSTALL_IMPORTS - 1):
        try:
            client.import_keys(payload)
        except (GatewayClientError, httpx.HTTPError) as exc:
            # A replica already took the key, so only one that cannot meter counts.
            if getattr(exc, "error_code", None) in _METER_UNSUPPORTED_CODES:
                raise
            return


def _install(client, key):
    """Import the key and return it as a gateway replica serves it.

    The check may still reach a replica without it: import again and check again.
    """
    for delay in _INSTALL_RETRY_DELAYS_SECONDS:
        _import_on_replicas(client, key)
        try:
            return client.get_key(key_id(key))
        except GatewayClientError as exc:
            if exc.status_code != 404:
                raise
        time.sleep(delay)
    _import_on_replicas(client, key)
    return client.get_key(key_id(key))


def bind_authoring_key(job, values, *, attempt=None, lease=None):
    """Give this execution an expiring key; fail launch if it cannot be installed.

    A gateway that cannot meter authoring at all gets none: the execution then has no
    key row, so its own ledger bills it, as before metering.

    No network call is made inside the DB lock. The persisted hash makes retries
    and gateway startup sync use the same identity without exporting its secret.
    """
    if not getattr(settings, "CLOUD_DEPLOYMENT", ""):
        return
    billable = True
    if lease is not None:
        from simulate.services.harness_versioning.rebuild import nudge_composition

        scope = f"lease:{lease.id}:{lease.fence_hash}"
        # Rebuild nudges have always been unbilled. Their lease is expired both
        # before and after the turn, so the exemption cannot reach later chat.
        billable = nudge_composition(job, lease.conversation) is None
        if attempt is not None and not scope_is_metered(f"attempt:{attempt.id}"):
            # A chat in the sandbox of an attempt launched before metering journals to
            # that attempt's builder ledger, which still bills it at the seal. Metering
            # it here as well would charge those turns twice.
            billable = False
    elif attempt is not None:
        scope = f"attempt:{attempt.id}"
    else:
        raise HostedHarnessError(
            "authoring_meter_scope_missing", "Authoring needs an execution identity."
        )
    models = {str(values.get("ALK_HARNESS_MODEL") or "").strip()} - {""}
    models |= {f"vertex_ai/{model}" for model in models if model.startswith("gemini-")}
    if not models:
        raise HostedHarnessError(
            "authoring_meter_model_missing", "Authoring needs a configured model."
        )
    raw = "sk-harness-" + secrets.token_urlsafe(32)
    with transaction.atomic():
        key, created = HarnessAuthoringKey.no_workspace_objects.get_or_create(
            scope=scope,
            defaults={
                "job": job,
                "attempt": attempt,
                "key_hash": hashlib.sha256(raw.encode()).hexdigest(),
                "encrypted_key": encrypt_token(raw),
                "allowed_models": sorted(models),
                "billable": billable,
                "expires_at": timezone.now() + timedelta(hours=24),
            },
        )
    if key.revoked_at or key.expires_at <= timezone.now():
        raise HostedHarnessError(
            "authoring_meter_expired", "Start a new authoring execution."
        )
    try:
        installed = _install(get_gateway_client(), key)
        if (
            installed.get("key_type") != "internal"
            or installed.get("status") != "active"
        ):
            raise ValueError("authoring key not installed")
    except (GatewayClientError, httpx.HTTPError, ValueError) as exc:
        code = getattr(exc, "error_code", None)
        # A key an earlier bind installed may already have metered calls, so only a
        # key this call made is dropped.
        if created and code in _METER_UNSUPPORTED_CODES:
            HarnessAuthoringKey.no_workspace_objects.filter(id=key.id).delete()
            logger.warning("authoring_meter_unsupported scope=%s code=%s", scope, code)
            return
        # Admin errors may include request/response bodies. Never expose them.
        logger.error(
            "authoring_meter_install_failed key=%s error=%s", key.id, type(exc).__name__
        )
        raise HostedHarnessError(
            "authoring_meter_unavailable",
            "The authoring usage meter is unavailable.",
            retryable=True,
        ) from None
    key.refresh_from_db(fields=["revoked_at", "expires_at"])
    if key.revoked_at or key.expires_at <= timezone.now():
        _revoke(key)
        raise HostedHarnessError(
            "authoring_meter_expired", "Start a new authoring execution."
        )
    # Only the authoring identity changes. AGENTCC_API_KEY and
    # ALK_CLAUDE_GATEWAY_API_KEY stay the simulator key: the run phase's customer and
    # judge use them, and their tokens are billed as text usage, not authoring. ALK
    # uses this key only in a process that keeps an authoring spend ledger.
    values["ALK_AUTHORING_GATEWAY_API_KEY"] = decrypt_token(key.encrypted_key)


def ingest_authoring_logs(logs):
    """Split trusted gateway authoring records from ordinary customer gateway logs."""
    ordinary, handled = [], 0
    for entry in logs:
        identity = entry.get("auth_key_id", "") if isinstance(entry, dict) else ""
        if not isinstance(identity, str) or not identity.startswith(KEY_PREFIX):
            ordinary.append(entry)
            continue
        try:
            identifier = UUID(identity.removeprefix(KEY_PREFIX))
        except ValueError:
            # Refuse, so the gateway keeps the evidence instead of deleting it on a 200.
            logger.error("authoring_meter_malformed_key")
            raise ValueError("authoring execution identity is malformed") from None
        key = (
            HarnessAuthoringKey.no_workspace_objects.select_related("job")
            .filter(id=identifier)
            .first()
        )
        if key is None:
            logger.error("authoring_meter_unknown_key key=%s", identifier)
            raise ValueError("authoring execution identity is unavailable")
        # Revoked/expired keys still accept late evidence from requests admitted
        # while active. The guest cannot call the authenticated webhook.
        _record_request(key, entry)
        handled += 1
    return ordinary, handled


def _record_request(key, entry):
    request_id = entry.get("request_id")
    model = entry.get("resolved_model") or entry.get("model")
    counts = {
        name: entry.get(field, 0)
        for name, field in (
            ("tokens_in", "prompt_tokens"),
            ("tokens_out", "completion_tokens"),
            ("tokens_cached", "cached_prompt_tokens"),
        )
    }
    if not isinstance(request_id, str) or not request_id or len(request_id) > 255:
        raise ValueError("gateway authoring request needs a stable request ID")
    if not isinstance(model, str) or not model or len(model) > 255:
        raise ValueError("gateway authoring request needs a resolved model")
    if any(type(n) is not int or n < 0 or n > 2**63 - 1 for n in counts.values()):
        raise ValueError("gateway authoring token counts are invalid")
    stamp = entry.get("timestamp")
    observed_at = parse_datetime(stamp) if isinstance(stamp, str) else None
    if observed_at is None or timezone.is_naive(observed_at):
        raise ValueError("gateway authoring timestamp is invalid")
    with transaction.atomic():
        request, created = HarnessAuthoringRequest.no_workspace_objects.get_or_create(
            key=key,
            request_id=request_id,
            defaults={"model": model, **counts, "observed_at": observed_at},
        )
        if not created and any(
            getattr(request, name) != value
            for name, value in {"model": model, **counts}.items()
        ):
            raise ValueError("gateway authoring request changed after it was recorded")
        _price_request(request)
        transaction.on_commit(lambda: emit_request(request))


def _price_request(request):
    if request.report is not None or is_oss():
        return
    from simulate.services.harness_usage import _authoring_stage_record

    if not request.key.billable:
        request.report = {"records": []}
        request.save(update_fields=["report", "updated_at"])
        return
    try:
        # Priced when the gateway served it, the instant its usage event
        # carries, not when the webhook or a replay gets to it.
        record = _authoring_stage_record(
            {
                "stage": "gateway-authoring",
                "models": [request.model],
                "tokens_in": request.tokens_in,
                "tokens_out": request.tokens_out,
                "tokens_cached": request.tokens_cached,
            },
            at=request.observed_at,
        )
    except HostedHarnessError as exc:
        request.pricing_error = exc.code
        logger.error(
            "authoring_meter_unpriced request=%s code=%s", request.id, exc.code
        )
    else:
        request.report = {"records": [record] if record else []}
        request.pricing_error = ""
    request.save(update_fields=["report", "pricing_error", "updated_at"])


def emit_request(request):
    if request.report is None or is_oss():
        return
    from ee.usage.models.usage import UsageEventLog
    from simulate.services.harness_usage import (
        _emit_authoring_records,
        authoring_is_uncharged,
    )

    key = request.key
    if key.attempt_id and key.attempt.cleanup_verified_at is None:
        # How the attempt ends decides whether its authoring is charged, so nothing is
        # sent before: the seal that follows its cleanup replays its requests.
        return
    event_key = uuid5(key.id, request.request_id)
    event_id = uuid5(event_key, "authoring:gateway-authoring")
    if (
        not any(record["credits"] for record in request.report["records"])
        or UsageEventLog.objects.filter(event_id=event_id).exists()
        or (key.attempt_id and authoring_is_uncharged(key.attempt))
    ):
        # Settled: nothing to charge, charged already, or free because the attempt ended
        # through our own fault. The evidence stays, so a replay after a late result that
        # clears that fault still charges it.
        request.billed_at = timezone.now()
        request.save(update_fields=["billed_at", "updated_at"])
        return
    _emit_authoring_records(
        key.job,
        request.report,
        key=event_key,
        timestamp=request.observed_at,
        identity={
            "gateway_request_id": request.request_id,
            "meter_id": str(key.id),
            **({"attempt_id": str(key.attempt_id)} if key.attempt_id else {}),
        },
    )
    request.last_emitted_at = timezone.now()
    request.billed_at = None  # Until the usage log has the event, the sweep resends it.
    request.save(update_fields=["last_emitted_at", "billed_at", "updated_at"])


def replay_requests(*, attempt_id=None):
    requests = HarnessAuthoringRequest.no_workspace_objects.select_related(
        "key__job"
    ).prefetch_related("key__attempt")
    if attempt_id is not None:
        requests = requests.filter(key__attempt_id=attempt_id)
    else:
        from django.db.models import F

        # Priced requests of an attempt still running wait for its seal (emit_request);
        # here they would only crowd out the ones to resend.
        requests = (
            requests.filter(billed_at__isnull=True)
            .exclude(
                report__isnull=False,
                key__attempt__isnull=False,
                key__attempt__cleanup_verified_at__isnull=True,
            )
            .order_by(F("last_emitted_at").asc(nulls_first=True))[:500]
        )
    for request in requests.iterator(chunk_size=200):
        _price_request(request)
        if request.report is None:
            request.last_emitted_at = timezone.now()
            request.save(update_fields=["last_emitted_at", "updated_at"])
        emit_request(request)


def audit_guest_spend(attempt):
    """Signal a discrepancy without allowing an advisory ledger to affect charges."""
    from simulate.services.harness_usage import priced_authoring_records

    requests = HarnessAuthoringRequest.no_workspace_objects.filter(key__attempt=attempt)
    # A request that is not billable has no record, one not yet priced no report.
    served = [
        record
        for report in requests.exclude(report__isnull=True).values_list(
            "report", flat=True
        )
        if report is not None
        for record in report["records"]
    ]
    billed = sum(record["credits"] for record in served)
    metadata = (attempt.job.payload or {}).get("metadata") or {}
    spend = ((metadata.get("harness_spend") or {}).get("attempts") or {}).get(
        str(attempt.attempt_number)
    ) or {}
    ledger, _ = priced_authoring_records(spend, at=attempt.created_at)
    # The question is whether the ledger reported the tokens served, so both
    # sides are summed per model and priced by one function at one instant: the
    # gateway's own per-request rates and roundings would differ from the
    # ledger's by price alone. The billed total stays in the line.
    measured = _credits_per_model(served, at=attempt.created_at)
    reported = _credits_per_model(ledger, at=attempt.created_at)
    if measured > reported + 0.000001:
        logger.warning(
            "authoring_usage_discrepancy attempt=%s measured_credits=%s "
            "reported_credits=%s billed_credits=%s",
            attempt.id,
            measured,
            reported,
            billed,
        )


def _credits_per_model(records, *, at):
    """Credits of `records`' tokens summed per model, each sum priced once at `at`.

    Through the ledger's own pricing, which catches: a model with no price at
    `at` drops out of the sum instead of raising where the audit runs.
    """
    from simulate.services.harness_usage import priced_authoring_records

    totals: dict[str, dict[str, int]] = {}
    for record in records:
        counts = totals.setdefault(
            record["model"], {"tokens_in": 0, "tokens_out": 0, "tokens_cached": 0}
        )
        for field in counts:
            counts[field] += record[field]
    stages = [
        {"stage": f"model-{index}", "models": [model], **counts}
        for index, (model, counts) in enumerate(sorted(totals.items()))
    ]
    priced, _ = priced_authoring_records({"stages": stages}, at=at)
    return sum(record["credits"] for record in priced)


def revoke_attempt_keys(attempt_id):
    keys = HarnessAuthoringKey.no_workspace_objects.filter(
        attempt_id=attempt_id, revoked_at__isnull=True
    )
    for key in keys:
        key.revoked_at = timezone.now()
        key.save(update_fields=["revoked_at", "updated_at"])
        _revoke(key)


def _revoke(key):
    """Revoke ``key`` on the gateway; the sweep repeats this until it is confirmed.

    A revoked key leaves the key list that gateways load, so a gateway may have dropped
    it before a retry arrives. It then answers ``revocation_not_broadcast`` every time,
    the same as when it could not reach the other replicas. That does not confirm the
    revoke, but the key's expiry does: gateways refuse an expired key.
    """
    try:
        get_gateway_client().revoke_key(key_id(key))
    except (GatewayClientError, httpx.HTTPError) as exc:
        status = getattr(exc, "status_code", None)
        code = getattr(exc, "error_code", None)
        gone = status == 404 or (status == 503 and code == KEY_NOT_HELD_TOMBSTONED)
        if not gone and key.expires_at > timezone.now():
            expected = status == 503 and code == REVOCATION_NOT_BROADCAST
            logger.log(
                logging.WARNING if expected else logging.ERROR,
                "authoring_meter_revoke_failed key=%s error=%s status=%s code=%s",
                key.id,
                type(exc).__name__,
                status,
                code,
            )
            return
    key.revocation_confirmed_at = timezone.now()
    key.save(update_fields=["revocation_confirmed_at", "updated_at"])


def sweep_meter():
    """Retry delivery and revoke stopped/expired execution keys, including chat restarts."""
    from simulate.models import HostedHarnessConversationLease

    keys = HarnessAuthoringKey.no_workspace_objects.filter(
        revocation_confirmed_at__isnull=True
    ).select_related("attempt")
    for key in keys.iterator(chunk_size=200):
        stopped = bool(
            key.revoked_at
            or key.expires_at <= timezone.now()
            or (key.attempt and key.attempt.cleanup_verified_at)
        )
        if key.scope.startswith("lease:"):
            _, lease_id, fence = key.scope.split(":", 2)
            lease = HostedHarnessConversationLease.no_workspace_objects.filter(
                id=lease_id
            ).first()
            stopped = (
                stopped
                or lease is None
                or lease.fence_hash != fence
                or lease.state in {"expired", "released"}
                or lease.expires_at <= timezone.now()
            )
        if stopped:
            key.revoked_at = key.revoked_at or timezone.now()
            key.save(update_fields=["revoked_at", "updated_at"])
            _revoke(key)
    replay_requests()


def consumption_for(job_id):
    """The attempts whose authoring the gateway meters, and the metered credits.

    An attempt counts only through its own ``attempt:`` key; a chat lease bound inside
    the attempt's sandbox is chat, so it cannot hide that attempt's ledger bill.
    """
    keys = HarnessAuthoringKey.no_workspace_objects.filter(job_id=job_id)
    identities = {
        scope.removeprefix("attempt:") if scope.startswith("attempt:") else "chat"
        for scope in keys.values_list("scope", flat=True)
    }
    if not identities:
        return set(), None
    requests = HarnessAuthoringRequest.no_workspace_objects.filter(key__job_id=job_id)
    if requests.filter(report__isnull=True).exists():
        return identities, None
    from simulate.services.harness_usage import authoring_is_uncharged

    credits = sum(
        record["credits"]
        for request in requests.select_related("key").prefetch_related("key__attempt")
        if request.report is not None
        and not (
            request.key.attempt is not None
            and authoring_is_uncharged(request.key.attempt)
        )
        for record in request.report["records"]
    )
    return identities, credits
