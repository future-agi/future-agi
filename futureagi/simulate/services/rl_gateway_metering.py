"""Meter an RL episode on the gateway, not on what its sandbox says it used.

Each session's sandbox gets its own AgentCC key, minted at boot in the platform's own
organization (which holds the simulator's provider), and every simulator, harness and judge
call of the episode goes through it. When the episode finishes, its charge waits for the
gateway's log flush and is then the tokens the gateway logged on that key. The sandbox's own
usage record is only a hint: a built environment's handler can rewrite it, so it never lowers
the metered amount. It is used only when the platform cannot meter (no platform organization,
two different gateways) or the gateway logged nothing.

The key id is kept on the session (``RlSession.metering_gateway_key_id``), never in a process
or a cache, so the sweep can revoke it and the settle can read the logs after a restart. The
raw key is handed to the sandbox and never logged, stored or returned.
"""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import F, Q, Sum
from django.db.models.functions import Greatest
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone

from agentcc.services.key_metadata import (
    KEY_BILLING_METADATA,
    PLATFORM_FUNDED_BILLING,
)
from agentcc.services.key_metadata import (
    RL_SESSION_METERING_PURPOSE as METERING_PURPOSE,
)
from simulate.models import RlSession

logger = structlog.get_logger(__name__)

DEFAULT_SETTLE_DELAY_SECONDS = 120
# Ended sessions whose key the sweep revokes in one pass.
_REVOKE_BATCH = 100
# The revoke pass's share of the sweep activity's 300 seconds.
_REVOKE_SECONDS = 60
# Settle attempts: the first after the delay, the last after twice the delay.
_LAST_ATTEMPT = 2
# Bounded expiry for session metering keys (within the gateway's 24h platform_sandbox cap).
_MAX_METERING_KEY_TTL_SECONDS = 23 * 3600
_METERING_KEY_TTL_BUFFER_SECONDS = 3600
_GATEWAY_PROBE_TIMEOUT = httpx.Timeout(connect=2.0, read=5.0, write=2.0, pool=2.0)
# Grace window before unattached metering keys are treated as orphaned by the sweep.
_ORPHAN_KEY_GRACE_SECONDS = 120
_KEY_GONE_CODES = frozenset({"key_not_held_tombstoned"})


# --- which organization meters ------------------------------------------------------------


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


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _sandbox_gateway_url() -> str:
    return str(os.environ.get("ALK_HOSTED_AGENTCC_BASE_URL") or "").strip()


def _public_gateway_url() -> str:
    return str(
        os.environ.get("AGENTCC_GATEWAY_PUBLIC_URL")
        or getattr(settings, "AGENTCC_GATEWAY_PUBLIC_URL", "")
        or ""
    ).strip()


def _models_probe_url(sandbox_url: str) -> str:
    base = sandbox_url.strip().rstrip("/")
    if not base:
        return ""
    try:
        parsed = urlsplit(base)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    if parsed.path.rstrip("/").endswith("/v1"):
        return f"{base}/models"
    return f"{base}/v1/models"


def _sandbox_gateway_recognizes_key(sandbox_url: str, raw_key: str) -> bool:
    """Confirm that ``sandbox_url`` authenticates ``raw_key`` on ``GET /v1/models``."""
    probe_url = _models_probe_url(sandbox_url)
    if not probe_url or not raw_key:
        return False
    try:
        response = httpx.get(
            probe_url,
            headers={"Authorization": f"Bearer {raw_key}"},
            timeout=_GATEWAY_PROBE_TIMEOUT,
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "rl_metering_gateway_probe_failed",
            sandbox_host=_host(sandbox_url),
            error_class=type(exc).__name__,
        )
        return False
    return response.status_code == 200


def gateways_match() -> bool:
    """Whether the sandbox URL host matches the configured internal or public
    host of this deployment's gateway without requiring a live key probe."""
    from agentcc.services import gateway_client

    sandbox_url = _sandbox_gateway_url()
    admin_url = str(gateway_client.AGENTCC_GATEWAY_INTERNAL_URL or "").strip()
    if not (sandbox_url and admin_url):
        return True
    sandbox_host = _host(sandbox_url)
    if not sandbox_host:
        return False
    if sandbox_host == _host(admin_url):
        return True
    public_url = _public_gateway_url()
    return bool(public_url and sandbox_host == _host(public_url))


