"""One fail-closed availability boundary for Enterprise provisioning."""

from django.conf import settings
from rest_framework.exceptions import APIException


class ProvisioningUnavailable(APIException):
    status_code = 503
    default_code = "feature_unavailable"
    default_detail = "Enterprise credential provisioning is unavailable."


def provisioning_enabled():
    """The switch for EE's service credentials (CN-7): ON unless the setting
    is explicitly False, and anything that is not a boolean True fails closed.
    It does not open ownerless agent-key minting, which has no switch
    (mcp_service_provisioning.agent_key_minting_enabled)."""
    return getattr(settings, "EE_SERVICE_PROVISIONING_ENABLED", True) is True


def deployment_grant_mint_enabled():
    """The operator's off-switch for the deployment-grant mint only: ON unless
    EE_DEPLOYMENT_GRANT_MINT_ENABLED is explicitly False, and anything that is
    not a boolean True fails closed. Listing and revoking grants stay available,
    and the ownerless agent-key gate is unrelated to it."""
    return getattr(settings, "EE_DEPLOYMENT_GRANT_MINT_ENABLED", True) is True


def agent_key_person_mint_enabled():
    """The operator's off-switch for the person-owned agent-key mint only: ON
    unless EE_AGENT_KEY_PERSON_MINT_ENABLED is explicitly False, and anything
    that is not a boolean True fails closed. Listing and revoking agent keys
    stay available, and the ownerless mint's own gate is unrelated to it."""
    return getattr(settings, "EE_AGENT_KEY_PERSON_MINT_ENABLED", True) is True


def require_provisioning():
    if not provisioning_enabled():
        raise ProvisioningUnavailable()


class ProvisioningAvailabilityMixin:
    def handle_exception(self, exc):
        if isinstance(exc, ProvisioningUnavailable):
            from rest_framework.response import Response

            from tfc.utils.api_errors import build_error_envelope

            return Response(
                build_error_envelope(
                    str(exc.detail), status_code=503, code=exc.default_code, details={}
                ),
                status=503,
            )
        return super().handle_exception(exc)  # type: ignore[misc]

    def initial(self, request, *args, **kwargs):
        # Refuse before authentication, tenant lookup, validation or replay recovery.
        require_provisioning()
        return super().initial(request, *args, **kwargs)  # type: ignore[misc]
