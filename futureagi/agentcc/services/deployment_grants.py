"""Per-deployment gateway grants for Omega EE (FA-1).

EE exchanges a live agent key of a workspace (the parent) for a grant: a
gateway key of its own with the reserved ``scopes`` metadata ``models``, the
workspace's spend cap as a ceiling, a lifetime of at most 7 days, and the
deployment it is for. The grant is minted only from EE's deployment start and
only by EE's per-org service credential (never a person's session).

- Mint: idempotent on the ``Idempotency-Key`` header over the full input
  identity. A replay with the same input is 409
  ``agent_key_exchange_replayed`` (never the secret); the same key with
  another input is 422 ``idempotency_key_reused``. The answer is read from
  the stored row.
- Revoke: revokes the grant's gateway key through the normal path; the
  gateway's key sync picks it up within 60 seconds. Revoking the parent
  revokes its grants in the same transaction (``revoke_grants_of``). Rotating
  its secret ends them together with the old secret (``secret_rotated``).
- Expiry: a grant never outlives its parent. An earlier expiry on the parent
  shortens its live grants in the same transaction (``key_expiry_changed``).
- Grants do not count toward ``agent_key_cap_reached`` (FA-4 adds their caps)
  and carry the grant budget (cap in dollars, period "grant", FA-3).

Known limits:

- A bulk ``QuerySet.update()`` of a key, a grant or a workspace does not run this
  cascade: the caller calls ``revoke_org_grants`` / ``revoke_workspace_grants``
  itself.
- ``spend_cap_micros`` is optional: absent, it is the workspace's cap, and a
  larger value is lowered to that cap.
- The views do not use ``@validated_request``; ``parse_request`` and
  ``parse_revoke`` here do the validation.
- A grant key stays assigned to its adopter (see ``adopt_parent``) after the
  adopter leaves the org. Grant keys already made are not reassigned, and new
  mints from that parent fail closed, 409 ``parent_key_unowned``, until an
  Owner or Admin adopts the parent again. Adopting a revoked, deleted or
  expired parent is 409 ``parent_key_not_live``, with nothing written.
- ``middleware_ee_agent_key`` answers ``key_scope_denied`` only for keys bound
  to EE; a grant key that is not EE-bound is not covered by that answer.
- The console owner can still PATCH a grant key's name, ``allowed_models`` and
  ``allowed_providers``; they cannot widen its scope, budget or expiry.
- ``budget_period`` "grant" is read by the gateway only after the FA-3 gateway
  change, so that change must ship together with this one.
- A replay of a mint that names another workspace is 409
  (``agent_key_exchange_replayed``), not 403 (#6451 C5).

Lock order (FA-1 r3). Every path that takes more than one of these locks takes
them in this order, skips the ones it does not need, and never goes back:

  1. the org lock (``lock_org``)
  2. the workspace row
  3. the parent agent key's row
  4. the grant row(s), several in primary-key order
  5. the grant's own key row

The mint takes 1, 2, 3 (then creates 5). The workspace-deactivate cascade
takes 2, then 4, then 5. The parent revoke and rotation take 3, then 4, then 5
(through ``revoke_grants_of``), and so does an expiry edit of the parent
(``key_expiry_changed``; an edit of a grant key takes 4 then 5). EE's DELETE (``revoke``), the credential
revoke and retire cascades (``revoke_org_grants``, 1, 4, 5) and the console
revoke of a grant key (``lock_grant_of`` first, then the key's row:
``auth_bridge.revoke_key`` and ``retire_key``, the key sync, Django admin and
``retirement_733``) take 4 then 5.
"""

import hashlib
import hmac
import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import httpx
import structlog
from django.db import router, transaction
from django.db.models import BigIntegerField, Count, Exists, OuterRef, Q, Sum
from django.db.models.functions import Cast, TruncDate
from django.utils import timezone

from accounts.models.audit_log import AuditScope
from accounts.models.workspace import Workspace
from agentcc.models import AgentccAPIKey, AgentccSpendLedger
from agentcc.models.deployment_grant import (
    DEPLOYMENT_ID_PATTERN,
    GRANT_SCOPES,
    AgentccDeploymentGrant,
)
from agentcc.models.mcp_service_provisioning import (
    AgentccEEAgentKey,
    AgentccEEServiceCredential,
)
from agentcc.services import auth_bridge, ee_agent_key_policy
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from agentcc.services.gateway_membership import live_gateway_memberships
from agentcc.services.key_notices import GATEWAY_KEY_NOTICE_TIMEOUT
from agentcc.services.org_config_writer import lock_org
from agentcc.services.retention import spend_request_logs
from tfc.utils.audit import log_audit

logger = structlog.get_logger(__name__)

EE_OWNER = "omega-ee"
MAX_TTL = timedelta(days=7)
# Input bounds, checked before anything is made. A ttl above MAX_TTL is still
# lowered to it (a long ttl is not an error); this only bounds what a datetime
# can hold. revision is a 32-bit column, spend_cap_micros a 64-bit one.
MAX_TTL_REQUEST_SECONDS = 10 * 365 * 86400
MAX_REVISION = 2**31 - 1
MAX_SPEND_CAP_MICROS = 2**63 - 1
# FA-4: the live-grant caps, one place to change them. Live: not revoked and
# not expired.
GRANT_CAP_PER_DEPLOYMENT = 16
GRANT_POOL_PER_ORG = 256
# After a commit, the revokes of ended grants are sent one by one for at most
# this long, plus the call that is out (GATEWAY_KEY_NOTICE_TIMEOUT): the request
# behind them may hold a secret that is shown once. ``key_notices.sweep`` sends
# the rest.
REVOKE_SEND_SECONDS = 5
MICROS_PER_USD = 1_000_000
HEADER = "Idempotency-Key"
GATEWAY_SCOPES = [GRANT_SCOPES]
# The reserved budget period of a grant key: its cap over the grant's whole
# life (the gateway's keyscope reads it, FA-3).
BUDGET_PERIOD_GRANT = "grant"

