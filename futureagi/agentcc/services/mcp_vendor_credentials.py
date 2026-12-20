"""Authoritative, fail-closed end-user authorization and JIT vendor credential custody."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import uuid
from datetime import timedelta
from typing import TypedDict

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.models import User
from agentcc.mcp_personal_auth import is_individual_member
from agentcc.models.mcp_vendor import AgentccMCPVendorAudit as Audit
from agentcc.models.mcp_vendor import AgentccMCPVendorBinding as Binding
from agentcc.models.mcp_vendor import AgentccMCPVendorConnection as Connection
from agentcc.services import gateway_client, managed_connector_catalog
from agentcc.services.credential_manager import decrypt_token
from agentcc.services.mcp_vendor_composio import Composio
from agentcc.services.mcp_vendor_http import VendorUnavailable, origin
from agentcc.services.mcp_vendor_pipedream import Pipedream
from agentcc.services.mcp_vendor_state import current, locked_bindings

ASSERTED = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@|+=-]{0,127}\Z")
SERVER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
MIN_INTERNAL_SECRET_CHARS = 32


class EndUserIdentity(TypedDict):
    source: str
    id: str


def enabled() -> bool:
    """Return whether MCP partner vendor connections are opted in (default OFF)."""
    return getattr(settings, "AGENTCC_MCP_VENDORS_ENABLED", False) is True


def internal_mcp_secret() -> str | None:
    """Return the internal gateway secret when configured (>=32 chars, distinct from admin token)."""
    value = managed_connector_catalog.internal_mcp_secret()
    if not isinstance(value, str) or len(value) < MIN_INTERNAL_SECRET_CHARS:
        return None
    admin = gateway_client.AGENTCC_ADMIN_TOKEN or ""
    if admin and hmac.compare_digest(value.encode(), admin.encode()):
        return None
    return value


def valid_request(body: object) -> bool:
    """Validate the internal gateway vendor credential request payload."""
    if not isinstance(body, dict) or set(body) - {
        "org_id",
        "server_id",
        "vendor",
        "end_user",
        "refresh",
    }:
        return False
    identity = body.get("end_user")
    if not isinstance(identity, dict) or set(identity) != {"source", "id"}:
        return False
    if (
        identity["source"] not in ("member", "asserted")
        or not isinstance(identity["id"], str)
        or not 1 <= len(identity["id"]) <= 128
    ):
        return False
    server_id = body.get("server_id")
    if not isinstance(server_id, str) or not SERVER.fullmatch(server_id):
        return False
    if body.get("vendor") not in ("pipedream", "composio") or (
        "refresh" in body and type(body["refresh"]) is not bool
    ):
        return False
    try:
        org_id = body.get("org_id")
        if not isinstance(org_id, str):
            return False
        uuid.UUID(org_id)
        if identity["source"] == "member":
            uuid.UUID(identity["id"])
    except (ValueError, TypeError, AttributeError):
        return False
    return True


def identity_hash(org_id: object, source: str, subject: str) -> str:
    """Compute a 16-hex pseudonymous hash for vendor audit rows."""
    return hashlib.sha256(f"v1|{org_id}|{source}|{subject}".encode()).hexdigest()[:16]


def subject_key(org_id: object, source: str, subject: str) -> str:
    """Derive a stable pseudonymous partner end-user key via HMAC-SHA256."""
    key = getattr(settings, "AGENTCC_MCP_VENDOR_SUBJECT_KEY", "")
    if not isinstance(key, str) or len(key) < 32:
        raise VendorUnavailable()
    payload = json.dumps(
        ["mcp-vendor-subject-v1", str(org_id), source, subject], separators=(",", ":")
    )
    digest = hmac.new(key.encode(), payload.encode(), hashlib.sha256).digest()
    return "fau_" + base64.b32encode(digest).decode().rstrip("=").lower()


def authorize(binding: Binding, identity: EndUserIdentity) -> tuple[User | None, bool]:
    """Authorize ``identity`` against ``binding``'s organization and identity policy."""
    source, subject = identity["source"], identity["id"]
    if source == "member":
        try:
            user = User.objects.filter(pk=subject, is_active=True).first()
        except (ValueError, TypeError):
            return None, False
        return user, is_individual_member(
            user, binding.organization, allow_legacy=False
        )
    allowed = (
        binding.identity_policy == "member_or_asserted"
        and bool(ASSERTED.fullmatch(subject))
        and not subject.startswith("fau_")
    )
    return None, allowed


def vendor_client(binding: Binding) -> Pipedream | Composio:
    """Instantiate an authenticated partner client for ``binding`` from its vault credential."""
    credential = binding.credential
    if (
        credential.status != "active"
        or credential.organization_id != binding.organization_id
        or credential.server_id != binding.server_id
        or credential.scope != "shared"
    ):
        raise VendorUnavailable()
    raw = str(decrypt_token(credential.encrypted_secret))
    if binding.vendor == "pipedream":
        if origin(credential.origin) != origin("https://api.pipedream.com"):
            raise VendorUnavailable()
        try:
            values = json.loads(raw)
            if not isinstance(values, dict) or not all(
                isinstance(values.get(k), str) and values[k]
                for k in ("client_id", "client_secret")
            ):
                raise VendorUnavailable()
        except (ValueError, AttributeError):
            raise VendorUnavailable() from None
        return Pipedream(
            str(values["client_id"]),
            str(values["client_secret"]),
            binding.project_id,
            binding.environment,
            binding=binding,
        )
    if origin(credential.origin) != origin("https://backend.composio.dev") or not raw:
        raise VendorUnavailable()
    return Composio(raw)


