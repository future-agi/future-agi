"""Who may read the API schema (``/swagger.json``, ``/swagger.yaml``, ``/docs/``)."""

from django.conf import settings
from rest_framework.permissions import BasePermission


class APISchemaAccess(BasePermission):
    """Anyone when ``API_SCHEMA_PUBLIC`` is on (the self-hosted default);
    otherwise only a signed-in user or a valid API key."""

    def has_permission(self, request, view):
        if getattr(settings, "API_SCHEMA_PUBLIC", False):
            return True
        user = getattr(request, "user", None)
        return bool(user and user.is_authenticated)
