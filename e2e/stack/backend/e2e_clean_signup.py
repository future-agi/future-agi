"""Clean actor provisioning. This module is never copied into product images."""

from uuid import UUID

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from accounts.utils import first_signup


@api_view(["POST"])
@permission_classes([AllowAny])
def clean_signup(request):
    # Explicit endpoint, not an email convention or public signup parameter.
    data = {
        key: request.data[key]
        for key in ("email", "full_name", "password")
        if key in request.data
    }
    if not data.get("password"):
        return Response({"error": "A password is required for test actors"}, status=400)
    first_signup(data, seed_demo_data=False)
    # Explicit opt-in on this test-image-only route. Ordinary actors remain
    # non-staff; this actor may view/change keys but is never a superuser.
    if request.data.get("key_administrator") is True:
        from django.contrib.auth.models import Permission

        from accounts.models import User

        actor = User.objects.get(email=data["email"])
        actor.is_staff = True
        actor.save(update_fields=["is_staff"])
        actor.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="accounts",
                codename__in=["view_orgapikey", "change_orgapikey"],
            )
        )
    return Response({"status": "success"})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def existing_user_invite_token(request):
    """Return the signed explicit-accept token for the caller's own pending invite.

    E2E stacks run Django's console email backend rather than SMTP, so an active
    user invited to a second organization reads their signed accept token here
    and still submits it to the unmodified POST /accounts/organization/invite/accept/
    endpoint. Never copied into product images.
    """
    from accounts.invite_tokens import make_existing_user_invite_token
    from accounts.models.organization_invite import OrganizationInvite

    raw_org_id = (request.query_params.get("target_organization_id") or "").strip()
    try:
        org_uuid = UUID(raw_org_id)
    except ValueError:
        return Response(
            {"error": "Valid target_organization_id is required"}, status=400
        )

    invite = (
        OrganizationInvite.pending_for(request.user)
        .filter(organization_id=org_uuid)
        .order_by("-created_at")
        .first()
    )
    if invite is None or invite.is_expired:
        return Response({"error": "No pending invite found"}, status=404)

    return Response({"token": make_existing_user_invite_token(request.user, invite)})
