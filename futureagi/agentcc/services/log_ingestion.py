import json
import math
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import structlog
from django.db import DataError, transaction

from agentcc.models import AgentccAPIKey, AgentccRequestLog, AgentccSession

logger = structlog.get_logger(__name__)

# The codes the gateway sets on a request a budget refused.
BUDGET_ERROR_CODES = frozenset({"budget_exceeded", "org_budget_exceeded"})

# Gateway key ids made from a per-process counter: config-file keys (key_N
# today, cfg_N once config keys get their own namespace) and keys minted by
# gateways before random ids.
COUNTER_KEY_ID = re.compile(r"(?:key|cfg)_[0-9]{1,12}")


def _monitor_only(entry):
    """True when every guardrail result is a Monitor-mode key-policy match.

    The gateway flags a request guardrail_triggered when a Monitor (log only)
    key policy matched, so the request log shows it. Nothing was blocked,
    redacted or warned: such a request must not raise guardrail.triggered.
    """
    results = entry.get("guardrail_results")
    if not isinstance(results, list) or not results:
        return False
    return all(
        isinstance(result, dict) and result.get("mode") == "monitor"
        for result in results
    )


def _guardrail_enforced(entry):
    """A guardrail acted on the request (not only a Monitor-mode match)."""
    return bool(entry.get("guardrail_triggered", False)) and not _monitor_only(entry)


def _event_types(entry):
    """The events a log entry raises, for webhooks and email alerts alike."""
    events = ["request.completed"]
    if bool(entry.get("is_error", False)) or int(entry.get("status_code", 0)) >= 400:
        events.append("error.occurred")
    if _guardrail_enforced(entry):
        events.append("guardrail.triggered")
    if entry.get("error_code") in BUDGET_ERROR_CODES:
        events.append("budget.exceeded")
    return events


def _dispatch_webhook_events(org, logs):
    from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent

    webhooks = list(
        AgentccWebhook.no_workspace_objects.filter(
            organization=org,
            is_active=True,
            deleted=False,
        )
    )
    if not webhooks:
        return

    webhooks_by_event: dict = {}
    for webhook in webhooks:
        for event_type in webhook.events or []:
            webhooks_by_event.setdefault(event_type, []).append(webhook)

    if not webhooks_by_event:
        return

    events_to_create = []
    for entry in logs:
        if not isinstance(entry, dict):
            continue

        is_error = (
            bool(entry.get("is_error", False))
            or int(entry.get("status_code", 0)) >= 400
        )

        base_payload = {
            "request_id": entry.get("request_id", ""),
            "model": entry.get("model", ""),
            "resolved_model": entry.get("resolved_model", ""),
            "provider": entry.get("provider", ""),
            "latency_ms": int(entry.get("latency_ms", 0)),
            "input_tokens": int(
                entry.get("prompt_tokens") or entry.get("input_tokens") or 0
            ),
            "output_tokens": int(
                entry.get("completion_tokens") or entry.get("output_tokens") or 0
            ),
            "total_tokens": int(entry.get("total_tokens", 0)),
            "status_code": int(entry.get("status_code", 0)),
            "is_error": is_error,
            "error_message": entry.get("error_message", ""),
            "cache_hit": bool(entry.get("cache_hit", False)),
            # The stored request log, its API and filter, CSV export, analytics
            # and the Datadog export all read the gateway's flag, which is set
            # for Monitor matches too; the payload reports the same value and
            # says separately whether the match was Monitor-only.
            "guardrail_triggered": bool(entry.get("guardrail_triggered", False)),
            "guardrail_monitored": _monitor_only(entry),
            "cost": float(entry.get("cost", 0) or 0),
        }

        for event_type in _event_types(entry):
            for webhook in webhooks_by_event.get(event_type, []):
                events_to_create.append(
                    AgentccWebhookEvent(
                        organization=org,
                        webhook=webhook,
                        event_type=event_type,
                        payload={**base_payload, "event": event_type},
                        status=AgentccWebhookEvent.PENDING,
                    )
                )

    if events_to_create:
        AgentccWebhookEvent.no_workspace_objects.bulk_create(
            events_to_create, ignore_conflicts=True
        )
        logger.info(
            "webhook_events_enqueued",
            org_id=str(org.id),
            count=len(events_to_create),
        )

        from agentcc.services.webhook_delivery import deliver_webhook_events

        try:
            deliver_webhook_events(org_id=org.id, limit=max(len(events_to_create), 100))
        except Exception:
            logger.exception("webhook_immediate_delivery_failed", org_id=str(org.id))


