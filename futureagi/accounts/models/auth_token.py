import uuid
from typing import ClassVar

from django.db import models

from tfc.utils.base_model import (
    AllObjectsManager,
    BaseModel,
    BaseModelManager,
    NoWorkspaceFilterManager,
)


class AuthTokenType(models.TextChoices):
    ACCESS = "access"
    REFRESH = "refresh"


class AuthTokenOrigin(models.TextChoices):
    SAML = "saml"


class AuthTokenQuerySet(models.QuerySet):
    def delete(self):
        """Keep bulk deletes fast-delete while still closing sockets for active access tokens."""
        affected_user_ids = list(
            self.filter(
                is_active=True,
                deleted=False,
                auth_type=AuthTokenType.ACCESS.value,
            )
            .order_by()
            .values_list("user_id", flat=True)
            .distinct()
        )
        result = super().delete()
        if affected_user_ids:
            from sockets.membership import revalidate_user_sockets

            for user_id in affected_user_ids:
                revalidate_user_sockets(user_id)
        return result


class AuthTokenManager(BaseModelManager):
    _queryset_class = AuthTokenQuerySet


class AuthTokenAllObjectsManager(AllObjectsManager):
    _queryset_class = AuthTokenQuerySet


class AuthTokenNoWorkspaceManager(NoWorkspaceFilterManager):
    _queryset_class = AuthTokenQuerySet


class AuthToken(BaseModel):
    objects: ClassVar[AuthTokenManager] = AuthTokenManager()
    all_objects: ClassVar[AuthTokenAllObjectsManager] = AuthTokenAllObjectsManager()
    no_workspace_objects: ClassVar[AuthTokenNoWorkspaceManager] = (
        AuthTokenNoWorkspaceManager()
    )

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
    refresh_family = models.UUIDField(null=True, blank=True)
    # When FutureAGI itself last checked this person's credential interactively
    # (password, passkey, second factor, or step-up re-auth) for this ACCESS
    # row, set from the server clock (or a verified IdP auth_time on SSO step-up).
    # A refresh, an SSO/invite sign-in, a support session, and a reset link leave
    # it null. The Omega session exchange passes it on as the assertion's auth_time
    # and admits the session whatever its age.
    interactive_auth_at = models.DateTimeField(null=True, blank=True)
    # The IdP's `amr` for an SSO step-up, passed through to the host assertion
    # only while `interactive_auth_at` stands (accounts.services.step_up).
    # Null when none was sent or when a non-SSO step-up replaced it.
    interactive_amr = models.JSONField(null=True, blank=True)

    def __str__(self):
        return f"Auth Token {self.id}"

    class Meta:
        db_table = "accounts_auth_token"
        ordering = ["-created_at"]


AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES = 2 * 24 * 60  # 2 days
PASSWORD_RESET_TOKEN_EXPIRATION_MINUTES = 60
REFRESH_TOKEN_EXPIRATION_TIME_IN_SECONDS = 7 * 24 * 60 * 60  # 7 days

# The ``purpose`` a password reset link carries inside its encrypted payload.
# Only such a token sets a password, and it never signs a request in; a
# sign-in token carries no purpose.
PASSWORD_RESET_PURPOSE: str = "password_reset"

# The welcome email's set-password link is a reset link (same purpose, origin
# and confirm endpoint) whose encrypted payload also sets this claim to true.
# Such a link lives for WELCOME_LINK_EXPIRATION_MINUTES, which the email states;
# every other reset link keeps PASSWORD_RESET_TOKEN_EXPIRATION_MINUTES. A new
# reset request still retires it, like any other reset link.
WELCOME_LINK_CLAIM: str = "welcome"
WELCOME_LINK_EXPIRATION_MINUTES = 2 * 24 * 60  # 2 days

# The ``auth_origin`` of the row a password reset link names. Such a row only
# backs the link: it is never a session, so it never authenticates a request
# and its ``last_used_at`` never moves. Kept outside ``AuthTokenOrigin`` so the
# field's choices, and with them the migration state, stay as they are.
PASSWORD_RESET_ORIGIN: str = "password_reset"

# The ``auth_origin`` of a session a support operator starts for a user (SOS).
# Such a session signs in as the user, but it is not the user's own sign-in: it
# never adds a sign-in factor, mints a key or approves a connected app. A new
# support session is one access row with no refresh row. Older sessions also
# had a refresh row with this origin; an access row a refresh exchange issues
# keeps its refresh row's origin. Kept outside ``AuthTokenOrigin`` for the same
# reason as the reset origin.
SOS_ORIGIN: str = "sos"

# A support session's access row authenticates for at most this long after it
# was created, however recently it was used, and it cannot be renewed.
SOS_SESSION_LIFETIME_MINUTES = 60

# The ``auth_origin`` values for OAuth sign-in access rows, which are minted
# without a refresh sibling. Kept outside ``AuthTokenOrigin`` so the field's
# choices, and with them the migration state, stay as they are.
OAUTH_GOOGLE_ORIGIN: str = "oauth_google"
OAUTH_GITHUB_ORIGIN: str = "oauth_github"
OAUTH_MICROSOFT_ORIGIN: str = "oauth_microsoft"