CODE_SUBJECT_INVALID = "subject_invalid"
CODE_PARENT_INVALID = "parent_key_invalid"
CODE_REPLAYED = "agent_key_exchange_replayed"
CODE_REUSED = "idempotency_key_reused"
CODE_GRANT_CAP = "grant_cap_reached"
CODE_SUBJECT_MISMATCH = "subject_mismatch"

# FA-5: the closed reasons EE may revoke a grant for. A lifecycle reason names
# the grant's subject (deployment, and revision when the grant has one) and
# the stored subject must match; the other two carry no subject and are
# checked only by binding.
LIFECYCLE_REASONS = (
    "deployment_superseded",
    "deployment_stopped",
    "deployment_start_discarded",
)
SUBJECTLESS_REASONS = ("grant_rejected", "uncertain_orphan")
EE_REVOKE_REASONS = (*LIFECYCLE_REASONS, *SUBJECTLESS_REASONS)
# Internal reasons: what a cascade records. EE never sends them.
REASON_PARENT_REVOKED = "parent_revoked"
REASON_CREDENTIAL_REVOKED = "credential_revoked"
REASON_WORKSPACE_INACTIVE = "workspace_inactive"
REASON_KEY_REVOKED = "key_revoked"
REVOKE_FIELDS = frozenset({"reason", "deployment", "revision"})
CODE_KEY_INVALID = "idempotency_key_invalid"

AUDIT_GRANT_MINTED = "agentcc.ee_deployment_grant.minted"
AUDIT_GRANT_REPLAYED = "agentcc.ee_deployment_grant.mint_replayed"
AUDIT_GRANT_REVOKED = "agentcc.ee_deployment_grant.revoked"
AUDIT_PARENT_ADOPTED = "agentcc.ee_deployment_grant.parent_adopted"

IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{8,200}$")
KEY_MISSING = (
    "Send an Idempotency-Key header (8 to 200 characters: letters, digits and "
    ". _ : -) that EE stores before the exchange and sends again on a retry."
)
SUBJECT_MISSING = "deployment is required."
SUBJECT_MALFORMED = (
    "deployment must be 1 to 200 characters: letters, digits and . _ : / - only."
)
PARENT_INVALID = (
    "The parent key must be a live, unrevoked Omega EE agent key of this "
    "organization's workspace."
)
REPLAYED = (
    "An exchange with this Idempotency-Key already made the grant named here. "
    "Its key is never shown again: revoke the grant, then exchange with a new "
    "Idempotency-Key."
)
REUSED = (
    "This Idempotency-Key was used with a different exchange request. Send a "
    "new Idempotency-Key for a new exchange."
)
CAP_UNAVAILABLE = "The workspace's spend cap is zero, so no grant can be minted for it."
PARENT_UNOWNED = (
    "This agent key has no live person who owns it, so no grant can be made "
    "from it. An organization Owner or Admin can adopt it first."
)
PARENT_OWNED = "This agent key already has a live owner."
PARENT_NOT_LIVE_CODE = "parent_key_not_live"
PARENT_NOT_LIVE = (
    "This agent key is revoked, deleted or expired, so it cannot be adopted."
)
GATEWAY_UNREACHABLE = (
    "The gateway could not be reached, so no grant was made. Exchange again."
)
REVOKE_NOT_SYNCED = (
    "The grant is revoked here, but the gateway has not confirmed it. Revoke "
    "again to retry; the gateway's key sync also picks it up."
)
GRANT_FIELDS = frozenset(
    {
        "deployment",
        "revision",
        "spend_cap_micros",
        "ttl_seconds",
        "workspace",
        "gateway_scopes",
    }
)
SCOPES_INVALID = 'gateway_scopes, if present, must be exactly ["models"].'


class GrantError(Exception):
    def __init__(self, status: int, code: str, message: str, extra=None, attr=""):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra
        self.attr = attr


@dataclass(frozen=True)
class GrantRequest:
    deployment: str
    revision: int | None
    spend_cap_micros: int | None
    ttl_seconds: int | None
    workspace: str | None


# --- Input -------------------------------------------------------------------


def parse_idempotency_key(raw) -> str:
    value = (raw or "").strip(" \t") if isinstance(raw, str) else ""
    if not value:
        raise GrantError(400, CODE_KEY_INVALID, KEY_MISSING)
    if not IDEMPOTENCY_KEY.fullmatch(value):
        raise GrantError(400, CODE_KEY_INVALID, KEY_MISSING)
    return value


def _positive_int(body: dict, name: str, maximum: int):
    value = body.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise GrantError(
            400, "invalid", f"{name} must be a positive integer.", attr=name
        )
    if value > maximum:
        raise GrantError(
            400, "invalid", f"{name} must be at most {maximum}.", attr=name
        )
    return value


