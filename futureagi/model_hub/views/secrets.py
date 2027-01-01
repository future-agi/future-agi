from django.db import transaction
from rest_framework import viewsets
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated

from accounts.permissions import RefusesSupportSession
from integrations.services.credentials import EncryptionKeyNotConfigured
from model_hub.serializers.develop_dataset import SecretSerializer
from model_hub.utils.credential_encryption import log_credential_write_refused
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.general_methods import GeneralMethods


class SecretViewSet(BaseModelViewSetMixinWithUserOrg, viewsets.ModelViewSet):
    """
    ViewSet for managing secrets.
    Provides CRUD operations with organization-level isolation.
    """

    serializer_class = SecretSerializer
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def get_permissions(self):
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        # A session started by support reads masked secrets but never changes them.
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def create(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                return super().create(request, *args, **kwargs)
        except EncryptionKeyNotConfigured as exc:
            return self._gm.bad_request(
                log_credential_write_refused(exc, endpoint="secrets_create")
            )

    def update(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                return super().update(request, *args, **kwargs)
        except EncryptionKeyNotConfigured as exc:
            return self._gm.bad_request(
                log_credential_write_refused(exc, endpoint="secrets_update")
            )

    def get_queryset(self):
        """
        Get base queryset with automatic filtering from mixin
        """
        return super().get_queryset()

    def perform_create(self, serializer):
        """Automatically set the organization when creating a secret"""
        serializer.save(
            organization=getattr(self.request, "organization", None)
            or self.request.user.organization,
            workspace=getattr(self.request, "workspace", None),
        )

    def perform_update(self, serializer):
        """Ensure organization is maintained when updating a secret"""
        serializer.save(
            organization=getattr(self.request, "organization", None)
            or self.request.user.organization,
            workspace=getattr(self.request, "workspace", None),
        )

    def perform_destroy(self, instance):
        """Override destroy to implement soft delete"""
        instance.delete()
