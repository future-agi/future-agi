"""Meter an RL episode from gateway usage logged on the session's own key.

Each RL session receives one capped, short-lived gateway key minted through
``sandbox_ephemeral_key.issue_platform_sandbox_key``. Its gateway key id and
minting organization id are stored on ``RlSession`` (``metering_gateway_key_id``
and ``metering_gateway_organization_id``) so settlement reads gateway logs and
metric buckets under the minting organization even across restarts or cache
clears. Usage is recorded once by the delayed settle task.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from datetime import timedelta
from typing import Any
from uuid import UUID

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import F, Sum
from django.db.models.functions import Greatest
from django.utils import timezone

from simulate.models import RlSession

logger = structlog.get_logger(__name__)

DEFAULT_SETTLE_DELAY_SECONDS = 120
# Settle attempts: the first after the delay, the last after twice the delay.
_LAST_ATTEMPT = 2


# --- which organization owns the platform sandbox key -------------------------------------


def platform_org():
    """The platform's own organization, which holds the simulator's provider: the setting
    ``RL_METERING_PLATFORM_ORG_ID`` when it is set, else the organization of the stored key
    whose hash is ``AGENTCC_HARNESS_API_KEY``'s. None when neither resolves (OSS, an internal-key
    deployment, a key the control plane does not hold). Never the customer's organization."""
    from accounts.models import Organization
    from agentcc.models import AgentccAPIKey

    configured = str(getattr(settings, "RL_METERING_PLATFORM_ORG_ID", "") or "").strip()
    if configured:
        try:
            return Organization.objects.filter(id=configured).first()
        except Exception:  # noqa: BLE001 - non-UUID config falls back cleanly
            return None
    harness_key = str(os.environ.get("AGENTCC_HARNESS_API_KEY") or "").strip()
    if not harness_key:
        return None
    key = (
        AgentccAPIKey.no_workspace_objects.filter(
            key_hash=hashlib.sha256(harness_key.encode()).hexdigest(),
            deleted=False,
            organization__isnull=False,
        )
        .select_related("organization")
        .first()
    )
    return key.organization if key is not None else None


# --- settling an episode ------------------------------------------------------------------


def settle_delay_seconds() -> int:
    try:
        delay = int(
            getattr(
                settings,
                "RL_METERING_SETTLE_DELAY_SECONDS",
                DEFAULT_SETTLE_DELAY_SECONDS,
            )
        )
    except (TypeError, ValueError):
        delay = DEFAULT_SETTLE_DELAY_SECONDS
    return max(delay, 0)


def _server_move_count(session: RlSession, explicit: int | None = None) -> int:
    if explicit is not None:
        return max(0, int(explicit))
    if not session.moves:
        return 0
    if session.finished_at is not None:
        return max(0, len(session.moves) - 1)
    return len(session.moves)


def schedule_settle(session_id, hint: Any, *, billable: bool, attempt: int = 1) -> None:
    """Schedule delayed episode settlement: first after the delay, retry after twice it."""
    from temporalio.common import WorkflowIDConflictPolicy

    from simulate.tasks.rl_sessions import settle_rl_episode_usage

    delay = settle_delay_seconds() * attempt
    settle_rl_episode_usage.apply_async(
        args=[str(session_id), _jsonable(hint), bool(billable), int(attempt)],
        task_id=f"rl-metering-settle-{session_id}-{attempt}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        start_delay=timedelta(seconds=delay),
    )


def schedule_or_charge_now(
    session_id, hint: Any, *, billable: bool, server_move_count: int | None = None
) -> None:
    """Schedule the settle task; if the workflow cannot be started, record the charge now
    and mark the session settled so a later settle charges nothing more."""
    from simulate.services import rl_sessions

    try:
        schedule_settle(session_id, hint, billable=billable)
        return
    except Exception as exc:  # noqa: BLE001 - Temporal unavailable must still record episode charge
        logger.warning(
            "rl_metering_settle_not_scheduled",
            session_id=str(session_id),
            error_class=type(exc).__name__,
        )
    if RlSession.no_workspace_objects.filter(
        id=session_id, metering_settled_at__isnull=True
    ).update(metering_settled_at=timezone.now()):
        session = RlSession.no_workspace_objects.get(id=session_id)
        moves = _server_move_count(session, server_move_count)
        rl_sessions._emit_episode_usage(
            session,
            hint,
            billable=billable,
            server_move_count=moves,
            server_platform_failure=False,
        )


def _jsonable(hint: Any) -> Any:
    return dict(hint) if isinstance(hint, Mapping) else hint


