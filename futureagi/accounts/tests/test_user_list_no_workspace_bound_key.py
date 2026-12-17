import uuid

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.views.workspace_management import UserListAPIView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS

User = get_user_model()
pytestmark = pytest.mark.django_db


def test_user_list_handles_marked_no_workspace_request_without_attribute_error():
    clear_workspace_context()
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"NoWS Org {suffix}")
    member = User.objects.create_user(
        email=f"nows-member-{suffix}@example.com",
        password="test-password-123!",
        name="NoWS Member",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )

    factory = APIRequestFactory()
    request = factory.get("/accounts/users/")
    request.organization = org
    request.workspace = None
    setattr(request, NO_WORKSPACE_ACCESS, True)
    force_authenticate(request, user=member)

    view = UserListAPIView()
    view.request = view.initialize_request(request)
    view.request.organization = org
    view.request.workspace = None
    setattr(view.request, NO_WORKSPACE_ACCESS, True)

    response = view.get(view.request)
    assert response.status_code == 200
