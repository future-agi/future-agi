"""Django as the OAuth 2.1 authorization server for MCP clients."""

from __future__ import annotations

import base64
from collections.abc import Iterable

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from accounts.models import Organization
from agentcc.models.mcp_tool_call import URL_MAX_LENGTH
from agentcc.services.credential_manager import ENCRYPTED_PREFIX

# A Fernet token: version byte 0x80, 8-byte timestamp, 16-byte IV, AES-CBC
# ciphertext of one or more 16-byte blocks, 32-byte HMAC; urlsafe base64.
_FERNET_VERSION = b"\x80"
_FERNET_OVERHEAD = 1 + 8 + 16 + 32
_AES_BLOCK = 16


def _is_fernet_token(text: str) -> bool:
    try:
        raw = base64.b64decode(text.encode("ascii"), altchars=b"-_", validate=True)
    except (UnicodeEncodeError, ValueError):
        return False
    ciphertext = len(raw) - _FERNET_OVERHEAD
    return (
        raw[:1] == _FERNET_VERSION
        and ciphertext >= _AES_BLOCK
        and ciphertext % _AES_BLOCK == 0
    )


class EncryptedAtRestModel(models.Model):
    """Refuses to store a clear-text value in any field named in ``ENCRYPTED_FIELDS``.

    Each such field holds ``enc::`` plus a Fernet token, written through
    ``agentcc.services.credential_manager.encrypt_token``. The check is
    structural and needs no key: ``encrypt_token`` passes through any value
    that already starts with ``enc::``, so the prefix alone does not prove
    encryption. ``None`` is allowed for a nullable field. The error never
    carries the value: it may be a secret.
    """

    ENCRYPTED_FIELDS: tuple[str, ...] = ()

    class Meta:
        abstract = True

    def clean(self) -> None:
        super().clean()
        self._refuse_unencrypted(self.ENCRYPTED_FIELDS)

    def save(self, *args: object, **kwargs: object) -> None:
        update_fields = kwargs.get("update_fields")
        self._refuse_unencrypted(
            name
            for name in self.ENCRYPTED_FIELDS
            if update_fields is None
            or (
                isinstance(update_fields, (list, tuple, set, frozenset))
                and name in update_fields
            )
        )
        super().save(*args, **kwargs)  # type: ignore[arg-type]

    def _refuse_unencrypted(self, names: Iterable[str]) -> None:
        errors: dict[str, str] = {}
        for name in names:
            value = getattr(self, name)
            if value is None and self._meta.get_field(name).null:  # type: ignore[union-attr]
                continue
            if (
                not isinstance(value, str)
                or not value.startswith(ENCRYPTED_PREFIX)
                or not _is_fernet_token(value[len(ENCRYPTED_PREFIX) :])
            ):
                errors[name] = (
                    f"{name} must be written through CredentialManager "
                    "(agentcc.services.credential_manager.encrypt_token)."
                )
        if errors:
            raise ValidationError(errors)


class AgentccMCPOAuthClient(models.Model):
    """An MCP client: pre-registered, a client ID metadata document, or DCR."""

    class Kind(models.TextChoices):
        CIMD = "cimd"
        DCR = "dcr"
        PREREGISTERED = "preregistered"

    client_id = models.CharField(max_length=URL_MAX_LENGTH, unique=True)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    metadata = models.JSONField(default=dict, blank=True)
    redirect_uris = models.JSONField(default=list, blank=True)
    application_type = models.CharField(max_length=16, blank=True, default="")
    last_fetched_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "agentcc_mcp_oauth_client"

    def __str__(self) -> str:
        return f"{self.client_id} ({self.kind})"


class AgentccMCPOAuthConsent(models.Model):
    """A user's consent for a client to reach one resource in one org."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="agentcc_mcp_oauth_consents",
    )
    client = models.ForeignKey(
        AgentccMCPOAuthClient, on_delete=models.CASCADE, related_name="consents"
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="agentcc_mcp_oauth_consents",
    )
    scopes = models.JSONField(default=list, blank=True)
    resource = models.CharField(max_length=URL_MAX_LENGTH)
    granted_at = models.DateTimeField(default=timezone.now)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "agentcc_mcp_oauth_consent"

    def __str__(self) -> str:
        return f"consent {self.pk} client={self.client_id} user={self.user_id}"


class AgentccMCPOAuthRefreshToken(models.Model):
    """A refresh token, stored only as its hash; each use rotates it."""

    token_hash = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="agentcc_mcp_oauth_refresh_tokens",
    )
    client = models.ForeignKey(
        AgentccMCPOAuthClient, on_delete=models.CASCADE, related_name="refresh_tokens"
    )
    # The org the consent was given in; a refresh re-checks membership in it.
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="agentcc_mcp_oauth_refresh_tokens",
    )
    resource = models.CharField(max_length=URL_MAX_LENGTH)
    expires_at = models.DateTimeField()
    rotated_from = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
        blank=True,
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "agentcc_mcp_oauth_refresh_token"

    def __str__(self) -> str:
        # The hash is not the token, but it is still left out.
        return f"refresh token {self.pk} client={self.client_id} user={self.user_id}"


class AgentccMCPOAuthSigningKey(EncryptedAtRestModel):
    """An access-token signing key; the private half is stored encrypted."""

    ENCRYPTED_FIELDS = ("encrypted_private",)

    class Alg(models.TextChoices):
        ES256 = "ES256"

    class Status(models.TextChoices):
        ACTIVE = "active"
        RETIRING = "retiring"
        RETIRED = "retired"

    kid = models.CharField(max_length=64, unique=True)
    alg = models.CharField(max_length=8, choices=Alg.choices, default=Alg.ES256)
    encrypted_private = models.TextField()
    public_jwk = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.ACTIVE
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "agentcc_mcp_oauth_signing_key"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.kid} {self.alg} ({self.status})"

    def __repr__(self) -> str:
        return f"<AgentccMCPOAuthSigningKey {self.pk} {self}>"


class AgentccMCPRegistrationHost(models.Model):
    """The registration host an admin confirmed when saving an organization's
    dynamic-registration setup of a server. A registration POST at sign-in
    start, the first one or a re-registration, goes only to a registration
    endpoint on this host. No row (a setup saved before this was recorded, or
    a manual client) means no registration at sign-in."""

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    server_id = models.CharField(max_length=64)
    # A host name (at most 253) and, when the URL names one, ":" and its port.
    host = models.CharField(max_length=262)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
        blank=True,
    )
    confirmed_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "agentcc_mcp_registration_host"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "server_id"],
                name="agentcc_mcp_registration_host_one_per_server",
            )
        ]

    def __str__(self) -> str:
        return f"{self.server_id} registers at {self.host}"
