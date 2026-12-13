"""Join an organization from the link in its invite email.

An invite to an address that already has an account is accepted only by
following the link in the invite email while signed in to that account. The
link's token shows the person controls the address the invite went to.
"""

import structlog
from rest_framework.permissions import IsAuthenticated
from rest_framework.throttling import SimpleRateThrottle, UserRateThrottle
from rest_framework.views import APIView

from accounts.invite_tokens import invite_join_token_generator
from accounts.models.organization_invite import OrganizationInvite
from accounts.permissions import RequiresIndependentAuth, RequiresUserSignIn
from accounts.serializers.contracts import ACCOUNTS_ERROR_RESPONSES
from accounts.serializers.rbac import (
    InviteJoinPreviewResponseSerializer,
    InviteJoinResponseSerializer,
)
from tfc.constants.levels import Level
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

# One answer for every refusal: a link for another account, a cancelled,
# accepted or expired invite, and a token that does not check all read alike.
INVITE_JOIN_LINK_REFUSED = "This invitation link is invalid or has expired."


class _CountsJoinsOnly:
    """Count only the join itself; reading what the link offers is not limited."""

    def allow_request(self, request, view):
        if request.method != "POST":
            return True
        return super().allow_request(request, view)


class InviteJoinUserThrottle(_CountsJoinsOnly, UserRateThrottle):
    scope = "invite_join_user"
    rate = "10/min"


class InviteJoinOfferThrottle(_CountsJoinsOnly, SimpleRateThrottle):
    scope = "invite_join_offer"
    rate = "20/hour"

    def get_cache_key(self, request, view):
        invite_id = view.kwargs.get("invite_id")
        if invite_id is None:
            return None
        return self.cache_format % {"scope": self.scope, "ident": str(invite_id)}


class InviteJoinAPIView(APIView):
    """
    GET  /accounts/organization/invite/join/{invite_id}/{token}/
         What the invite offers the signed-in account it was sent to.
    POST /accounts/organization/invite/join/{invite_id}/{token}/
         Accept it: the signed-in account joins the organization.

    Only the person's own signed-in session may join: not an API key, a
    connected app, a session support started for them, or a session scoped
    to a SAML organization.
    """

    permission_classes = [
        IsAuthenticated,
        RequiresUserSignIn,
        RequiresIndependentAuth,
    ]
    throttle_classes = [InviteJoinUserThrottle, InviteJoinOfferThrottle]
    _gm = GeneralMethods()

    def _offer(self, request, invite_id, token):
        """The pending offer this link names for this account, or the reason not."""
        user = request.user
        if user.is_deactivated:
            return None, "account_deactivated"
        offer = (
            OrganizationInvite.pending_for(user)
            .filter(pk=invite_id)
            .select_related("organization", "invited_by")
            .first()
        )
        if offer is None:
            return None, "no_pending_offer"
        if offer.is_expired:
            return None, "offer_expired"
        if not invite_join_token_generator.check_join_token(offer, user, token):
            return None, "token_mismatch"
        return offer, None

    def _refused(self, request, invite_id, reason):
        logger.info(
            "invite_join_refused",
            reason=reason,
            user_id=str(request.user.pk),
            invite_id=str(invite_id),
        )
        return self._gm.bad_request(INVITE_JOIN_LINK_REFUSED)

    @staticmethod
    def _organization_name(organization):
        return organization.display_name or organization.name

    @validated_request(
        responses={
            200: InviteJoinPreviewResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        }
    )
    def get(self, request, invite_id, token):
        offer, reason = self._offer(request, invite_id, token)
        if offer is None:
            return self._refused(request, invite_id, reason)
        inviter = offer.invited_by
        return self._gm.success_response(
            {
                "organization_name": self._organization_name(offer.organization),
                "org_level": offer.level,
                "org_role": Level.to_org_string(offer.level),
                "invited_by": (inviter.name if inviter is not None else "") or "",
            }
        )

    @validated_request(
        responses={200: InviteJoinResponseSerializer, **ACCOUNTS_ERROR_RESPONSES}
    )
    def post(self, request, invite_id, token):
        offer, reason = self._offer(request, invite_id, token)
        if offer is None:
            return self._refused(request, invite_id, reason)
        try:
            offer.accept(request.user)
        except ValueError:
            # Cancelled, accepted, expired or moved to another account since
            # the read above; accept() re-checks each under its locks.
            return self._refused(request, invite_id, "accept_refused")
        organization = offer.organization
        logger.info(
            "invite_joined_by_link",
            user_id=str(request.user.pk),
            organization_id=str(organization.id),
        )
        return self._gm.success_response(
            {
                "organization_id": str(organization.id),
                "organization_name": self._organization_name(organization),
            }
        )
