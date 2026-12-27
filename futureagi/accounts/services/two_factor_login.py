"""What a passed two-factor challenge mints. HTTP-free: the verify views only
build the response and its cookies."""

from typing import TypedDict

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.services.organization_access import select_login_membership
from accounts.services.token_service import CredentialStateChanged, issue_tokens
from accounts.services.two_factor_challenge import (
    TwoFactorChallenge,
    begun_with_current_password,
    consume_challenge,
)
from tfc.constants.roles import OrganizationRoles


class TwoFactorLogin(TypedDict):
    tokens: dict[str, str | bool]
    is_saml: bool


class TwoFactorLoginRefused(Exception):
    """The SAML login the challenge completes can no longer mint a credential."""

    def __init__(self, attempt_id: str, reason: str):
        self.attempt_id = attempt_id
        self.reason = reason
        super().__init__(reason)


def compute_new_org_flag(
    user: User, membership: OrganizationMembership | None = None
) -> bool:
    """Match POST /accounts/token/: True when login org is_new and user is Owner."""
    if membership is None:
        membership = select_login_membership(user)
    if membership is None or membership.organization is None:
        return False
    return bool(
        membership.organization.is_new
        and membership.role == OrganizationRoles.OWNER.value
    )


def complete_two_factor_login(
    user: User, challenge: TwoFactorChallenge
) -> TwoFactorLogin:
    """Mint the session a passed challenge stands for.

    A challenge issued by SAML completion mints the SAML-scoped access token
    (no refresh token), as the SAML sign-in without 2FA does; any other mints a
    regular session. Raises ``TwoFactorLoginRefused`` when the SAML login is no
    longer valid, and ``CredentialStateChanged`` when the password changed since the
    challenge was made, here or in ``issue_tokens``.
    """
    if not begun_with_current_password(challenge, user):
        raise CredentialStateChanged("Credentials changed; sign in again.")
    if "saml" not in challenge:
        tokens = issue_tokens(user, interactive=True)
        membership = select_login_membership(user)
        if membership is not None and membership.organization is not None:
            org_id = str(membership.organization.id)
            user.update_config(
                selected_organization_id=org_id,
                currentOrganizationId=org_id,
            )
        return {
            "tokens": {
                **tokens,
                "new_org": compute_new_org_flag(user, membership=membership),
            },
            "is_saml": False,
        }

    # saml2_auth.services imports accounts modules at load.
    from saml2_auth.services import SamlDenied, issue_token

    saml = challenge["saml"]
    try:
        access = issue_token(
            attempt_id=saml["attempt_id"],
            user=user,
            not_on_or_after=saml["not_on_or_after"],
        )
    except SamlDenied as exc:
        raise TwoFactorLoginRefused(saml["attempt_id"], exc.reason) from exc
    return {"tokens": {"access": access, "new_org": False}, "is_saml": True}


def refuse_two_factor_login(challenge_id: str, exc: TwoFactorLoginRefused) -> None:
    """End the challenge and record the SAML login as failed."""
    from saml2_auth.services import record_failure

    consume_challenge(challenge_id)
    record_failure(exc.attempt_id, exc.reason)
