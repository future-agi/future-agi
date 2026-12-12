import structlog
from rest_framework import status
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.organization import Organization
from agentcc.permissions import IsAdminToken
from agentcc.serializers.contracts import (
    AgentccErrorResponseSerializer,
    CapDailyQuerySerializer,
    CapDailyResponseSerializer,
)
from agentcc.services.cap_daily_reader import (
    CapStateUnavailable,
    InvalidCapDay,
    parse_day,
    read_cap_daily,
)
from agentcc.views.spend_summary import (
    _AdminTokenOrSessionAuthentication,
    _OrganizationSession,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

INVALID_DAY_MESSAGE = (
    "day must be one UTC day as YYYY-MM-DD, today or up to 7 days back."
)
UNAVAILABLE_MESSAGE = "Daily cap counters are unavailable. Retry shortly."


class CapDailyView(APIView):
    """
    What each daily model-spend cap level admitted, holds and refused on one
    UTC day, as exact integers (micro-USD). Read-only: the gateway's ledger is
    read once, and nothing is written.

    GET /agentcc/caps/daily/?day=YYYY-MM-DD

    A signed-in user reads their own organization; the gateway's admin token
    names the organization with ``organization_id``. A gateway that cannot
    answer is a 503 ``cap_state_unavailable``, never zeros.
    """

    authentication_classes = [_AdminTokenOrSessionAuthentication]
    permission_classes = [IsAdminToken | _OrganizationSession]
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
            organization_id = request.organization.id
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