def _metering_key_expires_at() -> datetime:
    """Bounded expiry for a session metering key within the gateway's 24h limit."""
    from simulate.services.rl_sessions import _session_ttl_seconds

    ttl = max(
        60,
        min(
            int(_session_ttl_seconds()) + _METERING_KEY_TTL_BUFFER_SECONDS,
            _MAX_METERING_KEY_TTL_SECONDS,
        ),
    )
    return timezone.now() + timedelta(seconds=ttl)


def session_models(simulator_env: Mapping[str, str]) -> list[str]:
    """The models a session's sandbox calls: the simulated caller and its fallbacks, the
    harness, and the judge (the hosted AgentCC model)."""
    names = [
        simulator_env.get("SIMULATOR_LLM_MODEL"),
        *str(simulator_env.get("SIMULATOR_LLM_FALLBACK_MODELS") or "").split(","),
        simulator_env.get("ALK_HARNESS_MODEL"),
        os.environ.get("ALK_HOSTED_AGENTCC_MODEL") or "vertex_ai/gemini-3.7-flash",
    ]
    models: list[str] = []
    for name in names:
        name = str(name or "").strip()
        if name and name not in models:
            models.append(name)
    return models


# --- minting and revoking the session's key -----------------------------------------------


def bind_session_key(
    session: RlSession, simulator_env: dict[str, str]
) -> dict[str, str]:
    """Mint the session's own gateway key in the platform's organization and put it in the
    sandbox's simulator material in place of the shared platform key. Its id is recorded on
    the session. Anything that stops it leaves the material as it is (today's shared key and
    the sandbox's own usage record) with one warning."""
    from agentcc.services.auth_bridge import provision_key

    def fallback(reason: str, **extra: Any) -> dict[str, str]:
        logger.warning(
            "rl_metering_key_not_minted",
            session_id=str(session.id),
            reason=reason,
            **extra,
        )
        return simulator_env

    try:
        org = platform_org()
    except Exception as exc:  # noqa: BLE001 - non-DB tests or transient DB lookup failures fall back safely
        return fallback("platform_org_unavailable", error_class=type(exc).__name__)
    if org is None:
        return fallback("no_platform_org")
    if str(org.id) == str(session.organization_id):
        # The platform training on itself: its own key would be billed to itself.
        return fallback("platform_org_session")
    needs_gateway_probe = not gateways_match()
    sandbox_url = _sandbox_gateway_url()
    if needs_gateway_probe and not _models_probe_url(sandbox_url):
        return fallback("gateway_url_mismatch")
    try:
        api_key, raw_key = provision_key(
            name=f"rl-session-{session.id}",
            owner=METERING_PURPOSE,
            models=session_models(simulator_env),
            metadata={
                "purpose": METERING_PURPOSE,
                "rl_session_id": str(session.id),
                "ephemeral": "true",
            },
            organization=org,
            expires_at=_metering_key_expires_at(),
            service_user_id=f"rl-session:{session.id}",
            server_metadata={KEY_BILLING_METADATA: PLATFORM_FUNDED_BILLING},
            key_type="platform_sandbox",
        )
    except Exception as exc:  # noqa: BLE001 - gateway outage falls back to shared key without breaking boot
        return fallback("mint_failed", error_class=type(exc).__name__)
    if not raw_key:
        _revoke(api_key)
        return fallback("mint_returned_no_key")
    if needs_gateway_probe and not _sandbox_gateway_recognizes_key(
        sandbox_url, raw_key
    ):
        _revoke(api_key)
        return fallback("gateway_url_mismatch")
    # A boot retried after its sandbox was deleted binds a new key in place of the one that
    # sandbox held, which is revoked. Compare-and-set: of two boots racing, one key is bound.
    previous = (
        RlSession.no_workspace_objects.filter(id=session.id)
        .values_list("metering_gateway_key_id", flat=True)
        .first()
    )
    bound = RlSession.no_workspace_objects.filter(
        id=session.id, metering_gateway_key_id=previous or ""
    ).update(metering_gateway_key_id=api_key.gateway_key_id)
    if not bound:
        _revoke(api_key)
        return fallback("bind_raced")
    if previous:
        for old in _live_metering_keys([previous]):
            _revoke(old)
    session.metering_gateway_key_id = api_key.gateway_key_id
    logger.info(
        "rl_metering_key_minted",
        session_id=str(session.id),
        metering_key_id=api_key.gateway_key_id,
        organization_id=str(org.id),
    )
    return {
        **simulator_env,
        "AGENTCC_API_KEY": raw_key,
        "ALK_CLAUDE_GATEWAY_API_KEY": raw_key,
    }


