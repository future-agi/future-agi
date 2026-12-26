from __future__ import annotations

from uuid import UUID

from django.db.models import QuerySet
from rest_framework import serializers
from rest_framework.exceptions import ParseError, PermissionDenied
from rest_framework.generics import ListAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request

from accounts.middleware.require_2fa import Require2FAMiddleware
from accounts.models.audit_log import AuditLog
from accounts.permissions import RefusesSupportSession, RefusesWorkspaceBoundKey
from tfc.constants.levels import Level
from tfc.ee_gating import EEFeature, check_ee_feature
from tfc.permissions.utils import get_org_membership
from tfc.utils.pagination import ExtendedPageNumberPagination


class AuditLogSerializer(serializers.ModelSerializer):
    actor_id = serializers.UUIDField(read_only=True, allow_null=True)

    class Meta:
        model = AuditLog
        fields = ("id", "created_at", "action", "scope", "actor_id", "target_id")
        read_only_fields = fields


class AuditLogPagination(ExtendedPageNumberPagination):
    max_page_size = 100


class AuditLogListView(ListAPIView):
    """List audit events for an organization administered by the caller."""

    http_method_names = ["get"]
    # These events cover the whole organization, so they are read as the
    # organization key is: not with a workspace-bound API key, which acts only in
    # its own workspace, nor from a session support started for the user.
    permission_classes = [
        IsAuthenticated,
        RefusesWorkspaceBoundKey,
        RefusesSupportSession,
    ]
    serializer_class = AuditLogSerializer
    pagination_class = AuditLogPagination

    def initial(self, request: Request, *args: object, **kwargs: object) -> None:
        header = request.headers.get("X-Organization-Id")
        if header is None and "organization_id" in request.query_params:
            raise ParseError("Use X-Organization-Id to select an organization.")
        try:
            selected_id = UUID(header) if header is not None else None
        except ValueError:
            raise ParseError("X-Organization-Id must be a UUID.") from None

        super().initial(request, *args, **kwargs)
        if selected_id is not None:
            organization = getattr(request, "organization", None)
            if organization is None or organization.pk != selected_id:
                raise PermissionDenied("Organization admin access required.")

    def get(self, request):
        # Apply the policy to the organization resolved during authentication.
        return Require2FAMiddleware(self.list)(request)

    def get_queryset(self) -> QuerySet[AuditLog]:
        if getattr(self, "swagger_fake_view", False):
            return AuditLog.objects.none()

        user = self.request.user
        organization = getattr(self.request, "organization", None)
        if organization is None or not user.is_active:
            raise PermissionDenied("Organization admin access required.")
        membership = get_org_membership(user, organization=organization)
        if membership is None or membership.level_or_legacy < Level.ADMIN:
            raise PermissionDenied("Organization admin access required.")

        check_ee_feature(EEFeature.AUDIT_LOGS, org_id=str(organization.pk))
        return (
            AuditLog.objects.filter(organization=organization)
            .only(*AuditLogSerializer.Meta.fields)
            .order_by("-created_at", "-id")
        )