def metered_tokens(
    key_id: str, *, organization_id: UUID | str | None = None
) -> tuple[int, int]:
    """Return total metered tokens and request count for a gateway key.

    Sums stored ``AgentccRequestLog`` rows and ZDR-off
    ``AgentccRequestMetricBucket`` counters for ``key_id``, scoped to the
    owning organization so usage from other organizations or keys is never
    attributed to this episode.
    """
    from agentcc.models import (
        AgentccAPIKey,
        AgentccRequestLog,
        AgentccRequestMetricBucket,
    )

    if not key_id:
        return 0, 0
    resolved_org_id: UUID | str | None = organization_id
    if resolved_org_id is None:
        resolved_org_id = (
            AgentccAPIKey.no_workspace_objects.filter(
                gateway_key_id=key_id,
                deleted=False,
                organization__isnull=False,
            )
            .values_list("organization_id", flat=True)
            .first()
        )
    if resolved_org_id is None:
        org = platform_org()
        resolved_org_id = org.id if org is not None else None
    if resolved_org_id is None:
        return 0, 0

    log_rows = AgentccRequestLog.no_workspace_objects.filter(
        organization_id=resolved_org_id,
        api_key_id=key_id,
        deleted=False,
    )
    log_totals = log_rows.aggregate(
        tokens=Sum(Greatest(F("total_tokens"), F("input_tokens") + F("output_tokens")))
    )
    bucket_rows = AgentccRequestMetricBucket.no_workspace_objects.filter(
        organization_id=resolved_org_id,
        api_key_id=key_id,
        deleted=False,
    )
    bucket_totals = bucket_rows.aggregate(
        tokens=Sum(Greatest(F("total_tokens"), F("input_tokens") + F("output_tokens"))),
        requests=Sum("request_count"),
    )
    tokens = int(log_totals["tokens"] or 0) + int(bucket_totals["tokens"] or 0)
    request_count = log_rows.count() + int(bucket_totals["requests"] or 0)
    return tokens, request_count


def _session_metered_tokens(session: RlSession, key_id: str) -> tuple[int, int]:
    """Read metered gateway tokens for ``session`` under its stored minting organization."""
    from agentcc.models import AgentccAPIKey

    if not key_id:
        return 0, 0
    stored_org_id = str(
        getattr(session, "metering_gateway_organization_id", "") or ""
    ).strip()
    if stored_org_id:
        return metered_tokens(key_id, organization_id=stored_org_id)

    key_org_id = (
        AgentccAPIKey.no_workspace_objects.filter(
            gateway_key_id=key_id,
            deleted=False,
            organization__isnull=False,
        )
        .values_list("organization_id", flat=True)
        .first()
    )
    if key_org_id is not None:
        return metered_tokens(key_id, organization_id=key_org_id)

    candidate_org_ids: list[str] = []
    try:
        org = platform_org()
    except Exception:  # noqa: BLE001 - safe fallback on platform org lookup failure
        org = None
    for raw_org_id in (
        str(getattr(org, "id", "") or "").strip(),
        str(getattr(session, "organization_id", "") or "").strip(),
    ):
        if raw_org_id and raw_org_id not in candidate_org_ids:
            candidate_org_ids.append(raw_org_id)
    total_tokens = 0
    total_rows = 0
    for org_id in candidate_org_ids:
        org_tokens, org_rows = metered_tokens(key_id, organization_id=org_id)
        total_tokens += org_tokens
        total_rows += org_rows
    return total_tokens, total_rows


def settle_episode_usage(
    session_id, hint: Any, *, billable: bool, attempt: int = 1
) -> str:
    """Charge an episode once on the session's usage event id. Returns what was done:
    ``metered``, ``retry``, ``fallback`` or ``settled`` (already)."""
    from simulate.services import rl_sessions

    with transaction.atomic():
        session = (
            RlSession.no_workspace_objects.select_for_update()
            .filter(id=session_id)
            .first()
        )
        if session is None or session.metering_settled_at is not None:
            return "settled"
        key_id = str(session.metering_gateway_key_id or "").strip()
        tokens, rows = _session_metered_tokens(session, key_id)
        if (not rows or tokens <= 0) and attempt < _LAST_ATTEMPT:
            transaction.on_commit(
                lambda: schedule_settle(
                    session_id, hint, billable=billable, attempt=attempt + 1
                )
            )
            return "retry"
        RlSession.no_workspace_objects.filter(id=session.id).update(
            metering_settled_at=timezone.now()
        )
        moves = _server_move_count(session)
        if not rows or tokens <= 0:
            logger.warning(
                "rl_metering_no_gateway_logs",
                session_id=str(session.id),
                metering_key_id=key_id,
                attempts=attempt,
            )
            rl_sessions._emit_episode_usage(
                session,
                hint,
                billable=billable,
                server_move_count=moves,
                server_platform_failure=False,
            )
            return "fallback"
        amount = max(tokens, max(1, moves))
        hinted = hint.get("amount") if isinstance(hint, Mapping) else None
        record = rl_sessions._valid_usage_record(
            session, {**rl_sessions._judge_usage_record(session), "amount": amount}
        )
        logger.info(
            "rl_metering_settled",
            session_id=str(session.id),
            metering_key_id=key_id,
            metered_tokens=tokens,
            log_rows=rows,
            sandbox_amount=hinted,
            charged_amount=amount,
        )
        if record is not None:
            record["metering_source"] = "gateway_ledger"
            record["gateway_request_count"] = rows
            record["gateway_total_tokens"] = tokens
            transaction.on_commit(
                lambda: rl_sessions._emit_usage_event(session=session, record=record)
            )
        return "metered"