def _send_email_alerts(org, logs):
    """Start an email for each active alert of the org whose events a log
    entry raises, at most once per the alert's cooldown.

    The cooldown starts here, when the alert fires: a conditional update claims
    it, so two ingests cannot both send, and a provider that keeps failing is
    not retried on every batch. The send runs as a background activity, so
    ingestion never waits on a mail provider.

    The events that need a threshold (error.rate_spike, latency.spike,
    cost.threshold) are not sent: an alert has no threshold to compare with.
    """
    from django.db.models import Q

    from agentcc.models import AgentccEmailAlert
    from agentcc.services.email_sender import send_alert_email_activity

    now = datetime.now(timezone.utc)
    alerts = AgentccEmailAlert.no_workspace_objects.filter(
        organization=org, is_active=True, deleted=False
    )
    for alert in alerts:
        wanted = set(alert.events or [])
        fired = next(
            (
                (event_type, entry)
                for entry in logs
                if isinstance(entry, dict)
                for event_type in _event_types(entry)
                if event_type in wanted
            ),
            None,
        )
        if fired is None:
            continue
        event_type, entry = fired
        cooled = Q(last_triggered_at__isnull=True) | Q(
            last_triggered_at__lte=now - timedelta(minutes=alert.cooldown_minutes)
        )
        claimed = (
            AgentccEmailAlert.no_workspace_objects.filter(id=alert.id)
            .filter(cooled)
            .update(last_triggered_at=now)
        )
        if not claimed:
            continue
        try:
            send_alert_email_activity.apply_async(
                args=(
                    str(alert.id),
                    event_type,
                    {
                        "request_id": entry.get("request_id", ""),
                        "model": entry.get("model", ""),
                        "provider": entry.get("provider", ""),
                        "status_code": entry.get("status_code", ""),
                        "error_code": entry.get("error_code", ""),
                        "error_message": entry.get("error_message", ""),
                    },
                ),
                dispatch_timeout_seconds=5,
            )
        except Exception:
            logger.exception(
                "email_alert_dispatch_failed",
                alert_id=str(alert.id),
                event_type=event_type,
            )


MAX_BODY_SIZE = 65536  # 64KB
MAX_SESSION_ID_LEN = 255  # matches VARCHAR(255) DB column


