import json
import math
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import structlog
from django.db import DataError, transaction

from agentcc.models import AgentccAPIKey, AgentccRequestLog, AgentccSession

logger = structlog.get_logger(__name__)

# The codes the gateway sets on a request a budget refused.
BUDGET_ERROR_CODES = frozenset({"budget_exceeded", "org_budget_exceeded"})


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
        return gateway_cost

    try:
        if gateway_cost and Decimal(str(gateway_cost)) > 0:
            return gateway_cost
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

    try:
        input_characters = int(metadata.get("input_characters") or 0)
    except (TypeError, ValueError):
        input_characters = 0

    try:
        audio_seconds = float(metadata.get("audio_seconds") or 0)
    except (TypeError, ValueError):
        audio_seconds = 0.0

    raw_images_generated = metadata.get("images_generated")
    try:
        images_generated = (
            int(raw_images_generated) if raw_images_generated is not None else None
        )
    except (TypeError, ValueError):
        images_generated = 0

    quality = metadata.get("quality") or "standard"

    from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
    from agentic_eval.core_evals.run_prompt.model_pricing import get_model_info

    for model in [entry.get("resolved_model"), entry.get("model")]:
        if not model:
            continue

        model_info = get_model_info(model)
        is_image_model = bool(
            model_info and model_info.get("mode") == "image_generation"
        )

        if (
            not prompt_tokens
            and not completion_tokens
            and not input_characters
            and not audio_seconds
            and not (images_generated or 0)
            and not is_image_model
        ):
            continue

        token_usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "input_characters": input_characters,
            "audio_seconds": audio_seconds,
        }

        if images_generated is not None or is_image_model:
            token_usage["images_generated"] = (
                images_generated if images_generated is not None else 1
            )
            token_usage["quality"] = quality

        try:
            result = calculate_total_cost(model, token_usage)
            total = result.get("total_cost", 0)
            if total:
                return total
        except Exception:
            pass

    return 0


def ingest_request_logs(logs):
    if not logs:
        return 0

    # One gateway batch holds the requests of every org the gateway served,
    # so each entry is stored, metered and alerted on under its own org.
    batches, unresolved = _group_by_org(logs)
    if unresolved:
        logger.warning("log_ingestion_skipped_no_org", log_count=unresolved)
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


def _gateway_log_storage_mode(org) -> str | None:
    """Resolve the organization's gateway_log_storage_mode from
    OrganizationRetentionPolicy.

    - Returns ``None`` when the retention policy model is not installed in the
      current build (e.g. OSS without retention policy migrations), allowing
      normal log persistence.
    - Returns ``"off"`` when the org explicitly disabled gateway log storage
      (ZDR) OR when the policy lookup raises an unexpected error (fail-closed
      so a DB/lookup fault never silently stores ZDR payloads).
    - Returns the configured storage mode (e.g. ``"raw_050"``, ``"observe_100"``)
      when enabled.
    """
    try:
        from ee.usage.models.retention_policy import OrganizationRetentionPolicy
    except ImportError:
        return None
    try:
        policy = (
            OrganizationRetentionPolicy.objects.filter(
                organization=org, data_type="gateway_logs"
            )
            .only("gateway_log_storage_mode")
            .first()
        )
        if policy is None:
            return None
        raw_mode = getattr(policy, "gateway_log_storage_mode", "") or ""
        mode = str(raw_mode).strip().lower()
        return mode or "off"
    except Exception:
        logger.warning(
            "gateway_log_storage_mode_lookup_failed_failing_closed",
            org_id=str(getattr(org, "id", "")),
            exc_info=True,
        )
        return "off"


def _is_semantic_cache_hit(entry: dict) -> bool:
    """Return True only for billable semantic (L2) cache hits.

    Exact-match (L1) and HTTP conditional (304) cache hits cost $0 and must
    never be billed at the Semantic Vector Cache rate ($1/100K hits).
    """
    if not isinstance(entry, dict) or not entry.get("cache_hit"):
        return False
    try:
        if int(entry.get("status_code") or 0) == 304:
            return False
    except (TypeError, ValueError):
        pass
    metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
    cache_kind = str(
        entry.get("cache_type")
        or entry.get("cache_tier")
        or metadata.get("cache_type")
        or metadata.get("cache_tier")
        or ""
    ).strip().lower()
    if cache_kind in ("exact", "l1", "conditional", "304", "prompt", "provider_prompt"):
        return False
    if cache_kind in ("semantic", "l2", "vector", "semantic_vector"):
        return True
    # Conservative default: only bill semantic cache when explicitly identified
    # as semantic/L2 (exact cache is the gateway default and costs $0).
    return False


