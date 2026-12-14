"""Permissions for organization-scoped SAML configuration."""

from rest_framework.permissions import SAFE_METHODS, BasePermission

from accounts.permissions import RefusesSupportSession, RequiresUserSignIn
from tfc.permissions.rbac import IsOrganizationAdmin, IsOrganizationMember


class SAMLConfigPermission(BasePermission):
    """Members may read their IdP configuration; writes require an admin's own
    interactive sign-in (refusing API keys, legacy system keys, and SOS
    support sessions)."""

    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return IsOrganizationMember().has_permission(request, view)
        if not RequiresUserSignIn().has_permission(request, view):
            return False
        if not RefusesSupportSession().has_permission(request, view):
            return False
        return IsOrganizationAdmin().has_permission(request, view)