def _parse_datetime(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _truncate_json(value, max_size=MAX_BODY_SIZE):
    if value is None:
        return None
    serialized = json.dumps(value)
    if len(serialized) <= max_size:
        return value
    return {"_truncated": True, "_original_size": len(serialized)}


def _sanitize_session_id(sid):
    """Return the session ID unchanged, or empty string if it exceeds the DB column length."""
    if not sid:
        return ""
    if len(sid) > MAX_SESSION_ID_LEN:
        logger.warning(
            "session_id_too_long_in_request_log",
            session_id_len=len(sid),
            max_len=MAX_SESSION_ID_LEN,
        )
        return ""
    return sid


def _sanitize_headers(headers):
    if not headers or not isinstance(headers, dict):
        return headers
    sensitive_keys = {"authorization", "x-api-key", "api-key", "x-auth-token"}
    return {k: "***" if k.lower() in sensitive_keys else v for k, v in headers.items()}


def _compute_cost(entry):
    """Compatibility scalar for callers that only need the amount."""
    return _compute_cost_details(entry)["total_cost"]


def _compute_cost_details(entry):
    gateway_cost = entry.get("cost", 0)
    metadata = entry.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}

    # The gateway recorded what the provider itself said the request cost.
    # That is the cost even when it is 0 (free tiers exist), so it is never
    # re-priced from the catalogue below.
    if (
        metadata.get("cost_source") == "provider_reported"
        and isinstance(gateway_cost, (int, float))
        and not isinstance(gateway_cost, bool)
        and math.isfinite(gateway_cost)
        and gateway_cost >= 0
    ):
        return {"total_cost": gateway_cost, "pricing_source": "provider_usage"}

    try:
        if gateway_cost and Decimal(str(gateway_cost)) > 0:
            return {"total_cost": gateway_cost, "pricing_source": "gateway"}
    except (InvalidOperation, TypeError):
        pass

    try:
        prompt_tokens = int(
            entry.get("prompt_tokens") or entry.get("input_tokens") or 0
        )
    except (TypeError, ValueError):
        prompt_tokens = 0

    try:
        completion_tokens = int(
            entry.get("completion_tokens") or entry.get("output_tokens") or 0
        )
    except (TypeError, ValueError):
        completion_tokens = 0

    from agentic_eval.core_evals.fi_utils.token_count_helper import (
        calculate_total_cost,
        optional_audio_seconds,
        optional_usage_count,
    )
    from agentic_eval.core_evals.run_prompt.model_pricing import get_model_info

    audio_seconds = optional_audio_seconds(metadata.get("audio_seconds"))
    images_generated = optional_usage_count(metadata.get("images_generated"))
    num_images = optional_usage_count(metadata.get("num_images"))
    input_characters = optional_usage_count(metadata.get("input_characters"))
    output_characters = optional_usage_count(metadata.get("output_characters"))
    estimate = None
    for model in [entry.get("resolved_model"), entry.get("model")]:
        if not model:
            continue

        model_info = get_model_info(model)
        is_image_model = bool(
            model_info and model_info.get("mode") == "image_generation"
        )

        if not any(
            (
                prompt_tokens,
                completion_tokens,
                input_characters,
                output_characters,
                audio_seconds,
                images_generated,
                num_images,
                is_image_model,
            )
        ):
            # No positive usage: a reported character zero is evidence only for
            # the side charged by this model, not for missing tokens or audio.
            pricing = (model_info or {}).get("pricing") or {}
            if not (
                input_characters == 0
                and (
                    "input_per_1M_characters" in pricing
                    or "input_per_1k_characters" in pricing
                )
                or output_characters == 0
                and "output_per_1k_characters" in pricing
            ):
                continue

        token_usage: dict[str, Any] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        }
        # Optional usage fields also select fallback units. Do not fabricate
        # character/audio usage for token-only requests.
        if input_characters is not None:
            token_usage["input_characters"] = input_characters
        if output_characters is not None:
            token_usage["output_characters"] = output_characters
        if "audio_seconds" in metadata:
            token_usage["audio_seconds"] = audio_seconds

        if "num_images" in metadata:
            token_usage["num_images"] = num_images

        if "images_generated" in metadata or is_image_model:
            token_usage["images_generated"] = (
                images_generated if "images_generated" in metadata else 1
            )
            token_usage["quality"] = metadata.get("quality") or "standard"

        try:
            result = calculate_total_cost(model, token_usage)
            # Prefer known pricing (including zero) over a default estimate for
            # an unrecognized resolved-model alias.
            if result.get("pricing_source") != "default":
                return result
            if estimate is None:
                estimate = result
        except Exception:
            pass

    return estimate or {"total_cost": 0, "pricing_source": "unavailable"}


