"""Local revoke first; vendor I/O outside transactions; optimistic apply."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from urllib.parse import urlencode
from uuid import UUID

import structlog
from django.conf import settings
from django.db import transaction

from agentcc.models.mcp_vendor import AgentccMCPVendorBinding as Binding
from agentcc.models.mcp_vendor import AgentccMCPVendorConnection as Connection
from agentcc.models.mcp_vendor import AgentccMCPVendorReceipt as Receipt
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import mcp_vendor_cleanup as cleanup
from agentcc.services import mcp_vendor_lease as lease
from agentcc.services.credential_manager import decrypt_token, encrypt_token
from agentcc.services.gateway_admin import mcp_credentials as gateway
from agentcc.services.mcp_vendor_credentials import (
    EndUserIdentity,
    authorize,
    enabled,
    internal_mcp_secret,
    subject_key,
    vendor_client,
)
from agentcc.services.mcp_vendor_http import Revocation, VendorUnavailable
from agentcc.services.mcp_vendor_pipedream import Pipedream
from agentcc.services.mcp_vendor_state import current, locked_bindings

logger = structlog.get_logger(__name__)


class ConnectionRefused(Exception):
    def __init__(self, code: str, status: int = 409) -> None:
        self.code = code
        self.status = status
        super().__init__(code)


def server_entry(org_id: object, server_id: str) -> dict[str, object] | None:
    """Return the active org MCP server config dict for ``server_id``, or None."""
    if org_id is None:
        return None
    mcp = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization_id=str(org_id), is_active=True, deleted=False
        )
        .values_list("mcp", flat=True)
        .first()
    )
    if not isinstance(mcp, dict):
        return None
    servers = mcp.get("servers")
    if not isinstance(servers, dict):
        return None
    entry = servers.get(server_id)
    return entry if isinstance(entry, dict) else None


def console_connect_url(server_id: str, binding: str) -> str:
    """Build the Console integrations redirect URL for starting a vendor connect."""
    base = getattr(settings, "AGENTCC_MCP_CONNECT_CONSOLE_URL", "") or (
        settings.FRONTEND_BASE_URL.rstrip("/") + "/dashboard/gateway/integrations"
    )
    query = {"connect": server_id}
    if binding:
        query["binding"] = binding
    return f"{base}?{urlencode(query)}"


def open_binding(token: str) -> dict[str, str] | None:
    """Verify an HMAC-SHA256 signed connect binding token, or return None on mismatch."""
    secret = internal_mcp_secret()
    if secret is None or not isinstance(token, str) or "." not in token:
        return None
    payload_b64, sig_b64 = token.split(".", 1)
    expected = hmac.new(
        secret.encode("utf-8"),
        b"mcp-vendor-binding-v1:" + payload_b64.encode("ascii", "ignore"),
        hashlib.sha256,
    ).digest()
    try:
        raw_sig = base64.urlsafe_b64decode(sig_b64 + "=" * (-len(sig_b64) % 4))
        if not hmac.compare_digest(raw_sig, expected):
            return None
        raw_payload = base64.urlsafe_b64decode(
            payload_b64 + "=" * (-len(payload_b64) % 4)
        )
        parsed = json.loads(raw_payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    keys = ("org_id", "server_id", "user_id")
    if set(parsed) != set(keys) or not all(isinstance(parsed[k], str) for k in keys):
        return None
    return {k: str(parsed[k]) for k in keys}


def _receipt(row: Connection, step: str, result: Revocation) -> None:
    Receipt.objects.create(
        connection=row,
        organization_id=row.binding.organization_id,
        connection_ref=row.pk,
        server_id=row.binding.server_id,
        consent_generation=row.consent_generation,
        step=step,
        outcome=result.outcome,
        reason=result.reason,
    )


def _reserve(binding_id: UUID, identity: EndUserIdentity) -> tuple[Binding, Connection]:
    bound = Binding.objects.get(pk=binding_id)
    if not authorize(bound, identity)[1]:
        raise ConnectionRefused("identity_refused", 403)
    subject = subject_key(bound.organization_id, identity["source"], identity["id"])
    old = Connection.objects.filter(binding_id=binding_id, end_user_key=subject).first()
    recovered = False
    if old and lease.expired(old):
        with transaction.atomic():
            locked_bindings().get(pk=binding_id)
            old = Connection.objects.select_for_update().get(pk=old.pk)
            recovered = lease.recover(old)
        if recovered:
            old = disconnect(old.pk)
    if old and (old.gateway_purge_pending or old.connect_pending):
        raise ConnectionRefused("cleanup_pending")
    if (
        old
        and not recovered
        and (
            old.vendor_revoke_pending
            or (
                old.status != "revoked"
                and (old.vendor_account_ref or old.status == "active")
            )
            or (
                bound.vendor == "pipedream"
                and old.status == "pending"
                and old.version > 1
            )
        )
    ):
        old = disconnect(old.pk)
    with transaction.atomic():
        binding = locked_bindings().get(pk=binding_id)
        user, allowed = authorize(binding, identity)
        if not allowed:
            raise ConnectionRefused("identity_refused", 403)
        if not binding.enabled or binding.credential.status != "active":
            raise ConnectionRefused("no_credential")
        if binding.vendor == "composio" and len(binding.toolkits) != 1:
            raise ConnectionRefused("single_toolkit_required", 400)
        row, created = Connection.objects.get_or_create(
            binding=binding,
            end_user_key=subject,
            defaults={"source": identity["source"], "user": user},
        )
        if (
            row.gateway_purge_pending
            or row.connect_pending
            or (old is None and not created)
            or (old is not None and row.version != old.version)
            or (
                row.status != "revoked"
                and (row.vendor_account_ref or row.status == "active")
            )
        ):
            raise ConnectionRefused("cleanup_pending")
        if row.vendor_revoke_pending:
            _receipt(row, "vendor_revocation", Revocation("unconfirmed", "superseded"))
            row.vendor_revoke_pending = False
            row.vendor_revoke_outcome = "unconfirmed"
        if row.status == "revoked":
            cleanup.remember(row)
            row.consent_generation += 1
            row.vendor_account_ref = ""
            row.encrypted_session = row.encrypted_endpoint = None
            row.offboard_requested = False
        row.version += 1
        row.status = "pending"
        lease.begin(row)
        return binding, row


def _save_session(
    binding: Binding, row: Connection, session: str, endpoint: str
) -> bool:
    with transaction.atomic():
        locked_bindings().get(pk=binding.pk)
        saved = Connection.objects.select_for_update().get(pk=row.pk)
        lease.recover(saved)
        row.encrypted_session = encrypt_token(session)
        row.encrypted_endpoint = encrypt_token(endpoint)
        cleanup.remember(row)
        if not lease.owns(saved, row):
            return False
        saved.encrypted_session = row.encrypted_session
        saved.encrypted_endpoint = row.encrypted_endpoint
        if saved.version != row.version:
            saved.vendor_revoke_pending = True
            saved.vendor_revoke_outcome = "pending"
        saved.save()
        return saved.version == row.version


def start(binding_id: UUID, identity: EndUserIdentity) -> str:
    """Reserve a fenced connect lease and mint a partner connect URL."""
    if not enabled():
        raise ConnectionRefused("not_found", 404)
    binding, row = _reserve(binding_id, identity)
    try:
        api = vendor_client(binding)
        if isinstance(api, Pipedream):
            link = api.connect(row.vendor_subject)
            account = ""
        else:
            if not row.encrypted_session:
                session, endpoint = api.create(
                    row.vendor_subject, binding.toolkits, binding.tools
                )
                if not _save_session(binding, row, session, endpoint):
                    raise ConnectionRefused("revoked")
            assert row.encrypted_session is not None
            link = api.connect(
                str(decrypt_token(row.encrypted_session)), binding.toolkits[0]
            )
            account = api.connected_account_ref
        with transaction.atomic():
            fresh = locked_bindings().get(pk=binding.pk)
            saved = Connection.objects.select_for_update().get(pk=row.pk)
            lease.recover(saved)
            stale = (
                not current(fresh, binding)
                or saved.version != row.version
                or not lease.owns(saved, row)
                or not authorize(fresh, identity)[1]
            )
            if account:
                row.vendor_account_ref = account
                cleanup.remember(row)
                if lease.owns(saved, row):
                    saved.vendor_account_ref = account
                    saved.save(update_fields=["vendor_account_ref", "updated_at"])
        if stale:
            raise ConnectionRefused("revoked")
        return link
    finally:
        with transaction.atomic():
            locked_bindings().get(pk=binding.pk)
            saved = Connection.objects.select_for_update().get(pk=row.pk)
            lease.finish(row, saved)


def purge_gateway(row: Connection) -> bool:
    """Purge cached gateway credentials for the connection's org and server."""
    return bool(gateway.purge(str(row.binding.organization_id), row.binding.server_id))


