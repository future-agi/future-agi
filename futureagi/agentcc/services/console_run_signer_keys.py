"""Operator-managed Ed25519 public key registry for the console-run signer.

Only the operator management command calls ``add_key`` and ``revoke_key``.
The sign route reads ``active_key`` and the authorization route reads
``registered_deployment``. Every mutation is audit-logged with key id,
deployment, and operator, never with raw key bytes.
"""

from __future__ import annotations

import base64
import re

import structlog
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from django.db import connection, transaction
from django.utils import timezone

from agentcc.models.console_run_signer_key import (
    DEPLOYMENT_PATTERN,
    KID_PATTERN,
    MAX_ACTIVE_PER_DEPLOYMENT,
    AgentccConsoleRunSignerKey,
)

audit = structlog.get_logger("agentcc.console_run.audit")


class SignerKeyRefused(ValueError):
    """An operator request the registry refuses; the message is fixed text."""


def _public_key_bytes(encoded: object) -> bytes:
    if not isinstance(encoded, str) or not encoded.strip():
        raise SignerKeyRefused(
            "The public key must be 32 bytes base64url or an Ed25519 SPKI PEM."
        )
    text = encoded.strip()
    if "-----BEGIN PUBLIC KEY-----" in text:
        try:
            key = serialization.load_pem_public_key(text.encode("ascii"))
        except (UnicodeEncodeError, ValueError, TypeError):
            raise SignerKeyRefused(
                "The public key is not a valid PEM Ed25519 key."
            ) from None
        if not isinstance(key, Ed25519PublicKey):
            raise SignerKeyRefused("The public key is not an Ed25519 key.")
        return key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", text):
        raise SignerKeyRefused(
            "The public key must be 32 bytes base64url or an Ed25519 SPKI PEM."
        )
    raw = base64.urlsafe_b64decode(text + "=")
    try:
        Ed25519PublicKey.from_public_bytes(raw)
    except ValueError:
        raise SignerKeyRefused("The public key is not an Ed25519 key.") from None
    return raw


def _operator(operator: object) -> str:
    if not isinstance(operator, str) or not operator.strip() or len(operator) > 128:
        raise SignerKeyRefused("Name the operator (at most 128 characters).")
    return operator.strip()


def add_key(
    *,
    deployment: str | None,
    kid: str | None,
    public_key: str | None,
    operator: str | None,
) -> AgentccConsoleRunSignerKey:
    """Register an active Ed25519 public key for a deployment (at most two active)."""
    if not re.fullmatch(DEPLOYMENT_PATTERN, deployment or ""):
        raise SignerKeyRefused("The deployment id must match [A-Za-z0-9._-]{1,64}.")
    if not re.fullmatch(KID_PATTERN, kid or ""):
        raise SignerKeyRefused("The key id must match [A-Za-z0-9._-]{1,64}.")
    assert deployment is not None and kid is not None
    raw = _public_key_bytes(public_key)
    clean_operator = _operator(operator)
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                ["console-run-signer-key:" + deployment],
            )
        if AgentccConsoleRunSignerKey.objects.filter(kid=kid).exists():
            raise SignerKeyRefused("That key id is already registered.")
        active = AgentccConsoleRunSignerKey.objects.filter(
            deployment=deployment, revoked_at__isnull=True
        ).count()
        if active >= MAX_ACTIVE_PER_DEPLOYMENT:
            raise SignerKeyRefused(
                "This deployment already has two active keys; revoke one first."
            )
        row = AgentccConsoleRunSignerKey.objects.create(
            kid=kid,
            deployment=deployment,
            public_key=raw,
            created_by=clean_operator,
        )
    audit.info(
        "console_run_signer_key_added",
        kid=kid,
        deployment=deployment,
        operator=clean_operator,
    )
    return row


def revoke_key(*, kid: str | None, operator: str | None) -> AgentccConsoleRunSignerKey:
    """Revoke a registered signer key immediately and emit an audit log entry."""
    clean_operator = _operator(operator)
    with transaction.atomic():
        row = (
            AgentccConsoleRunSignerKey.objects.select_for_update()
            .filter(kid=kid)
            .first()
        )
        if row is None:
            raise SignerKeyRefused("No key has that id.")
        if row.revoked_at is not None:
            raise SignerKeyRefused("That key is already revoked.")
        row.revoked_at = timezone.now()
        row.revoked_by = clean_operator
        row.save(update_fields=["revoked_at", "revoked_by"])
    audit.info(
        "console_run_signer_key_revoked",
        kid=kid,
        deployment=row.deployment,
        operator=clean_operator,
    )
    return row


def active_key(kid: object) -> tuple[Ed25519PublicKey, str] | None:
    """Return the active Ed25519 public key and deployment for ``kid``, or None."""
    if not isinstance(kid, str) or not re.fullmatch(KID_PATTERN, kid):
        return None
    row = AgentccConsoleRunSignerKey.objects.filter(
        kid=kid, revoked_at__isnull=True
    ).first()
    if row is None:
        return None
    return Ed25519PublicKey.from_public_bytes(bytes(row.public_key)), row.deployment


def registered_deployment() -> str | None:
    """Return the single deployment with an active key, or None if zero or multiple."""
    deployments = set(
        AgentccConsoleRunSignerKey.objects.filter(revoked_at__isnull=True)
        .values_list("deployment", flat=True)
        .distinct()[:2]
    )
    return deployments.pop() if len(deployments) == 1 else None