def _estimate_log_entries_bytes(entries: list[dict]) -> int:
    total = 0
    for entry in entries:
        try:
            total += len(json.dumps(entry, default=str).encode("utf-8"))
        except Exception:
            continue
    return total


def _ingest_org_logs(org, logs):
    storage_mode = _gateway_log_storage_mode(org)
    zdr_skip_store = storage_mode == "off"

    objects = []
    entries = []
    for entry in logs:
        try:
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
                cost=_compute_cost(entry),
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
                metadata=entry.get("metadata") or {},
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

    if objects and not zdr_skip_store:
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
    elif objects and zdr_skip_store:
        logger.info(
            "gateway_log_storage_off_zdr_skip_store",
            org_id=str(org.id),
            count=len(objects),
        )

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

        if DeploymentMode is not None and not DeploymentMode.is_oss():
            try:
                from ee.usage.schemas.event_types import (
                    BillingEventType,
                    V2BillingEventType,
                )
            except ImportError:
                BillingEventType = None
                V2BillingEventType = None
            try:
                from ee.usage.schemas.events import UsageEvent
            except ImportError:
                UsageEvent = None
            try:
                from ee.usage.services.emitter import emit
            except ImportError:
                emit = None

            semantic_cache_hits = sum(
                1 for e in entries if _is_semantic_cache_hit(e)
            )
            regular_requests = len(entries) - semantic_cache_hits

            if regular_requests > 0 and emit and UsageEvent and BillingEventType:
                emit(
                    UsageEvent(
                        org_id=str(org.id),
                        event_type=BillingEventType.GATEWAY_REQUEST,
                        amount=regular_requests,
                        properties={"batch_size": len(entries), "zdr": zdr_skip_store},
                    )
                )
            if semantic_cache_hits > 0 and emit and UsageEvent and BillingEventType:
                emit(
                    UsageEvent(
                        org_id=str(org.id),
                        event_type=BillingEventType.GATEWAY_CACHE_HIT,
                        amount=semantic_cache_hits,
                    )
                )
            if (
                not zdr_skip_store
                and storage_mode in ("raw_050", "observe_100")
                and entries
                and emit
                and UsageEvent
                and V2BillingEventType
            ):
                stored_bytes = _estimate_log_entries_bytes(entries)
                if stored_bytes > 0:
                    emit(
                        UsageEvent(
                            org_id=str(org.id),
                            event_type=V2BillingEventType.GATEWAY_LOG_BYTES.value,
                            amount=stored_bytes,
                            properties={
                                "batch_size": len(entries),
                                "storage_mode": storage_mode,
                            },
                        )
                    )
    except Exception:
        pass  # Metering failure must not break log ingestion

    if not zdr_skip_store:
        try:
            _ensure_sessions_exist(org, entries)
        except Exception:
            logger.exception("ensure_sessions_failed", org_id=str(org.id))

    api_key_ids = {
        entry.get("api_key_id") or entry.get("auth_key_id")
        for entry in entries
        if isinstance(entry, dict)
        and (entry.get("api_key_id") or entry.get("auth_key_id"))
    }
    if api_key_ids:
        now = datetime.now(timezone.utc)
        AgentccAPIKey.no_workspace_objects.filter(
            gateway_key_id__in=api_key_ids,
        ).update(last_used_at=now)

    return 0 if zdr_skip_store else len(objects)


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
    metadata. Returns the groups and the number of entries with no org.
    """
    from accounts.models import Organization

    entries = [entry for entry in logs if isinstance(entry, dict)]
    key_ids = {
        entry.get("auth_key_id") or entry.get("api_key_id") for entry in entries
    } - {None, ""}
    key_orgs = {}
    # Default ordering (newest first), so a reissued key id resolves to the
    # same key that .first() picked.
    for api_key in AgentccAPIKey.no_workspace_objects.filter(
        gateway_key_id__in=key_ids
    ).select_related("organization"):
        if api_key.organization and api_key.gateway_key_id not in key_orgs:
            key_orgs[api_key.gateway_key_id] = api_key.organization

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
    for entry in entries:
        org = key_orgs.get(entry.get("auth_key_id") or entry.get("api_key_id"))
        if org is None:
            org = metadata_orgs.get(_metadata_org_id(entry))
        if org is None:
            unresolved += 1
            continue
        groups.setdefault(org.id, (org, []))[1].append(entry)
    return list(groups.values()), unresolved


def _metadata_org_id(entry):
    metadata = entry.get("metadata")
    if not isinstance(metadata, dict):
        return ""
    return str(metadata.get("org_id") or "")