def ingest_request_logs(logs):
    if not logs:
        return 0

    # One gateway batch holds the requests of every org the gateway served,
    # so each entry is stored, metered and alerted on under its own org.
    batches, unresolved, quarantined, key_only = _group_by_org(logs)
    if unresolved:
        logger.warning("log_ingestion_skipped_no_org", log_count=unresolved)
    if quarantined:
        logger.warning("log_ingestion_quarantined", log_count=quarantined)
    if key_only:
        logger.warning("log_ingestion_key_only_batch", log_count=key_only)
    return sum(_ingest_org_logs(org, entries) for org, entries in batches)


def _save_request_logs(org, objects: list[AgentccRequestLog]) -> None:
    """Save a batch of request logs; a row the database refuses drops alone.

    The batch is saved in one insert. If the database refuses a value in it
    (a field longer than its column, a number out of range, an unsupported
    character in JSON), the rows are saved one at a time instead, and only the
    refused rows are left out. The log names the database error by its class
    and SQLSTATE code, never the values. Callers read back which rows were
    saved.
    """
    try:
        with transaction.atomic():
            AgentccRequestLog.no_workspace_objects.bulk_create(
                objects, ignore_conflicts=True
            )
        return
    except DataError as exc:
        logger.warning(
            "request_log_batch_refused_saving_rows_one_by_one",
            org_id=str(org.id),
            rows=len(objects),
            **_database_error_fields(exc),
        )

    for obj in objects:
        try:
            with transaction.atomic():
                AgentccRequestLog.no_workspace_objects.bulk_create(
                    [obj], ignore_conflicts=True
                )
        except DataError as exc:
            logger.warning(
                "request_log_row_refused",
                org_id=str(org.id),
                **_database_error_fields(exc),
            )


def _database_error_fields(exc: Exception) -> dict[str, str | None]:
    """The driver's error class and SQLSTATE code (for example
    StringDataRightTruncation and 22001). The error text is left out: for some
    types Postgres quotes the refused value in it."""
    cause = exc.__cause__ or exc
    return {
        "error_class": type(cause).__name__,
        "sqlstate": getattr(cause, "sqlstate", None),
    }