def _not_connected(binding: Binding, identity: EndUserIdentity) -> dict[str, object]:
    if identity["source"] == "member":
        return {"error": "not_connected"}
    from agentcc.services.mcp_vendor_connections import ConnectionRefused, start

    try:
        link = start(binding.pk, identity)
    except ConnectionRefused:
        return {"error": "identity_refused"}
    return {"error": "not_connected", "connect_hint": link}


def refusal(
    binding: Binding,
    identity: EndUserIdentity,
    row: Connection | None = None,
) -> dict[str, object] | None:
    """Return a refusal payload if ``identity`` or ``row`` cannot receive a credential."""
    user, allowed = authorize(binding, identity)
    if not allowed:
        return {"error": "identity_refused"}
    credential = binding.credential
    if credential.status != "active":
        reason = (
            credential.status
            if credential.status in ("revoked", "expired", "needs_reauth")
            else "no_credential"
        )
        return {"error": reason}
    if not binding.enabled:
        return {"error": "no_credential"}
    if credential.token_expires_at and credential.token_expires_at <= timezone.now():
        return {"error": "expired"}
    if row is not None:
        if (
            row.status == "revoked"
            or row.gateway_purge_pending
            or row.vendor_revoke_pending
        ):
            return {"error": "revoked"}
        if row.connect_pending:
            return {"error": "not_connected"}
        if row.source != identity["source"] or (user and row.user_id != user.pk):
            return {"error": "identity_refused"}
    return None


def _grant(
    binding: Binding, row: Connection
) -> tuple[dict[str, object] | None, str | None]:
    api = vendor_client(binding)
    if isinstance(api, Pipedream):
        account = api.account(
            row.vendor_subject, binding.app_slug, row.vendor_account_ref
        )
        if not account:
            return None, None
        token = api.bearer()
        assert api.expires_at is not None
        answer: dict[str, object] = {
            "vendor": "pipedream",
            "access_token": token,
            "expires_at": api.expires_at.isoformat(),
            "project_id": binding.project_id,
            "environment": binding.environment,
            "app_slug": binding.app_slug,
            "external_user_id": row.vendor_subject,
            "account_id": account,
            "credential_version": row.version,
        }
        return answer, account
    if (
        len(binding.toolkits) != 1
        or not row.encrypted_session
        or not row.encrypted_endpoint
    ):
        return None, None
    session = str(decrypt_token(row.encrypted_session))
    if row.vendor_account_ref:
        api.pin_account(session, binding.toolkits[0], row.vendor_account_ref)
    account = api.account(session, binding.toolkits[0])
    if not account or (row.vendor_account_ref and account != row.vendor_account_ref):
        return None, None
    if not row.vendor_account_ref:
        api.pin_account(session, binding.toolkits[0], account)
    endpoint = str(decrypt_token(row.encrypted_endpoint))
    if origin(endpoint) != origin(api.base):
        raise VendorUnavailable()
    answer = {
        "vendor": "composio",
        "api_key": api.api_key,
        "endpoint": endpoint,
        "expires_at": (timezone.now() + timedelta(minutes=5)).isoformat(),
        "credential_version": row.version,
    }
    return answer, account


def _answer_request(body: dict[str, object]) -> dict[str, object]:
    raw_identity = body["end_user"]
    assert isinstance(raw_identity, dict)
    identity: EndUserIdentity = {
        "source": str(raw_identity["source"]),
        "id": str(raw_identity["id"]),
    }
    with transaction.atomic():
        binding = (
            locked_bindings()
            .filter(
                organization_id=str(body["org_id"]),
                server_id=body["server_id"],
                vendor=body["vendor"],
            )
            .first()
        )
        if binding is None:
            return {"error": "no_credential"}
        if not authorize(binding, identity)[1]:
            return {"error": "identity_refused"}
        if denied := refusal(binding, identity):
            return denied
        subject = subject_key(
            binding.organization_id, identity["source"], identity["id"]
        )
        row = (
            Connection.objects.select_for_update()
            .filter(binding=binding, end_user_key=subject)
            .first()
        )
        if denied := refusal(binding, identity, row):
            return denied
    if row is None:
        return _not_connected(binding, identity)
    answer, account = _grant(binding, row)
    with transaction.atomic():
        fresh = locked_bindings().filter(pk=binding.pk).first()
        saved = Connection.objects.select_for_update().filter(pk=row.pk).first()
        if (
            fresh is None
            or saved is None
            or not current(fresh, binding)
            or saved.version != row.version
        ):
            return {"error": "revoked"}
        if denied := refusal(fresh, identity, saved):
            return denied
        if answer and account:
            if saved.vendor_account_ref and saved.vendor_account_ref != account:
                return {"error": "not_connected"}
            saved.vendor_account_ref = account
            saved.status = "active"
            saved.save(update_fields=["vendor_account_ref", "status", "updated_at"])
    return answer or _not_connected(binding, identity)


def answer_request(body: dict[str, object]) -> dict[str, object]:
    """Answer a gateway vendor-credential lookup and record a pseudonymous audit row."""
    if not enabled() or not valid_request(body):
        return {"error": "identity_refused"}
    answer = _answer_request(body)
    end_user = body["end_user"]
    assert isinstance(end_user, dict)
    Audit.objects.create(
        organization_id=str(body["org_id"]),
        server_id=str(body["server_id"]),
        end_user_hash=identity_hash(
            body["org_id"], str(end_user["source"]), str(end_user["id"])
        ),
        outcome=str(answer.get("error", "issued")),
    )
    return answer
