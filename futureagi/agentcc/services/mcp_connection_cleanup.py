"""Durable OAuth cleanup, separate from whether a new sign-in is allowed.

Local revocation happens first. Gateway eviction is a hard reconnect barrier.
Vendor outcomes are independent: confirmed, pending (Disconnect retries it, and
so does the ``agentcc-mcp-vendor-revocations-retry`` schedule), or unconfirmed
(terminal refusal/unsupported, or no answer after ``RETRY_TRIES`` days). The
schedule, and only it, leaves an old grant alone while the vendor could end a
working account with it (``_others_in_use``). A successful replacement sign-in
retries an old pending grant once, then records unconfirmed if it still fails.
Neither terminal outcome retains the old token pair. Receipts contain only
fixed reason codes, never credentials or upstream response text.
"""

import time
from datetime import timedelta

import structlog
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Value
from django.db.models.lookups import Exact
from django.utils import timezone

from agentcc import mcp_features
from agentcc.models.mcp_cleanup_receipt import AgentccMCPCleanupReceipt as Receipt
from agentcc.models.mcp_credential import AgentccMCPCredential as Credential
from agentcc.models.mcp_upstream_oauth import AgentccMCPConnectState
from agentcc.services.credential_manager import encrypt_token
from agentcc.services.mcp_revocation import Revocation
from agentcc.services.mcp_user_credential_lifecycle import lock_identity
from agentcc.services.org_config_writer import lock_org

logger = structlog.get_logger(__name__)

# ``retry_pending``: how many accounts one run asks a vendor about, after how
# many seconds it starts no other, how long an account waits after a try, and
# how many tries of the schedule a silent vendor gets.
RETRY = "retry"
RETRY_ROW_LIMIT = 50
RETRY_BUDGET_SECONDS = 60
RETRY_AFTER = timedelta(hours=20)
RETRY_TRIES = 14
_now = time.monotonic

UNFINISHED = (
    ~Q(status="revoked") | Q(oauth_revoke_pending=True) | Q(gateway_purge_pending=True)
)


def pending(row):
    return row.oauth_revoke_pending or row.gateway_purge_pending


def receipt(row, trigger, step, outcome, reason=""):
    Receipt.objects.create(
        credential=row,
        trigger=trigger,
        step=step,
        outcome=outcome,
        reason=reason,
    )


def mark_revoked(row, *, trigger="disconnect", record=False):
    """Caller holds the identity (personal) or org (shared) and row locks. Persist obligations before any I/O."""
    if row.status != "revoked":
        row.oauth_revoke_pending = True
        row.oauth_revoke_outcome = "pending"
    row.status = "revoked"
    row.gateway_purge_pending = True
    row.save(
        update_fields=[
            "status",
            "oauth_revoke_pending",
            "oauth_revoke_outcome",
            "gateway_purge_pending",
        ]
    )
    if record:
        if row.oauth_revoke_pending:
            receipt(row, trigger, "vendor_revocation", "pending", "recorded")
        receipt(row, trigger, "gateway_purge", "pending", "recorded")


def _vendor_cleanup(row, trigger, *, terminal=False):
    from agentcc.services import mcp_upstream_oauth as connect

    if not row.oauth_revoke_pending:
        return
    result = connect._revoke_upstream(
        row.organization,
        row.server_id,
        row.oauth_issuer,
        row.oauth_client_id,
        row.encrypted_refresh,
        row.encrypted_secret,
        org_only=row.oauth_org_only,
        origin=row.origin,
    )
    # Keep the historical fake seam usable without declaring False confirmed.
    if not isinstance(result, Revocation):
        result = Revocation("pending" if result is False else "confirmed")
    outcome = (
        "unconfirmed" if terminal and result.outcome == "pending" else result.outcome
    )
    row.oauth_revoke_outcome = outcome
    row.oauth_revoke_pending = outcome == "pending"
    if not row.oauth_revoke_pending:
        row.encrypted_refresh = None
        # encrypt_token passes empty strings through; an inert tombstone keeps
        # the vault's encrypted-at-rest invariant without retaining the token.
        row.encrypted_secret = encrypt_token("revoked")
    row.save(
        update_fields=[
            "oauth_revoke_outcome",
            "oauth_revoke_pending",
            "encrypted_refresh",
            "encrypted_secret",
        ]
    )
    receipt(row, trigger, "vendor_revocation", outcome, result.reason)


