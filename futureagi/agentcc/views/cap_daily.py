import structlog
from rest_framework import status
from rest_framework.permissions import BasePermission
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization import Organization
from agentcc.permissions import IsAdminToken, is_gateway_admin
from agentcc.serializers.cap_contract import (
    CapDailyQuerySerializer,
    CapDailyResponseSerializer,
)
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.services.cap_daily_reader import (
    CapStateUnavailable,
    InvalidCapDay,
    parse_day,
    read_cap_daily,
)
from tfc.permissions.rbac import _is_workspace_bound_key
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

INVALID_DAY_MESSAGE = (
    "day must be one UTC day as YYYY-MM-DD, today or up to 7 days back."
)
UNAVAILABLE_MESSAGE = "Daily cap counters are unavailable. Retry shortly."


class _AdminTokenOrSessionAuthentication(APIKeyAuthentication):
    """Leave the gateway admin token to IsAdminToken; authenticate all other callers."""

    def authenticate(self, request):
        if IsAdminToken().has_permission(request, None):
            return None
        return super().authenticate(request)

    def authenticate_header(self, request):
        return None


class _OrganizationAdmin(BasePermission):
    """An Owner or Admin reading the counters of the whole organization.

    An API key of one workspace acts only in that workspace, whoever owns it.
    """

    def has_permission(self, request, view):
        return is_gateway_admin(request) and not _is_workspace_bound_key(request)


class CapDailyView(APIView):
    """Read-only daily model-spend cap counters for one UTC day in micro-USD.

    GET /agentcc/caps/daily/?day=YYYY-MM-DD

    An Owner or Admin reads their own organization; the gateway admin token
    names the organization with ``organization_id``. A gateway that cannot
    answer returns 503 ``cap_state_unavailable``, never zeros.
    """

    authentication_classes = [_AdminTokenOrSessionAuthentication]
    permission_classes = [IsAdminToken | _OrganizationAdmin]
    renderer_classes = [JSONRenderer]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=CapDailyQuerySerializer,
        responses={
            200: CapDailyResponseSerializer,
            400: AgentccErrorResponseSerializer,
            403: AgentccErrorResponseSerializer,
            404: AgentccErrorResponseSerializer,
            503: AgentccErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def get(self, request):
        query = request.validated_query_data
        try:
            day = parse_day(query.get("day"))
        except InvalidCapDay:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, INVALID_DAY_MESSAGE, code="invalid_day"
            )
        named = query.get("organization_id")
        if IsAdminToken().has_permission(request, self):
            if named is None:
                return self._gm.custom_error_response(
                    status.HTTP_400_BAD_REQUEST,
                    "organization_id is required with the admin token.",
                    code="organization_required",
                )
            if not Organization.objects.filter(pk=named).exists():
                return self._gm.custom_error_response(
                    status.HTTP_404_NOT_FOUND,
                    "Organization not found.",
                    code="not_found",
                )
            organization_id = named
        else:
            organization = getattr(request, "organization", None)
            if organization is None:
                return self._gm.custom_error_response(
                    status.HTTP_403_FORBIDDEN,
                    "Organization context is required.",
                    code="permission_denied",
                )
            organization_id = organization.id
            if named is not None and named != organization_id:
                return self._gm.custom_error_response(
                    status.HTTP_403_FORBIDDEN,
                    "You can read only your own organization.",
                    code="permission_denied",
                )
        try:
            body = read_cap_daily(organization_id, day)
        except CapStateUnavailable as error:
            logger.warning("cap_daily_unavailable", error_class=type(error).__name__)
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                UNAVAILABLE_MESSAGE,
                code="cap_state_unavailable",
            )
        return Response(body)