def revoke_vendor(row: Connection, *, offboard: bool = False) -> Revocation:
    """Execute durable partner revocation across all recorded consent generations."""
    return cleanup.run(row, _revoke_one, offboard=offboard)


def _revoke_one(row: Connection, *, offboard: bool = False) -> Revocation:
    if row.binding.credential.status != "active":
        return Revocation("unconfirmed", "credential_inactive")
    api = vendor_client(row.binding)
    if isinstance(api, Pipedream) and offboard:
        return api.offboard(row.vendor_subject)
    account = row.vendor_account_ref
    if not account:
        if isinstance(api, Pipedream):
            account = api.account(row.vendor_subject, row.binding.app_slug) or ""
        elif row.encrypted_session and len(row.binding.toolkits) == 1:
            account = (
                api.account(
                    str(decrypt_token(row.encrypted_session)), row.binding.toolkits[0]
                )
                or ""
            )
        if account:
            Connection.objects.filter(
                pk=row.pk,
                version=row.version,
                consent_generation=row.consent_generation,
            ).update(vendor_account_ref=account)
            row.vendor_account_ref = account
    result = (
        api.disconnect(account) if account else Revocation("unconfirmed", "no_account")
    )
    if isinstance(api, Pipedream):
        return result
    session = (
        api.offboard(str(decrypt_token(row.encrypted_session)))
        if row.encrypted_session
        else Revocation("confirmed")
    )
    for outcome in ("pending", "unconfirmed"):
        for item in (result, session):
            if item.outcome == outcome:
                return item
    return Revocation("confirmed")


