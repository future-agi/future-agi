import structlog
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from agentcc.permissions import IsAdminToken
from agentcc.serializers.contracts import (
    AgentccErrorResponseSerializer,
    APIKeyBulkQuerySerializer,
    APIKeyBulkResponseSerializer,
)
from agentcc.services.auth_bridge import (
    GATEWAY_KEY_PAGE_MAX,
    gateway_key_payloads,
    gateway_loadable_keys,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

BAD_PAGE_MESSAGE = (
    "page_size must be a whole number of 1 or more, and cursor the "
    "next_cursor of a page from this endpoint."
)


def _bad_page(_errors):
    """The 400 for a page_size or cursor that does not validate. Fixed text:
    the field errors can repeat the value sent."""
    return GeneralMethods().bad_request(BAD_PAGE_MESSAGE)


def _walk_keys():
    """The keys the gateway loads, read on the writer whatever the replica
    routing: a replica behind the writer can lack a key just created, or
    serve a key's row from before a change the gateway was already told of.
    The gateway refuses a row older than the version it has, but a key it
    does not have yet loads from whatever row it is sent first."""
    return gateway_loadable_keys().using("default")


class APIKeyBulkView(APIView):
    """
    Bulk endpoint for gateway key sync.
    Returns the active keys with their hashes so the gateway can restore
    its in-memory KeyStore on restart and keep it in step after.

    Every response carries ``"versioned": true`` and each key its
    ``sync_version`` (1 or more): the gateway loads a key row only when its
    version is at or above the one it has for the key, unless it has the key
    disabled at or above that version. A gateway reads a walk as versioned
    only when every page says so.

    With ``page_size`` (and ``cursor`` after the first page) the keys come a
    page at a time in a fixed order, and ``next_cursor`` names the next page,
    null on the last. With neither, every key comes in one response, as
    gateways that predate paging read it. A key over the per-key size limit
    is left out of both. Both read the writer (see _walk_keys).

    Authenticated by admin token (not user JWT).
    """

    authentication_classes = []
    permission_classes = [IsAdminToken]
    renderer_classes = [JSONRenderer]  # bypass camelCase — Go expects snake_case
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=APIKeyBulkQuerySerializer,
        responses={
            200: APIKeyBulkResponseSerializer,
            400: AgentccErrorResponseSerializer,
        },
        validation_error_response=_bad_page,
    )
    def get(self, request):
        query = request.validated_query_data
        try:
            if not query:
                response = self._gm.success_response(gateway_key_payloads(_walk_keys()))
            else:
                response = self._page(query)
        except Exception as e:
            logger.exception("api_key_bulk_error", error=str(e))
            return self._gm.internal_server_error_response("Internal server error")
        response.data["versioned"] = True
        return response

    def _page(self, query):
        """One page of keys, ordered by primary key, after ``cursor``.

        A page is the keys after the last row the previous page read, so a
        key created or removed during a walk shifts no other key to another
        page. One created then whose ID sorts before the cursor comes with
        the next sync.
        """
        page_size = min(
            query.get("page_size", GATEWAY_KEY_PAGE_MAX),
            GATEWAY_KEY_PAGE_MAX,
        )
        keys = _walk_keys().order_by("pk")
        if query.get("cursor") is not None:
            keys = keys.filter(pk__gt=query["cursor"])
        # One row past the page says whether another page follows.
        rows = list(keys[: page_size + 1])
        has_next = len(rows) > page_size
        rows = rows[:page_size]
        # The cursor is the last row read, not the last key sent: a key over
        # the size limit is left out of the page but still moves the cursor.
        next_cursor = str(rows[-1].pk) if has_next else None
        response = self._gm.success_response(gateway_key_payloads(rows))
        response.data["next_cursor"] = next_cursor
        return response
