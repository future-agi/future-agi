"""Hosted connect for an app's own end users
(agentcc/docs/HOSTED-CONNECT-END-USERS.md).

An end user is ``(organization, external_user_id)``: the organization's own
opaque id for one of its users, asserted by the organization's API key. It is
never a Future AGI ``User``, so nothing here has a foreign key to one.
"""

import uuid

from django.db import models

from accounts.models import Organization

EXTERNAL_USER_ID_MAX_LENGTH = 128


class AgentccEndUser(models.Model):
    """One of an organization's own end users."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    external_user_id = models.CharField(max_length=EXTERNAL_USER_ID_MAX_LENGTH)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "agentcc_end_user"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "external_user_id"],
                name="agentcc_end_user_identity",
            )
        ]

    def __str__(self):
        return f"end user {self.pk} org={self.organization_id}"

    __repr__ = __str__


class AgentccEndUserConnectLink(models.Model):
    """One single-use hosted connect link. The sealed link itself is never
    stored; it names this row. ``used_at`` is set once, by the first open,
    and ``browser_hash`` is the hash of the cookie that open set."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    end_user = models.ForeignKey(
        AgentccEndUser, on_delete=models.CASCADE, related_name="connect_links"
    )
    server_id = models.CharField(max_length=64)
    success_redirect_uri = models.CharField(max_length=2048, blank=True, default="")
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    browser_hash = models.CharField(max_length=64, blank=True, default="")
    # The developer's backend confirmed this connection for the user it signed
    # in (account-linking CSRF control); a connection completes only after it.
    confirmed_at = models.DateTimeField(null=True, blank=True)
    # The connection finished (or was spent trying); a link connects once.
    completed_at = models.DateTimeField(null=True, blank=True)
    # Where the opening browser is sent with the connect proof in the URL
    # fragment; always on one of the org's registered return origins.
    return_url = models.CharField(
        max_length=2048, blank=True, default="", db_default=""
    )
    # SHA-256 of the one-time proof issued to the browser that opened the link,
    # when it expires and when the confirm spent it. The proof itself is never
    # stored.
    proof_hash = models.CharField(max_length=64, blank=True, default="", db_default="")
    proof_expires_at = models.DateTimeField(null=True, blank=True)
    proof_spent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "agentcc_end_user_connect_link"
        indexes = [
            models.Index(
                fields=["organization", "created_at"],
                name="agentcc_eu_link_org_created",
            )
        ]

    def __str__(self):
        return f"end user link {self.pk} {self.server_id}"

    __repr__ = __str__


class AgentccHostedConnectSettings(models.Model):
    """An organization's hosted connect settings: the exact URLs a link may
    send its end user to after connecting, and the origins a link's return URL
    (where the connect proof is delivered) may name. None configured: no
    redirect, and no link can be minted."""

    organization = models.OneToOneField(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    success_redirect_uris = models.JSONField(default=list, blank=True)
    return_origins = models.JSONField(default=list, blank=True, db_default=[])
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "agentcc_hosted_connect_settings"

    def __str__(self):
        return f"hosted connect settings org={self.organization_id}"
