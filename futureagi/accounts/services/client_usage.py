"""Fail-open recording of allowlisted API-key clients per workspace."""

from __future__ import annotations

import threading

import structlog
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from accounts.client_registry import UNIDENTIFIED_CLIENT_ID, match_user_agent
from accounts.models.client_usage import ClientUsage
from accounts.models.workspace import Workspace

logger = structlog.get_logger(__name__)

CLIENT_SEEN_THROTTLE_SECONDS = 600
RECORDED_API_KEY_TYPES = frozenset({"user", "system"})

_cache_outage_logged = threading.Event()


def _throttle_claim(cache_key: str) -> bool:
    """Claim one write window; returns True when the caller should upsert.

    A cache outage falls back to unthrottled writes and logs once per process.
    """
    try:
        return bool(cache.add(cache_key, 1, CLIENT_SEEN_THROTTLE_SECONDS))
    except Exception as exc:  # noqa: BLE001 - cache backend boundary; best-effort throttle falls back to upsert
        if not _cache_outage_logged.is_set():
            _cache_outage_logged.set()
            logger.warning(
                "client_usage_cache_unavailable",
                error_type=type(exc).__name__,
                exc_info=True,
            )
        return True


def record_client_seen(
    workspace: Workspace | None,
    user_agent: str | None,
    *,
    api_key_type: str,
) -> None:
    """Record an allowlisted client/version for a workspace, failing open on errors."""
    if workspace is None or api_key_type not in RECORDED_API_KEY_TYPES:
        return

    client_id = UNIDENTIFIED_CLIENT_ID
    try:
        client_id, parsed_version = match_user_agent(user_agent)
        version = parsed_version or ""
        cache_key = f"client-seen:{workspace.id}:{client_id}:{version}"
        if not _throttle_claim(cache_key):
            return

        now = timezone.now()
        with transaction.atomic():
            ClientUsage.objects.bulk_create(
                [
                    ClientUsage(
                        workspace=workspace,
                        client_id=client_id,
                        version=version,
                        first_seen_at=now,
                        last_seen_at=now,
                    )
                ],
                update_conflicts=True,
                unique_fields=["workspace", "client_id", "version"],
                update_fields=["last_seen_at"],
            )
    except Exception as exc:  # noqa: BLE001 - best-effort telemetry on auth boundary never breaks authentication
        logger.warning(
            "client_usage_record_failed",
            client_id=client_id,
            error_type=type(exc).__name__,
            exc_info=True,
        )