def finish(org, rows, user_id, *, config_synced=True, end_user_id=None):
    """Retry only outstanding steps, serialised with a replacement sign-in."""
    from agentcc.services import mcp_upstream_oauth as connect

    if not rows:
        return False, True, False
    with transaction.atomic():
        if user_id is None:
            lock_org(org.pk)
        else:
            lock_identity(org.pk, user_id, rows[0].server_id)
        rows = list(
            Credential.objects.select_for_update().filter(
                pk__in=[r.pk for r in rows],
                status="revoked",
            )
        )
        for row in rows:
            _vendor_cleanup(row, "disconnect")
        eviction = [row for row in rows if row.gateway_purge_pending]
        synced = config_synced
        if eviction:
            synced = (
                bool(
                    connect.gateway_credentials.purge(
                        str(org.pk),
                        rows[0].server_id,
                        str(user_id) if user_id else None,
                        **({"end_user_id": end_user_id} if end_user_id else {}),
                        **({"disconnected": True} if user_id or end_user_id else {}),
                    )
                )
                and config_synced
            )
            for row in eviction:
                row.gateway_purge_pending = not synced
                row.save(update_fields=["gateway_purge_pending"])
                receipt(
                    row,
                    "disconnect",
                    "gateway_purge",
                    "confirmed" if synced else "pending",
                    "" if synced else "purge_failed",
                )
        return True, synced, any(pending(row) for row in rows)


def _tries():
    """The vendor was asked; "recorded" is the obligation, not a try."""
    return Receipt.objects.filter(step="vendor_revocation").exclude(reason="recorded")


def _others_in_use():
    """Two conditions on an old account: another one that the vendor may end with
    it works, or is being signed in. Revoking one token may end all that a person
    gave a client (RFC 7009 section 2.1), and with Google all that they gave any
    client of the same project. So the issuer alone is compared, not the client,
    and the old account waits for every other account of the same person or end
    user, in any app and any organization. Who signed in a shared account is not
    certain (another admin may have signed it in again, or it is one company
    login), so within an organization a shared account, old or in use, counts as
    everybody's but the end users': only an Owner or Admin signs it in."""

    def old(scope):
        return Q(Exact(OuterRef("scope"), Value(scope)))

    def same(mode, person, issuer):
        shared, personal = Q(**{mode: "shared"}), Q(**{mode: "user"})
        return Q(**{issuer: OuterRef("oauth_issuer")}) & (
            Q(**{person: OuterRef("created_by")})
            | Q(end_user=OuterRef("end_user"))
            | Q(organization=OuterRef("organization"))
            & (shared & ~old("end_user") | personal & old("shared"))
        )

    return (
        Exists(
            Credential.objects.filter(
                same("scope", "created_by", "oauth_issuer"),
                kind="oauth",
                status="active",
            )
        ),
        Exists(
            AgentccMCPConnectState.objects.filter(
                same("mode", "user", "issuer"),
                expires_at__gt=timezone.now(),
            )
        ),
    )


def _due():
    lately = _tries().filter(
        credential=OuterRef("pk"), created_at__gt=timezone.now() - RETRY_AFTER
    )
    works, under_way = _others_in_use()
    return Credential.objects.filter(
        ~Exists(lately),
        ~works,
        ~under_way,
        status="revoked",
        oauth_revoke_pending=True,
    )