def disconnect(connection_id: UUID, *, offboard: bool = False) -> Connection:
    """Locally revoke, purge gateway cache, and revoke partner handles for a connection."""
    binding_id = Connection.objects.values_list("binding_id", flat=True).get(
        pk=connection_id
    )
    with transaction.atomic():
        binding = locked_bindings().get(pk=binding_id)
        row = Connection.objects.select_for_update().get(pk=connection_id)
        row.binding = binding
        lease.recover(row)
        if row.status != "revoked" or (offboard and not row.offboard_requested):
            row.offboard_requested = row.offboard_requested or offboard
            row.status = "revoked"
            row.version += 1
            row.vendor_revoke_pending = True
            row.vendor_revoke_outcome = "pending"
            row.gateway_purge_pending = True
            row.save()
            _receipt(row, "local_revoke", Revocation("confirmed"))
        cleanup.remember(row)
    purged: bool | None = None
    result: Revocation | None = None
    if row.gateway_purge_pending:
        try:
            purged = purge_gateway(row)
        except (OSError, ValueError, RuntimeError):
            logger.warning("mcp_vendor_gateway_purge_failed", connection_id=str(row.pk))
            purged = False
    if row.vendor_revoke_pending and not row.connect_pending:
        try:
            result = (
                revoke_vendor(row, offboard=True)
                if row.offboard_requested
                else revoke_vendor(row)
            )
        except (VendorUnavailable, OSError, ValueError, RuntimeError):
            logger.warning("mcp_vendor_revoke_failed", connection_id=str(row.pk))
            result = Revocation("pending", "vendor_unavailable")
    with transaction.atomic():
        locked_bindings().get(pk=binding_id)
        saved = Connection.objects.select_for_update().get(pk=connection_id)
        if saved.version != row.version or saved.status != "revoked":
            return saved
        if purged is not None and saved.gateway_purge_pending:
            saved.gateway_purge_pending = not purged
            _receipt(
                saved,
                "gateway_purge",
                Revocation(
                    "confirmed" if purged else "pending",
                    "" if purged else "purge_failed",
                ),
            )
        if (
            result is not None
            and saved.vendor_revoke_pending
            and not saved.connect_pending
        ):
            saved.vendor_revoke_outcome = result.outcome
            saved.vendor_revoke_pending = result.outcome == "pending"
            if binding.vendor == "pipedream" and result.reason == "not_documented":
                _receipt(saved, "partner_record_delete", Revocation("confirmed"))
            _receipt(saved, "vendor_revocation", result)
            if not saved.vendor_revoke_pending:
                saved.encrypted_session = saved.encrypted_endpoint = None
                saved.vendor_account_ref = ""
        saved.save()
    return saved


def offboard_member(org_id: object, user_id: object) -> None:
    """Offboard all partner connections for a member after membership removal commits."""
    if not enabled() or org_id is None or user_id is None:
        return
    ids = Connection.objects.filter(
        binding__organization_id=str(org_id), user_id=str(user_id)
    ).values_list("id", flat=True)
    for connection_id in list(ids):
        disconnect(connection_id, offboard=True)


def disable_binding(binding_id: UUID, *, delete: bool = False) -> Binding:
    """Disable a partner binding, offboard its connections, and optionally delete it once clean."""
    with transaction.atomic():
        binding = locked_bindings().get(pk=binding_id)
        binding.enabled = False
        binding.version += 1
        binding.save(update_fields=["enabled", "version"])
    for pk in list(
        Connection.objects.filter(binding_id=binding_id).values_list("pk", flat=True)
    ):
        disconnect(pk, offboard=True)
    with transaction.atomic():
        binding = locked_bindings().get(pk=binding_id)
        if delete:
            if (
                binding.connections.filter(gateway_purge_pending=True).exists()
                or binding.connections.filter(vendor_revoke_pending=True).exists()
                or binding.connections.filter(connect_pending=True).exists()
            ):
                raise ConnectionRefused("cleanup_pending")
            binding.delete()
    return binding
