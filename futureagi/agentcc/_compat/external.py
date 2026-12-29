"""Compatibility fallbacks for optional accounts/tfc symbols on dev."""

from __future__ import annotations

from tfc.service_envelope import EnvelopeRejected

AUDIENCE = "omega-squad"
CLOCK_SKEW_MARGIN_SECONDS = 1
PURPOSE_CONSOLE_MODELS = "console_models"


class DelegationUnavailable(ValueError):
    """Raised when host assertion or service-grant signing is not configured."""


class HostAssertionSigner:
    """Fail-closed fallback when accounts.omega_session is not present."""

    @classmethod
    def from_environment(cls) -> HostAssertionSigner:
        raise DelegationUnavailable("Host assertion signer is not configured.")

    @classmethod
    def from_settings(cls) -> HostAssertionSigner:
        raise DelegationUnavailable("Host assertion signer is not configured.")


class _UnavailableServiceGrant:
    """Fail-closed placeholder when accounts.models.service_grant is not installed."""

    objects: object = None
    DoesNotExist = LookupError


ServiceGrant = _UnavailableServiceGrant


def current_kid() -> str:
    """Fail closed when envelope key configuration is not installed."""
    raise DelegationUnavailable("Envelope signing keys are not configured.")


def pair_keys(issuer: str, audience: str) -> dict[tuple[str, str, str], bytes]:
    """Fail closed when envelope pair keys are not installed."""
    raise DelegationUnavailable("Envelope signing keys are not configured.")


def live_person(
    org_id: object, user_id: object, workspace_id: str = "-"
) -> dict[str, str]:
    """Verify active organization membership when envelope_principals is absent."""
    from accounts.models.organization_membership import OrganizationMembership

    manager = getattr(
        OrganizationMembership, "no_workspace_objects", OrganizationMembership.objects
    )
    is_member = manager.filter(
        user_id=str(user_id),
        organization_id=str(org_id),
        is_active=True,
        deleted=False,
    ).exists()
    if not is_member:
        raise EnvelopeRejected()
    return {
        "org_id": str(org_id),
        "user_id": str(user_id),
        "workspace_id": str(workspace_id),
    }


class DurableNonceStore:
    """Fail-closed nonce store fallback when accounts.services.envelope_store is absent."""

    def consume(
        self,
        audience: str,
        identifier: str,
        iat: int,
        exp: int,
        now: int,
    ) -> bool:
        return False


def issue_person_grant(
    *,
    kind: str,
    org: object,
    user: object,
    workspace: object = None,
    sub: str,
    ttl: int,
    models: list[str] | None = None,
    ee: str | None = None,
    now: int | None = None,
) -> tuple[str, dict[str, object], object]:
    """Fail closed when accounts.services.service_grants is not installed."""
    raise DelegationUnavailable("Service grants are not configured.")


BatchSubmissionIntent = _UnavailableServiceGrant
BatchCancellationIntent = _UnavailableServiceGrant


def publish_grant_revocation(*args: object, **kwargs: object) -> None:
    return None


def revoke_grants(*args: object, **kwargs: object) -> int:
    return 0


def revoke_person_grants(*args: object, **kwargs: object) -> int:
    return 0