def retry_pending() -> dict[str, int]:
    """One run of the schedule: ask the vendors to revoke what is still pending.

    Removing an app only records that, so its vendor is asked here first. Later
    tries are a day apart, and the last one ends the obligation as a new sign-in
    does (``supersede``). An account that the vendor could end with the old one
    holds it back (``_others_in_use``). In random order, so that rows that fail
    cannot hold up the others. Each row under its own lock alone; one that
    Disconnect holds is left to it. The gateway is not asked: an eviction could
    hit a later sign-in."""
    result = dict.fromkeys(
        ("asked", "confirmed", "unconfirmed", "pending", "failed"), 0
    )
    if not mcp_features.enabled(mcp_features.UPSTREAM_OAUTH):
        return result
    deadline = _now() + RETRY_BUDGET_SECONDS
    due = list(_due().order_by("?").values_list("pk", flat=True)[:RETRY_ROW_LIMIT])
    for pk in due:
        if _now() >= deadline:
            break
        try:
            with transaction.atomic():
                row = _due().select_for_update(skip_locked=True).filter(pk=pk).first()
                if row is None:
                    continue
                result["asked"] += 1
                tried = _tries().filter(credential=row, trigger=RETRY).count()
                _vendor_cleanup(row, RETRY, terminal=tried + 1 >= RETRY_TRIES)
            result[row.oauth_revoke_outcome] += 1
        except Exception:
            # Counted as a try, which the rollback took away: it waits its day too.
            receipt(Credential(pk=pk), RETRY, "vendor_revocation", "pending", "failed")
            result["failed"] += 1
            logger.exception(
                "mcp_vendor_revocation_retry_failed", credential_id=str(pk)
            )
    return result


def disconnect_user(org, user, server_id):
    from agentcc.services import mcp_oauth_cancellation

    with transaction.atomic():
        lock_org(org.pk)
        lock_identity(org.pk, user.pk, server_id)
        mcp_oauth_cancellation.cancel(org.pk, user.pk, server_id)
        rows = list(
            Credential.objects.select_for_update()
            .filter(
                organization=org,
                server_id=server_id,
                scope="user",
                user=user,
                kind="oauth",
            )
            .filter(UNFINISHED)
        )
        AgentccMCPConnectState.objects.filter(
            organization=org,
            user=user,
            server_id=server_id,
            mode="user",
        ).delete()
        for row in rows:
            mark_revoked(row)
    return finish(org, rows, user.pk)


def supersede(org_id, user_id, server_id):
    """Caller holds the identity lock; a new grant never inherits vendor cleanup."""
    from agentcc.services.mcp_upstream_oauth import ConnectRefused

    rows = Credential.objects.select_for_update().filter(
        organization_id=org_id,
        user_id=user_id,
        scope="user",
        server_id=server_id,
        kind="oauth",
    )
    if rows.filter(gateway_purge_pending=True).exists():
        raise ConnectRefused(
            "cleanup_pending", "retry gateway eviction before connecting", 409
        )
    for row in rows.filter(status="revoked", oauth_revoke_pending=True):
        _vendor_cleanup(row, "superseded", terminal=True)


REVOCATION_NOT_SUPPORTED = "revocation_not_supported"


def revocation_outcome(row):
    """Derive the API ``upstream_revocation`` outcome for a credential row.

    Zero-migration read-time mapping: when ``oauth_revoke_outcome`` is
    ``"unconfirmed"`` and the latest vendor revocation receipt records
    ``reason="unsupported"``, report ``"revocation_not_supported"``.
    """
    if row is None:
        return None
    outcome = row.oauth_revoke_outcome or None
    if outcome != "unconfirmed":
        return outcome
    reason = (
        Receipt.objects.filter(
            credential=row,
            step="vendor_revocation",
            outcome="unconfirmed",
        )
        .order_by("-created_at")
        .values_list("reason", flat=True)
        .first()
    )
    if reason == "unsupported":
        return REVOCATION_NOT_SUPPORTED
    return outcome


def upstream_outcome(org, user, server_id, mode="user"):
    row = (
        Credential.objects.filter(
            organization=org,
            user=user if mode == "user" else None,
            scope=mode,
            server_id=server_id,
            kind="oauth",
        )
        .order_by("-created_at")
        .first()
    )
    return revocation_outcome(row)
