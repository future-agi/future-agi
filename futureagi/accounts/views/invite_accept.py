"""Explicit invite acceptance endpoint for existing active users."""

from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import is_support_session
from accounts.invite_tokens import parse_existing_user_invite_token
from accounts.models.organization_invite import OrganizationInvite
from django.db import transaction

from accounts.permissions import RefuseOrgApiKeyChanges
from accounts.services.builder_plan_limit import (
    active_builder_user_ids,
    enforce_builders_plan_limit,
    is_builder_level,
)
from accounts.serializers.contracts import ACCOUNTS_ERROR_RESPONSES
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

INVALID_INVITE_MESSAGE = "Invitation link is invalid or has expired."
MISMATCH_USER_MESSAGE = (
    "You are logged in as a different user. "
    "Please logout first to use this invitation link."
)
SUPPORT_SESSION_MESSAGE = "Support sessions cannot accept organization invitations."


class ExistingUserInvitePreviewQuerySerializer(serializers.Serializer):
    token = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        trim_whitespace=True,
        help_text="Signed invite token from the invitation email.",
    )


class ExistingUserInviteAcceptRequestSerializer(serializers.Serializer):
    token = serializers.CharField(
        required=True,
        allow_blank=False,
        trim_whitespace=True,
        help_text="Signed invite token from the invitation email.",
    )


class ExistingUserInvitePreviewResponseSerializer(serializers.Serializer):
    valid = serializers.BooleanField()
    invite_id = serializers.UUIDField()
    organization_id = serializers.UUIDField()
    org_name = serializers.CharField()
    email = serializers.EmailField()
    invited_by = serializers.CharField(allow_blank=True)


class ExistingUserInviteAcceptResponseSerializer(serializers.Serializer):
    accepted = serializers.BooleanField()
    invite_id = serializers.UUIDField()
    organization_id = serializers.UUIDField()
    org_name = serializers.CharField()


class ExistingUserInviteAcceptAPIView(APIView):
    """Preview or accept a pending organization invite for an existing user.

    GET  /accounts/organization/invite/accept/?token=<token>
        Validate the signed invite token for the authenticated user without
        mutating membership or invite state.

    POST /accounts/organization/invite/accept/
        Accept the pending organization invite bound to the signed token and
        activate the user's organization and workspace memberships.
    """

    permission_classes = [IsAuthenticated, RefuseOrgApiKeyChanges]
    workspace_write_exempt = True

    def _resolve_invite(self, request, token):
        gm = GeneralMethods()
        if is_support_session(request):
            return None, gm.forbidden_response(SUPPORT_SESSION_MESSAGE)

        user = request.user
        if user.is_deactivated or not user.is_active:
            return None, gm.bad_request(INVALID_INVITE_MESSAGE)

        payload = parse_existing_user_invite_token(token)
        if payload is None:
            return None, gm.bad_request(INVALID_INVITE_MESSAGE)

        if str(user.pk) != payload["user_id"]:
            return None, gm.custom_error_response(
                status.HTTP_403_FORBIDDEN,
                MISMATCH_USER_MESSAGE,
                code="authenticated_user_mismatch",
            )

        invite = (
            OrganizationInvite.pending_for(user)
            .select_related("organization", "invited_by")
            .filter(
                pk=payload["invite_id"],
                organization_id=payload["organization_id"],
            )
            .first()
        )
        if invite is None or invite.is_expired:
            return None, gm.bad_request(INVALID_INVITE_MESSAGE)

        return invite, None

    @validated_request(
        query_serializer=ExistingUserInvitePreviewQuerySerializer,
        responses={
            200: ExistingUserInvitePreviewResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
    )
    def get(self, request):
        token = (request.validated_query_data.get("token") or "").strip()
        invite, error_response = self._resolve_invite(request, token)
        if error_response is not None:
            return error_response

        org = invite.organization
        org_name = org.display_name or org.name
        invited_by_name = invite.invited_by.name if invite.invited_by else ""
        return Response(
            {
                "valid": True,
                "invite_id": str(invite.pk),
                "organization_id": str(org.pk),
                "org_name": org_name,
                "email": request.user.email,
                "invited_by": invited_by_name,
            },
            status=status.HTTP_200_OK,
        )

    @validated_request(
        request_serializer=ExistingUserInviteAcceptRequestSerializer,
        responses={
            200: ExistingUserInviteAcceptResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        token = request.validated_data["token"]
        invite, error_response = self._resolve_invite(request, token)
        if error_response is not None:
            return error_response

        try:
            with transaction.atomic():
                if is_builder_level(invite.level) and (
                    request.user.pk
                    not in active_builder_user_ids(
                        invite.organization, [request.user.pk]
                    )
                ):
                    enforce_builders_plan_limit(invite.organization, increment=1)
                invite.accept(request.user)
        except ValueError:
            return GeneralMethods().bad_request(INVALID_INVITE_MESSAGE)

        org = invite.organization
        org_name = org.display_name or org.name
        return Response(
            {
                "accepted": True,
                "invite_id": str(invite.pk),
                "organization_id": str(org.pk),
                "org_name": org_name,
            },
            status=status.HTTP_200_OK,
        )