def _revoke_gateway_key_id(gateway_key_id: str) -> bool:
    """Revoke ``gateway_key_id`` directly on the gateway."""
    from agentcc.services.gateway_client import GatewayClientError, get_gateway_client

    try:
        get_gateway_client().revoke_key(gateway_key_id)
    except GatewayClientError as exc:
        status_code = getattr(exc, "status_code", None)
        error_code = getattr(exc, "error_code", None)
        if status_code == 404 or (status_code == 503 and error_code in _KEY_GONE_CODES):
            return True
        logger.warning(
            "rl_metering_key_revoke_failed",
            metering_key_id=gateway_key_id,
            error_class=type(exc).__name__,
        )
        return False
    except Exception as exc:  # noqa: BLE001 - retry failed revokes on subsequent sweep
        logger.warning(
            "rl_metering_key_revoke_failed",
            metering_key_id=gateway_key_id,
            error_class=type(exc).__name__,
        )
        return False
    return True


def _revoke(api_key) -> bool:
    """Revoke on the gateway, then mark the row revoked. A gateway failure leaves the row
    active, so the next sweep tries again."""
    from agentcc.models import AgentccAPIKey

    if not _revoke_gateway_key_id(api_key.gateway_key_id):
        return False
    AgentccAPIKey.no_workspace_objects.filter(id=api_key.id).update(
        status=AgentccAPIKey.REVOKED, updated_at=timezone.now()
    )
    return True


def _live_metering_keys(key_ids: Iterable[str]):
    from agentcc.models import AgentccAPIKey

    return AgentccAPIKey.no_workspace_objects.filter(
        gateway_key_id__in=[k for k in key_ids if k],
        status=AgentccAPIKey.ACTIVE,
        metadata__purpose=METERING_PURPOSE,
    )


def revoke_session_key(session_id) -> bool:
    """Revoke an ended session's metering key, if it still has a live one. Idempotent. The
    id stays on the session for the settle."""
    key_id = (
        RlSession.no_workspace_objects.filter(id=session_id)
        .values_list("metering_gateway_key_id", flat=True)
        .first()
    )
    if not key_id:
        return True
    return all(_revoke(key) for key in _live_metering_keys([key_id]))


def revoke_ended_session_keys(terminal_states) -> tuple[int, int]:
    """The sweep's part: revoke every ended or orphaned session's key still live.
    Returns how many were revoked and how many failed (tried again next sweep).

    Read from the live metering keys, which revoking empties, never from every ended session
    ever. A failed revoke goes to the back of the queue, so keys that keep failing never hold
    back newer ones, and the pass stops at its time budget so the sweep's own work still runs.
    """
    from agentcc.models import AgentccAPIKey

    now = timezone.now()
    live = AgentccAPIKey.no_workspace_objects.filter(
        status=AgentccAPIKey.ACTIVE, metadata__purpose=METERING_PURPOSE
    )
    ended = RlSession.no_workspace_objects.filter(
        state__in=terminal_states,
        metering_gateway_key_id__in=live.values("gateway_key_id"),
    ).values("metering_gateway_key_id")
    active_sessions = (
        RlSession.no_workspace_objects.exclude(state__in=terminal_states)
        .exclude(metering_gateway_key_id="")
        .values("metering_gateway_key_id")
    )
    due = live.filter(
        Q(gateway_key_id__in=ended)
        | (
            (
                Q(expires_at__lte=now)
                | Q(created_at__lte=now - timedelta(seconds=_ORPHAN_KEY_GRACE_SECONDS))
            )
            & ~Q(gateway_key_id__in=active_sessions)
        )
    )
    revoked = failed = 0
    deadline = time.monotonic() + _REVOKE_SECONDS
    for key in due.order_by("updated_at")[:_REVOKE_BATCH]:
        if time.monotonic() >= deadline:
            break
        if _revoke(key):
            revoked += 1
        else:
            failed += 1
            AgentccAPIKey.no_workspace_objects.filter(id=key.id).update(
                updated_at=timezone.now()
            )
    return revoked, failed


