import uuid

from django.db import models

from tfc.utils.base_model import BaseModel


class AuthTokenType(models.TextChoices):
    ACCESS = "access"
    REFRESH = "refresh"
    # A mailed password-reset link. Never a session: every bearer path
    # requires ACCESS, and reset confirmation accepts only this type.
    PASSWORD_RESET = "password_reset"


class AuthTokenOrigin(models.TextChoices):
    SAML = "saml"


class AuthToken(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        "accounts.User", on_delete=models.CASCADE, related_name="auth_tokens"
    )
    last_used_at = models.DateTimeField(null=True, blank=True)
    auth_type = models.CharField(
        max_length=255, blank=True, null=True, choices=AuthTokenType.choices
    )
    is_active = models.BooleanField(default=True)
    auth_origin = models.CharField(
        max_length=16, choices=AuthTokenOrigin.choices, null=True, blank=True
    )
    scoped_organization = models.ForeignKey(
        "accounts.Organization",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="scoped_auth_tokens",
    )
    origin_idp = models.ForeignKey(
        "saml2_auth.SAMLMetadataModel",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="saml_auth_tokens",
    )
    origin_idp_generation = models.IntegerField(null=True, blank=True)
    # The last time FutureAGI itself checked THIS person's credential interactively
    # (password, passkey, or a forced SSO re-check) in the session this ACCESS token
    # is (its id is the `sid`). Only those checks write it, and only with the server
    # clock: never refresh, minting assertions, silent SSO, remember-me, extension,
    # a role or workspace switch, or another session. Null: never checked here.
    interactive_auth_at = models.DateTimeField(null=True, blank=True)
    # The IdP's `amr` for an SSO step-up, passed through to the host assertion only while
    # `interactive_auth_at` stands (accounts.services.step_up). Null: none was sent.
    interactive_amr = models.JSONField(null=True, blank=True)
    # When this session last STARTED an SSO step-up, recorded before the redirect to the IdP.
    # The callback stamps only for the start it names and only when the IdP's auth_time is at
    # or after it; a newer start replaces an older one. Null: none pending.
    step_up_started_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Auth Token {self.id}"

    class Meta:
        db_table = "accounts_auth_token"
        ordering = ["-created_at"]


AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES = 2 * 24 * 60  # 2 days
# From created_at; reset_password.html tells the user the link lasts 1 hour.
PASSWORD_RESET_TOKEN_EXPIRATION_TIME_IN_MINUTES = 60
REFRESH_TOKEN_EXPIRATION_TIME_IN_SECONDS = 7 * 24 * 60 * 60  # 7 days

# The ``purpose`` a password reset link carries inside its encrypted payload.
# Only such a token sets a password, and it never signs a request in; a
# sign-in token carries no purpose.
PASSWORD_RESET_PURPOSE: str = "password_reset"

# The ``auth_origin`` of the row a password reset link names. Such a row only
# backs the link: it is never a session, so it never authenticates a request
# and its ``last_used_at`` never moves. Kept outside ``AuthTokenOrigin`` so the
# field's choices, and with them the migration state, stay as they are.
PASSWORD_RESET_ORIGIN: str = "password_reset"

# The ``auth_origin`` of both rows of a session a support operator starts for a
# user (SOS). Such a session signs in as the user, but it is not the user's own
# sign-in: it never adds a sign-in factor, mints a key or approves a connected
# app. An access row a refresh exchange issues keeps its refresh row's origin.
# Kept outside ``AuthTokenOrigin`` for the same reason as the reset origin.
SOS_ORIGIN: str = "sos"
