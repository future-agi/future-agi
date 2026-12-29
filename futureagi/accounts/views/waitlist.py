"""Launch waitlist endpoints. Both act only on the caller's own entry."""

from __future__ import annotations

import structlog
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from accounts.models.waitlist import WaitlistEntry
from accounts.serializers.contracts import (
    AccountsErrorResponseSerializer,
    WaitlistPostRequestSerializer,
    WaitlistStateResponseSerializer,
)
from accounts.waitlist import services
from accounts.waitlist.gate import waitlist_env_enabled
from tfc.utils.api_contracts import validated_api_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

WAITLIST_ERROR_RESPONSES = {
    400: AccountsErrorResponseSerializer,
    401: AccountsErrorResponseSerializer,
    403: AccountsErrorResponseSerializer,
    404: AccountsErrorResponseSerializer,
    429: AccountsErrorResponseSerializer,
}


class WaitlistPostThrottle(UserRateThrottle):
    """Counts every post submission, accepted or not."""

    scope = "waitlist_post"
    rate = "5/hour"


def _own_entry(request) -> WaitlistEntry | None:
    if not waitlist_env_enabled():
        return None
    return (
        WaitlistEntry.objects.select_related("organization")
        .filter(user_id=request.user.id)
        .first()
    )


@swagger_auto_schema(
    method="get",
    responses={200: WaitlistStateResponseSerializer, **WAITLIST_ERROR_RESPONSES},
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
@validated_api_request(
    responses={200: WaitlistStateResponseSerializer, **WAITLIST_ERROR_RESPONSES},
    document=False,
)
def waitlist_status_view(request):
    """The caller's waitlist screen state."""
    gm = GeneralMethods()
    entry = _own_entry(request)
    if entry is None:
        return gm.not_found()
    return gm.success_response(services.waitlist_state(entry))


@swagger_auto_schema(
    method="post",
    request_body=WaitlistPostRequestSerializer,
    responses={200: WaitlistStateResponseSerializer, **WAITLIST_ERROR_RESPONSES},
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
@throttle_classes([WaitlistPostThrottle])
@validated_api_request(
    request_serializer=WaitlistPostRequestSerializer,
    responses={200: WaitlistStateResponseSerializer, **WAITLIST_ERROR_RESPONSES},
    reject_unknown_fields=True,
    document=False,
)
def waitlist_post_view(request):
    """Share a post on X to move up to priority review. The link is never fetched."""
    gm = GeneralMethods()
    if _own_entry(request) is None:
        return gm.not_found()
    try:
        entry = services.submit_post(request.user, request.validated_data["url"])
    except services.PostNotAccepted as exc:
        return Response(
            build_error_envelope(
                {"url": [exc.message]},
                status_code=status.HTTP_400_BAD_REQUEST,
                code=exc.code,
            ),
            status=status.HTTP_400_BAD_REQUEST,
        )
    return gm.success_response(services.waitlist_state(entry))
