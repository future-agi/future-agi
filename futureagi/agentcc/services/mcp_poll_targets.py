"""Enumerate active poll-delivery connector trigger targets for the gateway.

``GET /agentcc/internal/mcp/connector-triggers/poll-targets/`` returns the
tenant-scoped list of active poll targets (currently Gmail ``new_email``) backed
by live ``AgentccOrgConfig`` and ``AgentccMCPCredential`` rows.

Every target enforces the same org/server/origin/membership boundaries as
``mcp_upstream_tokens`` so the gateway poller only polls authorized active
connections and never receives secrets or encrypted credentials.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from agentcc import mcp_features
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.org_config import connector_catalog_ref
from agentcc.services import connector_catalog_oauth as catalog_oauth
from agentcc.services import mcp_shared_oauth as shared_oauth
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.mcp_credentials import SERVER_ID, origin_of
from agentcc.services.mcp_upstream_tokens import END_USER_PATTERN

Kind = AgentccMCPCredential.Kind
Scope = AgentccMCPCredential.Scope
Status = AgentccMCPCredential.Status

GMAIL_APP_ID = "gmail"
GMAIL_EVENT = "new_email"
DEFAULT_POLL_INTERVAL_SECONDS = 30
MIN_POLL_INTERVAL_SECONDS = 10
MAX_POLL_INTERVAL_SECONDS = 3600
MAX_POLL_TARGETS = 10000
MAX_LABEL_ID_CHARS = 128


VENDOR_END_USER_MODE = "vendor_end_user"

logger = logging.getLogger(__name__)


def _is_per_user_server(entry: object) -> bool:
    if not isinstance(entry, Mapping):
        return False
    credential = entry.get("credential")
    return isinstance(credential, Mapping) and credential.get("mode") in (
        connect.PER_USER,
        VENDOR_END_USER_MODE,
    )


def _credential_revision(entry: Mapping[str, Any]) -> int:
    credential = entry.get("credential")
    if not isinstance(credential, Mapping):
        return 0
    raw_revision = credential.get("revision")
    if (
        isinstance(raw_revision, int)
        and not isinstance(raw_revision, bool)
        and raw_revision > 0
    ):
        return raw_revision
    return 0


def _poll_options(entry: Mapping[str, Any]) -> tuple[int, str | None]:
    interval = DEFAULT_POLL_INTERVAL_SECONDS
    label_id: str | None = None
    triggers = entry.get("triggers")
    if isinstance(triggers, Mapping):
        raw_interval = triggers.get("poll_interval_seconds")
        if isinstance(raw_interval, int) and not isinstance(raw_interval, bool):
            interval = max(
                MIN_POLL_INTERVAL_SECONDS,
                min(MAX_POLL_INTERVAL_SECONDS, raw_interval),
            )
        raw_label = triggers.get("label_id")
        if (
            isinstance(raw_label, str)
            and raw_label.strip()
            and len(raw_label.strip()) <= MAX_LABEL_ID_CHARS
            and not any(ch in raw_label for ch in ("\r", "\n", "\x00"))
        ):
            label_id = raw_label.strip()
    return interval, label_id


def _build_target(
    *,
    org_id: str,
    server_id: str,
    row: AgentccMCPCredential,
    scope_metadata: dict[str, str],
    interval_seconds: int,
    label_id: str | None,
    personal_actor: str | None = None,
    credential_revision: int = 0,
) -> dict[str, Any]:
    # Keep cursor_key bound to the credential row pk so reconnecting a revoked
    # mailbox starts a clean Gmail history cursor instead of reusing a stale one.
    cursor_key = f"poll-gmail-{row.pk}"
    if personal_actor is not None:
        # Match gateway ControlPlane.Resolve for personal (per_user /
        # vendor_end_user) poll bindings so hasActivePollSubscription and Accept
        # agree on exact Endpoint equality.
        account = f"user:{personal_actor}"
        endpoint_id = f"poll-gmail-{account}"
        key_epoch = (
            f"user-{personal_actor}-r{credential_revision}"
            if credential_revision > 0
            else f"user-{personal_actor}"
        )
    else:
        # Derive shared key_epoch from the credential row identity rather than
        # row.version: mcp_upstream_tokens._refreshed increments row.version on
        # every hourly OAuth access-token refresh, whereas the gateway requires
        # exact Endpoint equality (including KeyEpoch) in
        # hasActivePollSubscription and Accept. Revocation drops the row from
        # this feed, and reconnecting after revocation creates a new credential
        # row with a distinct pk and key_epoch.
        account = str(row.pk)
        endpoint_id = cursor_key
        key_epoch = f"cred-{row.pk}"

    metadata = {
        "server_id": server_id,
        "scope": row.scope,
        **scope_metadata,
    }
    if label_id:
        metadata["labelId"] = label_id
    return {
        "org_id": org_id,
        "account": account,
        "connector_id": server_id,
        "provider_id": GMAIL_APP_ID,
        "endpoint_id": endpoint_id,
        "key_epoch": key_epoch,
        "event": GMAIL_EVENT,
        "delivery": "poll",
        "cursor_key": cursor_key,
        "poll_interval_seconds": interval_seconds,
        "metadata": metadata,
    }


def list_poll_targets(*, limit: int = MAX_POLL_TARGETS) -> list[dict[str, Any]]:
    """Return active, tenant-scoped poll-delivery trigger targets across orgs.

    Never decrypts or loads ``encrypted_secret`` or ``encrypted_refresh``.
    """
    cap = max(0, min(limit, MAX_POLL_TARGETS))
    if cap == 0:
        return []

    targets: list[dict[str, Any]] = []
    configs = (
        AgentccOrgConfig.no_workspace_objects.filter(
            is_active=True,
            deleted=False,
        )
        .select_related("organization")
        .order_by("organization_id", "pk")
    )

    for cfg in configs:
        mcp = cfg.mcp if isinstance(cfg.mcp, Mapping) else None
        if not mcp or not mcp.get("enabled"):
            continue
        servers = mcp.get("servers")
        if not isinstance(servers, Mapping) or not servers:
            continue

        org = cfg.organization
        org_id = str(cfg.organization_id)

        for server_id in sorted(k for k in servers if isinstance(k, str)):
            if len(targets) >= cap:
                return targets
            if not SERVER_ID.fullmatch(server_id):
                continue
            entry = servers.get(server_id)
            if not isinstance(entry, Mapping):
                continue
            if mcp_features.hidden_server(org_id, server_id):
                continue

            parsed_ref = catalog_oauth.parse_catalog_ref(connector_catalog_ref(entry))
            if parsed_ref is None or parsed_ref[0] != GMAIL_APP_ID:
                continue

            expected_origin = origin_of(entry.get("url"))
            if not expected_origin:
                continue

            interval_seconds, label_id = _poll_options(entry)

            if shared_oauth.is_shared_oauth(entry):
                rows = (
                    shared_oauth.active_rows(cfg.organization_id, server_id)
                    .filter(
                        status=Status.ACTIVE,
                        gateway_purge_pending=False,
                        origin=expected_origin,
                    )
                    .defer("encrypted_secret", "encrypted_refresh")
                    .order_by("pk")
                )
                for row in rows:
                    if not shared_oauth.names(entry, row):
                        continue
                    targets.append(
                        _build_target(
                            org_id=org_id,
                            server_id=server_id,
                            row=row,
                            scope_metadata={},
                            interval_seconds=interval_seconds,
                            label_id=label_id,
                        )
                    )
                    if len(targets) >= cap:
                        return targets
            elif _is_per_user_server(entry):
                rows = (
                    AgentccMCPCredential.objects.filter(
                        organization_id=cfg.organization_id,
                        server_id=server_id,
                        scope__in=(Scope.USER, Scope.END_USER),
                        kind=Kind.OAUTH,
                        status=Status.ACTIVE,
                        gateway_purge_pending=False,
                        origin=expected_origin,
                    )
                    .select_related("user", "end_user")
                    .defer("encrypted_secret", "encrypted_refresh")
                    .order_by("pk")
                )
                credential_revision = _credential_revision(entry)
                server_targets: list[dict[str, Any]] = []
                endpoint_row_ids: dict[str, list[str]] = {}
                for row in rows:
                    if row.scope == Scope.USER:
                        if row.user is None or not connect.is_member(row.user, org):
                            continue
                        actor = str(row.user_id)
                        scope_metadata = {"user_id": actor}
                    elif row.scope == Scope.END_USER:
                        if (
                            row.end_user is None
                            or row.end_user.organization_id != cfg.organization_id
                            or not END_USER_PATTERN.fullmatch(
                                row.end_user.external_user_id or ""
                            )
                        ):
                            continue
                        actor = row.end_user.external_user_id
                        scope_metadata = {"end_user": actor}
                    else:
                        continue

                    target = _build_target(
                        org_id=org_id,
                        server_id=server_id,
                        row=row,
                        scope_metadata=scope_metadata,
                        interval_seconds=interval_seconds,
                        label_id=label_id,
                        personal_actor=actor,
                        credential_revision=credential_revision,
                    )
                    server_targets.append(target)
                    endpoint_row_ids.setdefault(target["endpoint_id"], []).append(
                        str(row.pk)
                    )

                colliding_endpoints = {
                    endpoint_id
                    for endpoint_id, row_ids in endpoint_row_ids.items()
                    if len(row_ids) > 1
                }
                for endpoint_id in sorted(colliding_endpoints):
                    logger.warning(
                        "mcp_poll_target_endpoint_collision_dropped org_id=%s server_id=%s endpoint_id=%s credential_ids=%s",
                        org_id,
                        server_id,
                        endpoint_id,
                        ",".join(endpoint_row_ids[endpoint_id]),
                    )

                for target in server_targets:
                    if target["endpoint_id"] in colliding_endpoints:
                        continue
                    targets.append(target)
                    if len(targets) >= cap:
                        return targets

    return targets
