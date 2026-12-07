import uuid

from django.db import models

from tfc.utils.base_model import BaseModel


class AuthTokenType(models.TextChoices):
    ACCESS = "access"
    REFRESH = "refresh"


class AuthTokenOrigin(models.TextChoices):
    SAML = "saml"


# Stored ``auth_origin`` values outside the field's choices on purpose, so
# the field definition, and its migrations, stay as they are. Only "saml"
# has a meaning elsewhere; every check for it compares that exact value.
# A refreshed access token keeps its refresh token's origin.
# The normal login view, by password, on an account with no second factor
# enrolled.
AUTH_ORIGIN_PASSWORD = "password"
# The normal login view, by password and then the second factor.
AUTH_ORIGIN_PASSWORD_2FA = "password_2fa"
# The invite link that activated the account and set its password.
AUTH_ORIGIN_INVITE_LINK = "invite_link"
# A passkey sign-in, with no password.
AUTH_ORIGIN_PASSKEY = "passkey"
# A passkey sign-in with a passkey added from a session that had not
# completed the second factor the account had enrolled then
# (``PASSKEYS_ADDED_WITHOUT_SECOND_FACTOR_KEY``).
AUTH_ORIGIN_PASSKEY_UNPROVEN = "passkey_unproven"
# A sign-in through an identity provider's OAuth callback. SAML sign-ins
# store AuthTokenOrigin.SAML. None of these asks for a second factor.
AUTH_ORIGIN_GOOGLE = "google"
AUTH_ORIGIN_GITHUB = "github"
AUTH_ORIGIN_MICROSOFT = "microsoft"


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

    def __str__(self):
        return f"Auth Token {self.id}"

    class Meta:
        db_table = "accounts_auth_token"
        ordering = ["-created_at"]


AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES = 2 * 24 * 60  # 2 days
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