def parse_request(body: Any) -> GrantRequest:
    """The mint's body; 400 ``subject_invalid`` for a missing or malformed
    deployment, 400 ``invalid`` for anything else wrong."""
    if not isinstance(body, dict):
        raise GrantError(400, "invalid", "The request body must be a JSON object.")
    unknown = sorted(set(body) - GRANT_FIELDS)
    if unknown:
        raise GrantError(400, "invalid", f"Unknown field: {unknown[0]}.")
    if "gateway_scopes" in body and body["gateway_scopes"] != GATEWAY_SCOPES:
        raise GrantError(400, "invalid", SCOPES_INVALID)
    deployment = body.get("deployment")
    if deployment is None or deployment == "":
        raise GrantError(400, CODE_SUBJECT_INVALID, SUBJECT_MISSING)
    if not isinstance(deployment, str) or not DEPLOYMENT_ID_PATTERN.fullmatch(
        deployment
    ):
        raise GrantError(400, CODE_SUBJECT_INVALID, SUBJECT_MALFORMED)
    workspace = body.get("workspace")
    if workspace is not None and not isinstance(workspace, str):
        raise GrantError(400, "invalid", "workspace must be a workspace id.")
    return GrantRequest(
        deployment=deployment,
        revision=_positive_int(body, "revision", MAX_REVISION),
        spend_cap_micros=_positive_int(body, "spend_cap_micros", MAX_SPEND_CAP_MICROS),
        ttl_seconds=_positive_int(body, "ttl_seconds", MAX_TTL_REQUEST_SECONDS),
        workspace=workspace,
    )