def _ingest_org_logs(org, logs):
    objects = []
    entries = []
    for entry in logs:
        try:
            cost = _compute_cost_details(entry)
            metadata = entry.get("metadata") or {}
            if isinstance(metadata, dict):
                metadata = {**metadata, "pricing_source": cost["pricing_source"]}
            obj = AgentccRequestLog(
                organization=org,
                request_id=entry.get("request_id", ""),
                model=entry.get("model", ""),
                provider=entry.get("provider", ""),
                resolved_model=entry.get("resolved_model", ""),
                latency_ms=int(entry.get("latency_ms", 0)),
                started_at=_parse_datetime(
                    entry.get("timestamp") or entry.get("started_at")
                ),
                input_tokens=int(
                    entry.get("prompt_tokens") or entry.get("input_tokens") or 0
                ),
                output_tokens=int(
                    entry.get("completion_tokens") or entry.get("output_tokens") or 0
                ),
                total_tokens=int(entry.get("total_tokens", 0)),
                cost=cost["total_cost"],
                status_code=int(entry.get("status_code", 0)),
                is_stream=bool(entry.get("is_stream", False)),
                is_error=bool(entry.get("is_error", False))
                or int(entry.get("status_code", 0)) >= 400,
                error_message=entry.get("error_message", ""),
                cache_hit=bool(entry.get("cache_hit", False)),
                fallback_used=bool(entry.get("fallback_used", False)),
                guardrail_triggered=bool(entry.get("guardrail_triggered", False)),
                api_key_id=entry.get("auth_key_id") or entry.get("api_key_id") or "",
                user_id=entry.get("user_id", ""),
                session_id=_sanitize_session_id(entry.get("session_id", "")),
                routing_strategy=entry.get("routing_strategy", ""),
                metadata=metadata,
                request_body=_truncate_json(entry.get("request_body")),
                response_body=_truncate_json(entry.get("response_body")),
                request_headers=_sanitize_headers(entry.get("request_headers")),
                response_headers=entry.get("response_headers"),
                guardrail_results=entry.get("guardrail_results"),
            )
            objects.append(obj)
            entries.append(entry)
        except Exception:
            logger.exception(
                "failed_to_parse_log_entry",
                request_id=(
                    entry.get("request_id", "") if isinstance(entry, dict) else ""
                ),
                model=entry.get("model", "") if isinstance(entry, dict) else "",
            )

    if objects:
        _save_request_logs(org, objects)
        # The gateway resends a batch whose response it did not get in time, so a
        # batch can hold rows saved already. The unique request ID skips those;
        # only the rows saved now go on to webhooks and metering.
        saved_ids = set(
            AgentccRequestLog.no_workspace_objects.filter(
                id__in=[obj.id for obj in objects]
            ).values_list("id", flat=True)
        )
        entries = [e for o, e in zip(objects, entries) if o.id in saved_ids]
        objects = [o for o in objects if o.id in saved_ids]

    try:
        _dispatch_webhook_events(org, entries)
    except Exception:
        logger.exception("webhook_dispatch_failed", org_id=str(org.id))

    try:
        _send_email_alerts(org, entries)
    except Exception:
        logger.exception("email_alert_dispatch_failed", org_id=str(org.id))

    try:
        try:
            from ee.usage.deployment import DeploymentMode
        except ImportError:
            DeploymentMode = None

        if not DeploymentMode.is_oss():
            try:
                from ee.usage.schemas.event_types import BillingEventType
            except ImportError:
                BillingEventType = None
            try:
                from ee.usage.schemas.events import UsageEvent
            except ImportError:
                UsageEvent = None
            try:
                from ee.usage.services.emitter import emit
            except ImportError:
                emit = None

            cache_hits = sum(1 for o in objects if o.cache_hit)
            regular_requests = len(objects) - cache_hits

            if regular_requests > 0:
                emit(
                    UsageEvent(
                        org_id=str(org.id),
                        event_type=BillingEventType.GATEWAY_REQUEST,
                        amount=regular_requests,
                        properties={"batch_size": len(objects)},
                    )
                )
            if cache_hits > 0:
                emit(
                    UsageEvent(
                        org_id=str(org.id),
                        event_type=BillingEventType.GATEWAY_CACHE_HIT,
                        amount=cache_hits,
                    )
                )
    except Exception:
        pass  # Metering failure must not break log ingestion

    try:
        _ensure_sessions_exist(org, entries)
    except Exception:
        logger.exception("ensure_sessions_failed", org_id=str(org.id))

    # Only this org's keys, read with the same precedence as attribution.
    api_key_ids = {
        entry.get("auth_key_id") or entry.get("api_key_id")
        for entry in entries
        if isinstance(entry, dict)
    } - {None, ""}
    if api_key_ids:
        now = datetime.now(timezone.utc)
        AgentccAPIKey.no_workspace_objects.filter(
            organization=org,
            gateway_key_id__in=api_key_ids,
        ).update(last_used_at=now)

    return len(objects)


def _ensure_sessions_exist(org, logs):
    """Auto-create AgentccSession rows for any new session_ids in the batch."""
    if not org:
        return
    session_ids = set()
    for entry in logs:
        if not isinstance(entry, dict):
            continue
        sid = entry.get("session_id")
        if not sid:
            continue
        if len(sid) > MAX_SESSION_ID_LEN:
            logger.warning(
                "session_id_too_long_skipped",
                session_id_len=len(sid),
                max_len=MAX_SESSION_ID_LEN,
            )
            continue
        session_ids.add(sid)
    if not session_ids:
        return
    existing = set(
        AgentccSession.no_workspace_objects.filter(
            organization=org,
            session_id__in=session_ids,
        ).values_list("session_id", flat=True)
    )
    new_ids = session_ids - existing
    if not new_ids:
        return
    AgentccSession.no_workspace_objects.bulk_create(
        [AgentccSession(organization=org, session_id=sid, name=sid) for sid in new_ids],
        ignore_conflicts=True,
    )
    logger.info(
        "auto_created_sessions",
        count=len(new_ids),
        session_ids=list(new_ids),
    )


