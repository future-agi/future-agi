import structlog
from drf_yasg.utils import swagger_auto_schema
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from agentcc.permissions import IsAdminToken
from agentcc.serializers.contracts import (
    AgentccErrorResponseSerializer,
    APIKeyBulkResponseSerializer,
)
from agentcc.services.auth_bridge import (
    gateway_key_payload,
    gateway_loadable_keys,
    has_live_hashless_keys,
)
from tfc.routers import force_primary
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


class APIKeyBulkView(APIView):
    """
    Bulk endpoint for gateway startup key sync.
    Returns all active keys with their hashes so the gateway can restore
    its in-memory KeyStore on restart.

    A successful response carries ``complete: true`` when ``result`` is every
    key the control plane holds, so an empty list means it holds none. While a
    live key has no stored hash (the gateway cannot load it, so it is not in
    ``result``) the marker is left out; an error response never carries it.
    Both queries read the primary database.

    Authenticated by admin token (not user JWT).
    """

    authentication_classes = []
    permission_classes = [IsAdminToken]
    renderer_classes = [JSONRenderer]  # bypass camelCase — Go expects snake_case
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: APIKeyBulkResponseSerializer,
            400: AgentccErrorResponseSerializer,
        }
    )
    def get(self, request):
        try:
            with force_primary():
                result = [gateway_key_payload(key) for key in gateway_loadable_keys()]
                complete = not has_live_hashless_keys()
            response = self._gm.success_response(result)
            # Set only once every loadable key is in result: a key that fails
            # to build raises before this line and the response is an error.
            if complete:
                response.data["complete"] = True
            return response
        except Exception as e:
            logger.exception("api_key_bulk_error", error=str(e))
            return self._gm.internal_server_error_response("Internal server error")