def request_sha256(parent: AgentccAPIKey, req: GrantRequest) -> str:
    """The hash of the full input identity of an exchange."""
    canonical = json.dumps(
        {
            "parent": parent.gateway_key_id,
            "deployment": req.deployment,
            "revision": req.revision,
            "spend_cap_micros": req.spend_cap_micros,
            "ttl_seconds": req.ttl_seconds,
            "workspace": req.workspace.lower() if req.workspace else None,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def budget_usd(spend_cap_micros: int) -> str:
    """The cap in dollars as an exact decimal string: 50000000 is "50",
    1234567 is "1.234567"."""
    return format(Decimal(spend_cap_micros).scaleb(-6).normalize(), "f")


def server_owned_metadata(spend_cap_micros: int) -> dict:
    """The reserved entries a grant key carries at the gateway: its scope and
    its budget. Derived from the grant row each time, never from the key's
    stored metadata."""
    return {
        ee_agent_key_policy.META_SCOPES: GRANT_SCOPES,
        ee_agent_key_policy.META_BUDGET_LIMIT_USD: budget_usd(spend_cap_micros),
        ee_agent_key_policy.META_BUDGET_PERIOD: BUDGET_PERIOD_GRANT,
    }


def key_sha256(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


# --- The parent --------------------------------------------------------------


def parent_binding(
    org,
    parent_id: str,
    *,
    live: bool,
    unknown_is_invalid: bool = False,
    lock: bool = False,
) -> AgentccEEAgentKey:
    """The EE agent-key binding of ``parent_id`` in ``org``: 404 when the org
    has no such agent key; with ``live``, 403 ``parent_key_invalid`` unless it
    is active, unexpired and its workspace is active."""
    bindings = AgentccEEAgentKey.objects.select_related("api_key", "workspace")
    if lock and isinstance(parent_id, str) and 0 < len(parent_id) <= 255:
        # Lock order 2, before the parent's row (3): the workspace's row, so
        # that a deactivation of the workspace waits for this mint (and then
        # cascades to its grant), and a mint that lost the race re-reads
        # is_active below, under the lock, and is refused. The workspace id
        # comes from an unlocked read; the binding itself never moves.
        workspace_id = (
            AgentccEEAgentKey.objects.filter(
                organization=org,
                api_key__gateway_key_id=parent_id,
                api_key__deleted=False,
            )
            .values_list("workspace_id", flat=True)
            .first()
        )
        if workspace_id is not None:
            list(
                Workspace._base_manager.select_for_update(no_key=True)
                .filter(pk=workspace_id)
                .values_list("pk", flat=True)
            )
    if lock:
        # The parent's row, so that a revoke of the parent (which updates that
        # row before it cascades to the grants) waits for this mint to commit
        # and then sees its grant, and a mint that lost the race sees the
        # revoked parent. Only the key's row is locked.
        bindings = bindings.select_for_update(of=("api_key",))
    binding = (
        bindings.filter(
            organization=org,
            api_key__gateway_key_id=parent_id,
            api_key__deleted=False,
        ).first()
        if isinstance(parent_id, str) and 0 < len(parent_id) <= 255
        else None
    )
    if binding is None:
        if live or unknown_is_invalid:
            raise GrantError(403, CODE_PARENT_INVALID, PARENT_INVALID)
        raise GrantError(404, "not_found", "Not found.")
    if live:
        key = binding.api_key
        if (
            key.status != AgentccAPIKey.ACTIVE
            or (key.expires_at is not None and key.expires_at <= timezone.now())
            or not binding.workspace.is_active
        ):
            raise GrantError(403, CODE_PARENT_INVALID, PARENT_INVALID)
    return binding


def _check_workspace(binding: AgentccEEAgentKey, requested: str | None):
    """A request that names a workspace must name the parent's own."""
    if requested is not None and requested.lower() != str(binding.workspace_id):
        raise GrantError(403, CODE_PARENT_INVALID, PARENT_INVALID)


def _live_member(org, user_id):
    return (
        live_gateway_memberships()
        .filter(organization=org, user_id=user_id)
        .select_related("user")
        .first()
    )


def _key_owner(org, parent: AgentccAPIKey, person):
    """The live person who owns the grant's gateway key: ``person``, the signed-in
    Owner or Admin whose host assertion started the mint, and only when they are
    the parent's own owner or the Owner or Admin who adopted it (``adopt_parent``).
    Anyone else, or a parent with neither, fails closed (409 ``parent_key_unowned``):
    never a fallback or service owner, and "the org's earliest owner" is not an owner."""
    candidates = [parent.user_id]
    binding = (
        AgentccEEAgentKey.objects.filter(api_key=parent).only("adopted_by_id").first()
    )
    if binding is not None:
        candidates.append(binding.adopted_by_id)
    if person is not None and person.pk in candidates:
        member = _live_member(org, person.pk)
        if member is not None:
            return member.user
    raise GrantError(409, "parent_key_unowned", PARENT_UNOWNED)


def adopt_parent(org, parent_id: str, person) -> AgentccAPIKey:
    """An org Owner or Admin (``person``, already checked by the view) adopts a
    parent agent key that has no live person owner, so grants can be made from
    it. The key's own owner never changes (it is immutable); the adopter is
    recorded on its EE binding. A parent with a live owner is 409
    ``parent_key_owned``; an unknown one, 404. The audit entry names the person
    and the key id, never a secret."""
    with transaction.atomic():
        try:
            binding = parent_binding(org, parent_id, live=False, lock=True)
        except GrantError as exc:
            # A deleted parent is a known key that is not live, not an unknown one.
            if (
                exc.status == 404
                and AgentccEEAgentKey.objects.filter(
                    organization=org,
                    api_key__gateway_key_id=parent_id,
                    api_key__deleted=True,
                ).exists()
            ):
                raise GrantError(409, PARENT_NOT_LIVE_CODE, PARENT_NOT_LIVE) from exc
            raise
        key = binding.api_key
        if key.status != AgentccAPIKey.ACTIVE or (
            key.expires_at is not None and key.expires_at <= timezone.now()
        ):
            raise GrantError(409, PARENT_NOT_LIVE_CODE, PARENT_NOT_LIVE)
        for user_id in (key.user_id, binding.adopted_by_id):
            if user_id is not None and _live_member(org, user_id) is not None:
                raise GrantError(409, "parent_key_owned", PARENT_OWNED)
        previous = binding.adopted_by_id
        binding.adopted_by = person
        binding.save(update_fields=["adopted_by"])
        log_audit(
            organization=org,
            action=AUDIT_PARENT_ADOPTED,
            scope=AuditScope.ORGANIZATION,
            target_id=key.id,
            actor=person,
            metadata={
                "parent_key_id": key.gateway_key_id,
                "previous_adopter": str(previous) if previous else None,
                "adopter": str(person.id),
            },
        )
    return key


def workspace_cap_micros(workspace: Workspace) -> int:
    budget = ee_agent_key_policy.budget_for(workspace.id)
    return int(budget.usd * MICROS_PER_USD)


# --- Mint --------------------------------------------------------------------


def mint(
    credential: AgentccEEServiceCredential,
    parent_id: str,
    req: GrantRequest,
    idempotency_key: str,
    person,
):
    """Exchange a live parent agent key for a deployment grant: (grant, raw
    key), owned by ``person`` (the verified, signed-in Owner or Admin who started it). Everything happens under the org lock in one transaction, as the
    agent-key mint does: the credential must still be current, a replay is
    answered before anything is made, and a grant that fails to store after
    the gateway made its key revokes it there."""
    org = credential.organization
    key_hash = key_sha256(idempotency_key)
    made = None
    prior = None
    try:
        with transaction.atomic():
            lock_org(org.pk)
            _still_current(credential)
            binding = parent_binding(
                org, parent_id, live=False, unknown_is_invalid=True, lock=True
            )
            parent = binding.api_key
            request_hash = request_sha256(parent, req)
            prior = (
                AgentccDeploymentGrant.objects.select_related("api_key")
                .filter(organization=org, idempotency_key_sha256=key_hash)
                .first()
            )
            if prior is None:
                binding = parent_binding(org, parent_id, live=True)
                _check_workspace(binding, req.workspace)
                _check_grant_caps(org, req.deployment)
                workspace = binding.workspace
                cap = min(
                    req.spend_cap_micros or workspace_cap_micros(workspace),
                    workspace_cap_micros(workspace),
                )
                if cap < 1:
                    raise GrantError(422, "spend_cap_invalid", CAP_UNAVAILABLE)
                now = timezone.now()
                ttl = min(
                    timedelta(seconds=req.ttl_seconds) if req.ttl_seconds else MAX_TTL,
                    MAX_TTL,
                )
                expires_at = now + ttl
                if parent.expires_at is not None:
                    # A grant never outlives the key it came from.
                    expires_at = min(expires_at, parent.expires_at)
                owner = _key_owner(org, parent, person)
                try:
                    api_key, raw_key = auth_bridge.provision_key(
                        name=f"Omega EE grant: {req.deployment}"[:255],
                        owner=EE_OWNER,
                        user=owner,
                        organization=org,
                        server_metadata=server_owned_metadata(cap),
                        expires_at=expires_at,
                    )
                except (GatewayClientError, auth_bridge.GatewayKeyIdCollision) as exc:
                    logger.warning(
                        "ee_deployment_grant_mint_failed",
                        org_id=str(org.id),
                        error=type(exc).__name__,
                    )
                    raise GrantError(
                        503, "gateway_sync_failed", GATEWAY_UNREACHABLE
                    ) from exc
                made = api_key.gateway_key_id
                grant = AgentccDeploymentGrant.objects.create(
                    api_key=api_key,
                    parent_key=parent,
                    organization=org,
                    workspace=workspace,
                    deployment_id=req.deployment,
                    revision=req.revision,
                    spend_cap_micros=cap,
                    expires_at=expires_at,
                    created_at=now,
                    idempotency_key_sha256=key_hash,
                    request_sha256=request_hash,
                )
    except Exception:
        if made is not None:
            _revoke_on_gateway(made)
        raise
    if prior is not None:
        _refuse_prior(credential, prior, request_hash)
    # The answer is the stored row's, not the request's.
    stored = AgentccDeploymentGrant.objects.get(pk=grant.pk)
    _audit(
        credential,
        AUDIT_GRANT_MINTED,
        stored.id,
        actor=person,
        workspace=str(stored.workspace_id),
        parent_key_id=parent_id,
        grant_key_id=made,
        deployment=stored.deployment_id,
        revision=stored.revision,
        spend_cap_micros=stored.spend_cap_micros,
        expires_at=stored.expires_at.isoformat(),
    )
    return stored, raw_key


def _check_grant_caps(org, deployment_id: str) -> None:
    """409 ``grant_cap_reached`` when the deployment already holds its cap of
    live grants, or the org its pool. Live: not revoked and not expired. Called
    under the org lock, after the replay check and before any gateway key is
    made. Grants never count toward ``agent_key_cap_reached``."""
    live = AgentccDeploymentGrant.objects.filter(
        organization=org, revoked_at__isnull=True, expires_at__gt=timezone.now()
    )
    for scope, limit, held in (
        (
            "deployment",
            GRANT_CAP_PER_DEPLOYMENT,
            live.filter(deployment_id=deployment_id).count(),
        ),
        ("org", GRANT_POOL_PER_ORG, live.count()),
    ):
        if held >= limit:
            raise GrantError(
                409,
                CODE_GRANT_CAP,
                f"This {scope} already holds {held} live grants (limit {limit}). "
                "Revoke one, or wait for one to expire.",
                extra={"scope": scope, "limit": limit, "live": held},
            )


def _refuse_prior(credential, prior: AgentccDeploymentGrant, request_hash: str):
    if not hmac.compare_digest(prior.request_sha256, request_hash):
        raise GrantError(422, CODE_REUSED, REUSED)
    _audit(
        credential,
        AUDIT_GRANT_REPLAYED,
        prior.id,
        workspace=str(prior.workspace_id),
        grant_id=str(prior.id),
    )
    raise GrantError(
        409,
        CODE_REPLAYED,
        REPLAYED,
        extra={
            "grant_id": str(prior.id),
            "agent_key_id": str(prior.id),
            "expires_at": prior.expires_at,
            "revoked": prior.revoked_at is not None,
        },
    )


def _still_current(credential: AgentccEEServiceCredential) -> None:
    from agentcc.services import mcp_service_provisioning as provisioning

    if not provisioning._still_current(credential):
        raise GrantError(401, "not_authenticated", provisioning.MINT_CREDENTIAL_RETIRED)


def answer(grant: AgentccDeploymentGrant) -> dict:
    """The grant as its mint answers (without the key): read from the row.
    EE's strict reader depends on these names: ``agent_key_id`` is the grant's
    own id, and ``issued_at`` is when the row was made."""
    return {
        "grant_id": str(grant.id),
        "agent_key_id": str(grant.id),
        "organization": str(grant.organization_id),
        "workspace": str(grant.workspace_id),
        "deployment": grant.deployment_id,
        "revision": grant.revision,
        "gateway_scopes": list(GATEWAY_SCOPES),
        "spend_cap_micros": grant.spend_cap_micros,
        "issued_at": grant.created_at,
        "expires_at": grant.expires_at,
    }


def spend_of(grants) -> dict:
    """``{grant id: (spent_micros, calls)}`` for ``grants``, from one aggregate
    query that combines live request logs and rolled-up ``AgentccSpendLedger``
    rows for the grants: a workspace has one for each start of its apps, and a
    condition for each of them made the query slower with every start. A grant
    counts only the requests of its own gateway key (in its organization) made
    since the grant was (and durable ledger rows on or after the grant's UTC
    creation date); the parent's and other grants' requests never reach it, and
    revoking changes nothing. The cost is summed as
    ``ee_agent_key_policy.workspace_agent_keys`` sums it (a 6-decimal
    ``Decimal``) and converted to whole micro-dollars exactly, half up. A grant
    with no requests is ``(0, 0)``."""
    grants = list(grants)
    out = {grant.pk: (0, 0) for grant in grants}
    if not grants:
        return out
    grant_pks = [grant.pk for grant in grants]
    key_ids = {grant.api_key.gateway_key_id for grant in grants}
    own_logs = AgentccDeploymentGrant.objects.filter(
        pk__in=grant_pks,
        organization_id=OuterRef("organization_id"),
        api_key__gateway_key_id=OuterRef("api_key_id"),
        created_at__lte=OuterRef("created_at"),
    )
    own_ledger = AgentccDeploymentGrant.objects.alias(
        start_day=TruncDate("created_at", tzinfo=UTC)
    ).filter(
        pk__in=grant_pks,
        organization_id=OuterRef("organization_id"),
        api_key__gateway_key_id=OuterRef("api_key_id"),
        start_day__lte=OuterRef("spend_date"),
    )
    live_qs = (
        spend_request_logs()
        .filter(
            Exists(own_logs),
            api_key_id__in=key_ids,
        )
        .values("organization_id", "api_key_id")
        .annotate(total=Sum("cost"), calls=Count("id"))
        .order_by()
        .values_list("organization_id", "api_key_id", "total", "calls")
    )
    ledger_qs = (
        AgentccSpendLedger.no_workspace_objects.filter(
            Exists(own_ledger),
            api_key_id__in=key_ids,
            deleted=False,
        )
        .values("organization_id", "api_key_id")
        .annotate(
            total=Sum("cost"),
            calls=Cast(Sum("request_count"), output_field=BigIntegerField()),
        )
        .order_by()
        .values_list("organization_id", "api_key_id", "total", "calls")
    )
    totals: dict[tuple[Any, str], Decimal] = {}
    calls_by_key: dict[tuple[Any, str], int] = {}
    for org_id, api_key_id, total, calls in live_qs.union(ledger_qs, all=True):
        key = (org_id, api_key_id)
        totals[key] = totals.get(key, Decimal(0)) + Decimal(total or 0)
        calls_by_key[key] = calls_by_key.get(key, 0) + int(calls or 0)
    for grant in grants:
        key = (grant.organization_id, grant.api_key.gateway_key_id)
        if key in totals:
            micros = (totals[key] * 1_000_000).quantize(
                Decimal(1), rounding=ROUND_HALF_UP
            )
            out[grant.pk] = (int(micros), calls_by_key[key])
    return out


def describe(grant: AgentccDeploymentGrant) -> dict:
    """A list item: the answer, plus when the row was made, when it was
    revoked, the lowercase hex SHA-256 of the exchange's Idempotency-Key
    (the stored hash; the raw key is never stored or echoed), and what the
    grant's own key spent: ``spent_micros`` and ``calls``, always integers
    (see ``spend_of``). ``list_grants`` reads them for the whole list at once;
    a grant described alone reads its own."""
    spent_micros, calls = getattr(grant, "_spend", None) or spend_of([grant])[grant.pk]
    return {
        **answer(grant),
        "created_at": grant.created_at,
        "revoked_at": grant.revoked_at,
        "revoked_reason": grant.revoked_reason,
        "exchange_idempotency_key_sha256": grant.idempotency_key_sha256,
        "spent_micros": spent_micros,
        "calls": calls,
    }


# --- List and revoke ---------------------------------------------------------


def list_grants(
    credential: AgentccEEServiceCredential,
    parent_id: str,
    exchange_idempotency_key: str | None = None,
    deployment: str | None = None,
):
    """(binding, grants) of the parent, newest first. With
    ``exchange_idempotency_key`` (the raw Idempotency-Key of an exchange) only
    the grants whose stored hash equals its SHA-256. With ``deployment`` only
    the grants of that deployment, live and ended: a workspace has one for each
    start of all its apps, and who asks about one app needs none of the others."""
    binding = parent_binding(credential.organization, parent_id, live=False)
    grants = AgentccDeploymentGrant.objects.filter(
        parent_key=binding.api_key
    ).select_related("api_key")
    if exchange_idempotency_key is not None:
        grants = grants.filter(
            idempotency_key_sha256=key_sha256(exchange_idempotency_key)
        )
    if deployment is not None:
        grants = grants.filter(deployment_id=deployment)
    rows = list(grants.order_by("-created_at"))
    spend = spend_of(rows)
    for row in rows:
        row._spend = spend[row.pk]  # type: ignore[attr-defined]
    return binding, rows


@dataclass(frozen=True)
class RevokeRequest:
    reason: str
    deployment: str | None
    revision: int | None
    has_subject: bool


def parse_revoke(body: Any) -> RevokeRequest:
    """The revoke's body ``{reason, deployment?, revision?}``: 400 ``invalid``
    (attr ``reason``) for a missing or unknown reason or a field it does not
    know, 400 ``invalid`` for a subject sent with a subject-less reason, and
    400 ``subject_invalid`` for a lifecycle reason without a well-formed
    deployment. Whether the grant has a revision is checked against the grant
    (``check_subject``)."""
    if not isinstance(body, dict):
        raise GrantError(
            400, "invalid", "The request body must be a JSON object.", attr="reason"
        )
    unknown = sorted(set(body) - REVOKE_FIELDS)
    if unknown:
        raise GrantError(
            400, "invalid", f"Unknown field: {unknown[0]}.", attr=unknown[0]
        )
    reason = body.get("reason")
    if not isinstance(reason, str) or reason not in EE_REVOKE_REASONS:
        raise GrantError(
            400,
            "invalid",
            "reason must be one of " + ", ".join(EE_REVOKE_REASONS) + ".",
            attr="reason",
        )
    has_subject = "deployment" in body or "revision" in body
    if reason in SUBJECTLESS_REASONS:
        if has_subject:
            raise GrantError(
                400,
                "invalid",
                f"{reason} carries no deployment or revision.",
                attr="deployment" if "deployment" in body else "revision",
            )
        return RevokeRequest(reason, None, None, False)
    deployment = body.get("deployment")
    if not isinstance(deployment, str) or not DEPLOYMENT_ID_PATTERN.fullmatch(
        deployment
    ):
        raise GrantError(
            400, CODE_SUBJECT_INVALID, SUBJECT_MALFORMED, attr="deployment"
        )
    revision = body.get("revision")
    if revision is not None and (
        isinstance(revision, bool) or not isinstance(revision, int) or revision < 1
    ):
        raise GrantError(
            400,
            CODE_SUBJECT_INVALID,
            "revision must be a positive integer.",
            attr="revision",
        )
    return RevokeRequest(reason, deployment, revision, True)


def check_subject(grant: AgentccDeploymentGrant, req: RevokeRequest) -> None:
    """A lifecycle reason names the grant's stored subject: 400
    ``subject_invalid`` when the grant has a revision and the request names
    none, 409 ``subject_mismatch`` when anything differs (the grant is left
    live)."""
    if req.reason not in LIFECYCLE_REASONS:
        return
    if grant.revision is not None and req.revision is None:
        raise GrantError(
            400,
            CODE_SUBJECT_INVALID,
            "This grant has a revision: name it with the deployment.",
            attr="revision",
        )
    if req.deployment != grant.deployment_id or req.revision != grant.revision:
        raise GrantError(
            409,
            CODE_SUBJECT_MISMATCH,
            "The deployment and revision do not match this grant's; it was not revoked.",
        )


def revoke(
    credential: AgentccEEServiceCredential,
    parent_id: str,
    grant_id: str,
    req: RevokeRequest,
):
    """Revoke one grant for a closed reason: (grant, synced). A lifecycle
    reason is checked against the grant's stored subject first (409
    ``subject_mismatch``: nothing is revoked); the other reasons are checked
    only by binding (the credential's org, a grant of this parent). The reason
    is stored on the row and in the audit entry. Revoking a revoked grant is
    the same answer with the stored reason, whatever the new reason says, and
    runs no subject check. Django marks it revoked even when the gateway
    cannot be reached; a repeat retries the gateway."""
    binding = parent_binding(credential.organization, parent_id, live=False)
    try:
        grant_pk = uuid.UUID(str(grant_id))
    except ValueError:
        raise GrantError(404, "not_found", "Not found.") from None
    with transaction.atomic():
        # The grant row first, then its key: the order every cascade takes.
        grant = (
            AgentccDeploymentGrant.objects.select_for_update()
            .filter(pk=grant_pk, parent_key=binding.api_key)
            .first()
        )
        if grant is None:
            raise GrantError(404, "not_found", "Not found.")
        first_revoke = grant.revoked_at is None
        if first_revoke:
            check_subject(grant, req)
            _mark_revoked(grant, req.reason)
    synced = _revoke_on_gateway(grant.api_key.gateway_key_id)
    _audit(
        credential,
        AUDIT_GRANT_REVOKED,
        grant.id,
        workspace=str(grant.workspace_id),
        parent_key_id=parent_id,
        grant_key_id=grant.api_key.gateway_key_id,
        gateway_synced=synced,
        reason=grant.revoked_reason,
        requested_reason=req.reason,
        repeat=not first_revoke,
    )
    return grant, synced


def _mark_revoked(grant: AgentccDeploymentGrant, reason: str) -> None:
    """Revoke ``grant`` and its key, recording ``reason`` the first time."""
    now = timezone.now()
    key = grant.api_key
    if key.status != AgentccAPIKey.REVOKED:
        key.status = AgentccAPIKey.REVOKED
        key.save(update_fields=["status", "updated_at"])
    if grant.revoked_at is None:
        grant.revoked_at = now
        grant.revoked_reason = reason
        grant.save(update_fields=["revoked_at", "revoked_reason"])


def revoke_grants_of(
    parent: AgentccAPIKey, reason: str = REASON_PARENT_REVOKED, **filters
) -> list[str]:
    """Revoke every live grant of ``parent`` (F8), or those that match
    ``filters``: call in the transaction that revokes or rotates the parent.
    Marks the grants' keys revoked here, and pushes each to the gateway once
    that transaction commits. Returns the revoked grants' gateway key ids."""
    ids = _revoke_live(reason, parent_key=parent, **filters)
    if ids:
        transaction.on_commit(lambda: _send_revokes(ids), robust=True)
    return ids


def key_revoked(key: AgentccAPIKey) -> list[str]:
    """Call in the transaction that revoked ``key`` (it is already marked):
    every live grant it is the parent of is revoked with it, and if ``key``
    is itself a grant's key, that grant's row is marked revoked, so that EE's
    list never calls a revoked key live. Returns the cascaded grants' gateway
    key ids (pushed to the gateway on commit)."""
    AgentccDeploymentGrant.objects.filter(
        revoked_at__isnull=True,
        api_key_id=key.pk,
    ).update(revoked_at=timezone.now(), revoked_reason=REASON_KEY_REVOKED)
    return revoke_grants_of(key)


def key_expiry_changed(key: AgentccAPIKey) -> None:
    """Call in the transaction that saved ``key``'s new expiry, after
    ``lock_grant_of(key)``: no live grant it is the parent of outlives it, and
    if ``key`` is itself a grant's key, that grant's row says the same. An
    expiry only ever moves earlier here. The gateway reads the changed keys on
    its next key sync."""
    if key.expires_at is not None:
        _end_grants_by(key.expires_at, key, Q(parent_key=key) | Q(api_key=key))


def secret_rotated(key: AgentccAPIKey, last_rotation) -> None:
    """Call in the transaction that rotated ``key``'s secret: a grant ends with
    the secret that was current when it was made. The grants made since
    ``last_rotation`` (None: the first) end with the secret just replaced, at
    the end of its grace period; those made before it end now, as that older
    secret does. With no grace period all end now."""
    if not key.previous_key_hash:
        revoke_grants_of(key)
        return
    # This first: it locks every live grant in the lock order.
    _end_grants_by(key.previous_key_expires_at, key, Q(parent_key=key))
    if last_rotation is not None:
        revoke_grants_of(key, created_at__lt=last_rotation)


def _end_grants_by(latest, key: AgentccAPIKey, which: Q) -> None:
    """Move the expiry of the live grants ``which`` names, and of their keys,
    to ``latest`` where it is later."""
    grants = (
        AgentccDeploymentGrant.objects.select_for_update()
        .filter(which, revoked_at__isnull=True)
        .order_by("pk")
    )
    for grant in grants:
        ends = min(grant.expires_at, latest)
        if grant.expires_at != ends:
            grant.expires_at = ends
            grant.save(update_fields=["expires_at"])
        grant_key = key if grant.api_key_id == key.pk else grant.api_key
        if grant_key.expires_at is None or grant_key.expires_at > ends:
            grant_key.expires_at = ends
            grant_key.save(update_fields=["expires_at", "updated_at"])


def revoke_workspace_grants(workspace) -> list[str]:
    """Revoke every live grant of ``workspace`` (it was deleted or
    deactivated). Atomic; the gateway is told on commit."""
    with transaction.atomic():
        # Lock order 2: the workspace row first (a no-op when the caller's own
        # save already holds it), as the mint takes it.
        list(
            Workspace._base_manager.select_for_update(no_key=True)
            .filter(pk=workspace.pk)
            .values_list("pk", flat=True)
        )
        ids = _revoke_live(REASON_WORKSPACE_INACTIVE, workspace=workspace)
        if ids:
            transaction.on_commit(lambda: _send_revokes(ids), robust=True)
    return ids


def revoke_org_grants(org=None, reason: str = REASON_CREDENTIAL_REVOKED) -> list[str]:
    """Revoke every live grant of ``org`` (every org when None): the grants
    of parents that a bulk update retired (EE's credential revoked or
    retired). Call in that transaction; the caller tells the gateway after
    commit with the returned gateway key ids."""
    filters = {} if org is None else {"organization": org}
    return _revoke_live(reason, **filters)


def _revoke_live(reason: str, **filters) -> list[str]:
    grants = list(
        AgentccDeploymentGrant.objects.using(
            router.db_for_write(AgentccDeploymentGrant)
        )
        .select_for_update()
        .filter(revoked_at__isnull=True, **filters)
        .order_by("pk")
    )
    ids = []
    for grant in grants:
        _mark_revoked(grant, reason)
        ids.append(grant.api_key.gateway_key_id)
    return ids


def lock_grant_of(key: AgentccAPIKey, using=None) -> None:
    """Lock order 4, for a path that starts from a grant's KEY (the console
    revoke): lock the grant row of ``key``, if it has one, before the caller
    locks the key's own row (5). Call inside the caller's transaction."""
    list(
        AgentccDeploymentGrant.objects.using(
            using or router.db_for_write(AgentccDeploymentGrant)
        )
        .select_for_update()
        .filter(api_key_id=key.pk)
        .values_list("pk", flat=True)
    )


def is_grant_key(key: AgentccAPIKey) -> bool:
    """Whether ``key`` is a deployment grant's gateway key: fixed, like an EE
    agent key: its expiry cannot be moved later."""
    return AgentccDeploymentGrant.objects.filter(api_key_id=key.pk).exists()


def _send_revokes(gateway_key_ids: list[str]) -> None:
    """Send the revokes until ``REVOKE_SEND_SECONDS`` have passed."""
    started = time.monotonic()
    for sent, gateway_key_id in enumerate(gateway_key_ids):
        if time.monotonic() - started >= REVOKE_SEND_SECONDS:
            logger.warning(
                "ee_deployment_grant_revokes_left_to_the_sweep",
                left=len(gateway_key_ids) - sent,
            )
            return
        _revoke_on_gateway(gateway_key_id, timeout=GATEWAY_KEY_NOTICE_TIMEOUT)


def _revoke_on_gateway(gateway_key_id: str, timeout: float | None = None) -> bool:
    """True once the gateway holds no live key of that id (a 404 counts).
    ``timeout`` is in seconds, the client's own when not given."""
    try:
        get_gateway_client().revoke_key(gateway_key_id, timeout=timeout)
    except GatewayClientError as exc:
        if exc.status_code == 404:
            return True
        logger.warning(
            "ee_deployment_grant_revoke_not_synced",
            key_id=gateway_key_id,
            status_code=exc.status_code,
        )
        return False
    except httpx.HTTPError as exc:
        # The client passes on a connection that breaks during the answer. The
        # caller's next grant key must still be sent.
        logger.warning(
            "ee_deployment_grant_revoke_not_synced",
            key_id=gateway_key_id,
            error_class=type(exc).__name__,
        )
        return False
    return True


# --- Key sync ----------------------------------------------------------------


def payload_metadata(keys) -> dict:
    """{key pk: reserved entries} for the grant keys among ``keys``: the scope
    rides every key sync, derived from the grant row and never from the key's
    stored metadata."""
    pks = [key.pk for key in keys]
    if not pks:
        return {}
    granted = AgentccDeploymentGrant.objects.filter(api_key_id__in=pks).values_list(
        "api_key_id", "spend_cap_micros"
    )
    return {pk: server_owned_metadata(micros) for pk, micros in granted}


def _audit(credential, action: str, target_id, actor=None, **metadata) -> None:
    log_audit(
        organization=credential.organization,
        action=action,
        scope=AuditScope.ORGANIZATION,
        target_id=target_id,
        actor=actor,
        metadata={
            "actor": EE_OWNER,
            "service_credential": credential.api_key,
            **metadata,
        },
    )
