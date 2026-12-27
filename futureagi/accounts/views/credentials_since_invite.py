"""The signed-in person's own API keys and MCP grants made since a password was
set on their account through an invite link, with Revoke and Revoke all."""

from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import RequiresIndependentAuth
from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    AccountsEmptyRequestSerializer,
)
from accounts.serializers.credentials_since_invite import (
    CredentialRevokeRequestSerializer,
    CredentialRevokeResponseSerializer,
    CredentialsSinceInviteResponseSerializer,
)
from accounts.services.credentials_since_invite import (
    list_credentials,
    revoke_all_credentials,
    revoke_credential,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods


class NotAnApiKey(BasePermission):
    """Only a person signed in to the app reviews their account, not a call
    made with an API key."""

    message = "Sign in to the app to review access on your account."

    def has_permission(self, request, view) -> bool:
        return getattr(request, "org_api_key", None) is None


class _OwnAccountView(APIView):
    # The listing and revokes span every organization the account is in, so a
    # session signed in through one organization's SAML is refused.
    permission_classes = [IsAuthenticated, NotAnApiKey, RequiresIndependentAuth]
    # Every role may review and revoke what their own account made.
    workspace_write_exempt = True
    _gm = GeneralMethods()


class CredentialsSinceInviteView(_OwnAccountView):
    """GET /accounts/credentials-since-invite/"""

    @validated_request(
        responses={
            200: CredentialsSinceInviteResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        }
    )
    def get(self, request):
        listing = list_credentials(request.user)
        return Response(CredentialsSinceInviteResponseSerializer(listing).data)


class CredentialRevokeView(_OwnAccountView):
    """POST /accounts/credentials-since-invite/revoke/"""

    @validated_request(
        request_serializer=CredentialRevokeRequestSerializer,
        responses={
            200: CredentialRevokeResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        revoked = revoke_credential(
            request.user,
            request.validated_data["kind"],
            request.validated_data["id"],
        )
        if not revoked:
            return self._gm.not_found("Nothing to revoke.")
        return Response(CredentialRevokeResponseSerializer({"revoked": 1}).data)


class CredentialRevokeAllView(_OwnAccountView):
    """POST /accounts/credentials-since-invite/revoke-all/"""

    @validated_request(
        request_serializer=AccountsEmptyRequestSerializer,
        responses={
            200: CredentialRevokeResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        revoked = revoke_all_credentials(request.user)
        return Response(CredentialRevokeResponseSerializer({"revoked": revoked}).data)