def _group_by_org(logs):
    """
    Split a batch into (org, entries) groups in first-seen order. An entry's
    org is its API key's org, else the org the gateway stamped in its
    metadata; an entry whose key's org differs from that stamp, whose key id
    is live in more than one org, or whose counter-style key id has no stamp,
    is quarantined. Returns the groups and
    the numbers of entries with no org, quarantined, and stored on their
    key's org alone (no org stamp to confirm it).
    """
    from accounts.models import Organization

    entries = [entry for entry in logs if isinstance(entry, dict)]
    key_ids = {
        entry.get("auth_key_id") or entry.get("api_key_id") for entry in entries
    } - {None, ""}
    key_orgs: dict[str, dict[str, Organization]] = {}
    # The orgs of every live (not deleted) key with each id. Live ids are
    # unique, so more than one org for an id is ambiguous and never used.
    for api_key in AgentccAPIKey.no_workspace_objects.filter(
        gateway_key_id__in=key_ids
    ).select_related("organization"):
        if api_key.organization:
            key_orgs.setdefault(api_key.gateway_key_id, {})[
                str(api_key.organization_id)
            ] = api_key.organization

    metadata_org_ids = {
        _metadata_org_id(entry)
        for entry in entries
        if not key_orgs.get(entry.get("auth_key_id") or entry.get("api_key_id"))
    } - {""}
    metadata_orgs = {}
    if metadata_org_ids:
        valid_ids = []
        for org_id in metadata_org_ids:
            try:
                valid_ids.append(str(uuid.UUID(org_id)))
            except ValueError:
                continue
        metadata_orgs = {
            str(org.id): org for org in Organization.objects.filter(id__in=valid_ids)
        }

    groups = {}
    unresolved = len(logs) - len(entries)
    quarantined = key_only = 0
    for entry in entries:
        key_id = entry.get("auth_key_id") or entry.get("api_key_id")
        owners, claims = key_orgs.get(key_id), _org_claims(entry)
        reason = None
        if owners and len(owners) > 1:
            reason = "ambiguous_key"
        elif owners and claims - set(owners):
            reason = "key_org_mismatch"
        elif owners and not claims and COUNTER_KEY_ID.fullmatch(str(key_id)):
            # Config-file and older gateway ids are counters another gateway
            # key can share: only a stamp could prove the owner.
            reason = "key_only_counter_id"
        if reason:
            # The key's org is not provably the entry's own: store nothing.
            quarantined += 1
            logger.warning(
                "log_ingestion_owner_conflict",
                request_id=str(entry.get("request_id") or ""),
                gateway_key_id=str(key_id),
                reason=reason,
            )
            continue
        if owners:
            org: Organization | None = next(iter(owners.values()))
            if not claims:
                # Nothing on the entry confirms the key's org: stored, counted.
                key_only += 1
                logger.warning(
                    "log_ingestion_attributed_key_only",
                    request_id=str(entry.get("request_id") or ""),
                    gateway_key_id=str(key_id),
                )
        else:
            org = metadata_orgs.get(_metadata_org_id(entry))
        if org is None:
            unresolved += 1
            continue
        groups.setdefault(org.id, (org, []))[1].append(entry)
    return list(groups.values()), unresolved, quarantined, key_only


def _org_claims(entry):
    """The orgs an entry claims: the gateway stamps its key's org as both."""
    metadata = entry.get("metadata")
    if not isinstance(metadata, dict):
        return set()
    return {str(metadata.get(name) or "") for name in ("org_id", "key_org_id")} - {""}


def _metadata_org_id(entry):
    metadata = entry.get("metadata")
    if not isinstance(metadata, dict):
        return ""
    return str(metadata.get("org_id") or "")
