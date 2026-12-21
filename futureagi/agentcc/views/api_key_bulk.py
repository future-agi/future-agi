import uuid

import structlog
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from agentcc.permissions import IsAdminToken
from agentcc.serializers.contracts import (
    AgentccErrorResponseSerializer,
    APIKeyBulkResponseSerializer,
)
from agentcc.services.auth_bridge import (
    BULK_KEY_VALUE_FIELDS,
    BulkKeyRow,
    _live_keys,
    gateway_key_payload,
    server_metadata_for_keys,
)
from agentcc.services.gateway_extensions import extra_gateway_keys
from tfc.routers import force_primary
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

MAX_BULK_PAGE_SIZE = 5000


class APIKeyBulkView(APIView):
    """
    Bulk endpoint for gateway startup key sync.
    Returns all active keys with their hashes so the gateway can restore
    its in-memory KeyStore on restart.

    A successful response carries ``complete: true`` when ``result`` is every
    key the control plane holds, so an empty list means it holds none. While a
    live key has no stored hash (the gateway cannot load it, so it is not in
    ``result``) the marker is left out; an error response never carries it.
    The payload and completeness marker use the same primary-database rows.

    ``versions`` maps the gateway ID of each key in ``result`` to its
    ``sync_version``, which the database raises with every change to what the
    gateway loads. A gateway that reads it keeps a key it holds at a higher
    version rather than load an older row; one that predates it ignores it.

    Authenticated by admin token (not user JWT).
    """

    authentication_classes = []
    permission_classes = [IsAdminToken]
    renderer_classes = [JSONRenderer]  # bypass camelCase — Go expects snake_case
    _gm = GeneralMethods()

    @swagger_auto_schema(
        manual_parameters=[
            openapi.Parameter(
                "limit",
                openapi.IN_QUERY,
                description=f"Optional page size (1 to {MAX_BULK_PAGE_SIZE}) for keyset pagination.",
                type=openapi.TYPE_INTEGER,
                required=False,
            ),
            openapi.Parameter(
                "after_id",
                openapi.IN_QUERY,
                description="Optional UUID cursor returning keys with id strictly greater than after_id.",
                type=openapi.TYPE_STRING,
                format=openapi.FORMAT_UUID,
                required=False,
            ),
        ],
        responses={
            200: APIKeyBulkResponseSerializer,
            400: AgentccErrorResponseSerializer,
        },
    )
    def get(self, request):
        raw_limit = request.query_params.get("limit")
        limit = None
        if raw_limit is not None and raw_limit != "":
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                return self._gm.bad_request("limit must be a positive integer")
            if limit < 1 or limit > MAX_BULK_PAGE_SIZE:
                return self._gm.bad_request(
                    f"limit must be between 1 and {MAX_BULK_PAGE_SIZE}"
                )

        raw_after_id = request.query_params.get("after_id")
        after_id = None
        if raw_after_id is not None and raw_after_id != "":
            try:
                after_id = uuid.UUID(str(raw_after_id))
            except (TypeError, ValueError):
                return self._gm.bad_request("after_id must be a valid UUID")

        try:
            with force_primary():
                # Walk active non-deleted rows in primary-key order via the partial
                # index, projecting only the columns needed for SyncedKey payloads.
                qs = _live_keys().order_by("id")
                if after_id is not None:
                    qs = qs.filter(id__gt=after_id)
                values_qs = qs.values(*BULK_KEY_VALUE_FIELDS, "sync_version")
                if limit is not None:
                    rows = list(values_qs[: limit + 1])
                    has_more = len(rows) > limit
                    page_rows = rows[:limit]
                else:
                    page_rows = list(values_qs)
                    has_more = False

                loadable_rows = [
                    BulkKeyRow(**row) for row in page_rows if row["key_hash"]
                ]
                server_meta = server_metadata_for_keys(loadable_rows)
                result = [
                    gateway_key_payload(row, server_metadata=meta)
                    if (meta := server_meta.get(row.id))
                    else gateway_key_payload(row)
                    for row in loadable_rows
                ]
                complete = all(row["key_hash"] for row in page_rows)
                # Each served key's version, by gateway ID: the gateway loads a
                # key's row only at or above the version it holds for the key.
                versions = {
                    row["gateway_key_id"]: row["sync_version"]
                    for row in page_rows
                    if row["key_hash"]
                }

                if not has_more:
                    # Keys other apps issue (registered in their AppConfig.ready) go
                    # on the last page, read from the primary like the rest: a key
                    # imported a moment ago must not be missing from a complete pull.
                    # A source that fails is left out alone, and the pull is then not
                    # complete, so the gateway keeps the keys it holds.
                    extra, extra_complete = extra_gateway_keys()
                    result.extend(extra)
                    complete = complete and extra_complete

            response = self._gm.success_response(result)
            response.data["versions"] = versions
            if has_more:
                response.data["next_after_id"] = str(page_rows[-1]["id"])
            # Set only once every loadable key in this slice is in result: a key
            # that fails to build raises before this line and the response is an error.
            if complete:
                response.data["complete"] = True
            return response
        except Exception as e:
            logger.exception("api_key_bulk_error", error=str(e))
            return self._gm.internal_server_error_response("Internal server error")