def retire_metering_keys(
    key_ids: Iterable[str],
    *,
    session_key_pairs: Iterable[tuple[str, str]] = (),
    direct_key_ids: Iterable[str] = (),
) -> tuple[int, int]:
    """Revoke RL session metering keys collected before an organization is erased.

    Active ``AgentccAPIKey`` rows whose gateway revocation fails are marked
    expired so the periodic sweep retries them after the erased sessions are gone.
    """
    from agentcc.models import AgentccAPIKey
    from simulate.services import rl_sessions
    from simulate.services.sandbox_ephemeral_key import revoke_ephemeral_sandbox_key

    unique_key_ids = [kid for kid in dict.fromkeys(key_ids) if kid]
    revoked = failed = 0
    handled_db_ids: set[str] = set()
    now = timezone.now()

    for key in _live_metering_keys(unique_key_ids):
        handled_db_ids.add(key.gateway_key_id)
        if _revoke(key):
            revoked += 1
        else:
            failed += 1
            AgentccAPIKey.no_workspace_objects.filter(id=key.id).update(
                expires_at=now, updated_at=now
            )

    for kid in dict.fromkeys(direct_key_ids):
        if kid and kid not in handled_db_ids:
            if _revoke_gateway_key_id(kid):
                revoked += 1
            else:
                failed += 1

    seen_sessions: set[str] = set()
    for sid, kid in session_key_pairs:
        if not sid or sid in seen_sessions:
            continue
        seen_sessions.add(sid)
        run_id = rl_sessions._rl_gateway_run_id(sid)
        ephemeral_key_id = kid if kid and kid not in handled_db_ids else None
        try:
            revoke_ephemeral_sandbox_key(run_id, key_id=ephemeral_key_id)
        except Exception:  # noqa: BLE001 - best-effort cleanup after org erasure
            logger.warning("rl_metering_ephemeral_retire_failed", session_id=sid)
        rl_sessions._forget_rl_gateway_key_id(sid)

    return revoked, failed


@receiver(
    pre_delete,
    sender="accounts.Organization",
    dispatch_uid="simulate_retire_organization_rl_metering_keys",
)
def retire_organization_rl_metering_keys(
    sender: Any, instance: Any, using: str, **kwargs: Any
) -> None:
    """Retire active RL session metering keys after an organization erase commits."""
    org_id = getattr(instance, "pk", None)
    if not org_id:
        return
    from agentcc.models import AgentccAPIKey

    rows = list(
        RlSession._base_manager.using(using)
        .filter(organization_id=org_id)
        .values_list("id", "metering_gateway_key_id")
    )
    session_key_pairs = [(str(sid), str(kid or "")) for sid, kid in rows]
    key_ids = [kid for _, kid in session_key_pairs if kid]
    direct_key_ids = [
        str(kid)
        for kid in AgentccAPIKey._base_manager.using(using)
        .filter(
            organization_id=org_id,
            status=AgentccAPIKey.ACTIVE,
            metadata__purpose=METERING_PURPOSE,
        )
        .values_list("gateway_key_id", flat=True)
        if kid
    ]
    if not key_ids and not session_key_pairs and not direct_key_ids:
        return
    transaction.on_commit(
        lambda: retire_metering_keys(
            key_ids,
            session_key_pairs=session_key_pairs,
            direct_key_ids=direct_key_ids,
        ),
        using=using,
        robust=True,
    )


# --- settling a finished episode ----------------------------------------------------------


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
    """Settle the episode once the gateway has flushed its logs: after the delay, and the
    retry after twice it."""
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
    """Schedule the settle; if the workflow cannot be started, charge the sandbox's record
    now rather than never, and mark the session settled so a settle that did start (a
    dispatch that timed out after starting) charges nothing more."""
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
    owning platform organization so usage from other organizations or keys is
    never attributed to this episode.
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
    """Read metered gateway tokens for ``session`` across persistent or ephemeral keys."""
    from agentcc.models import AgentccAPIKey
    from simulate.services import rl_sessions

    if not key_id:
        return 0, 0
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

    cached_key_id, cached_org_id = rl_sessions._lookup_rl_gateway_key(session.id)
    candidate_org_ids: list[str] = []
    if cached_key_id == key_id and cached_org_id:
        candidate_org_ids.append(cached_org_id)
    try:
        org = platform_org()
    except Exception:  # noqa: BLE001 - safe fallback on platform org lookup failure
        org = None
    for raw_org_id in (
        str(getattr(org, "id", "") or "").strip(),
        str(session.organization_id or "").strip(),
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
    """Charge a finished episode once, on the session's usage event id. Returns what was done:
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
        key_id = (
            session.metering_gateway_key_id
            or rl_sessions._lookup_rl_gateway_key_id(session.id)
            or ""
        )
        tokens, rows = _session_metered_tokens(session, key_id)
        if not rows and attempt < _LAST_ATTEMPT:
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
        if not rows:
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
