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
    GATEWAY_KEY_MAX_BYTES,
    BulkKeyRow,
    _live_keys,
    _rendered_size,
    gateway_key_payload,
)
from tfc.routers import force_primary
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

MAX_BULK_PAGE_SIZE = 5000


class APIKeyBulkView(APIView):
    """
    Bulk endpoint for gateway key sync.
    Returns the active keys with their hashes so the gateway can restore
    its in-memory KeyStore on restart and keep it in step after.

    Every response carries ``"versioned": true`` and each key its
    ``sync_version`` (1 or more): the gateway loads a key row only when its
    version is at or above the one it has for the key, unless it has the key
    disabled at or above that version. A gateway reads a pull as versioned
    only when every page says so.

    With ``limit`` (and ``after_id`` after the first page) the keys come a
    page at a time in primary-key order, and ``next_after_id`` names the next
    page when more rows remain. With neither, every key comes in one response.
    A key over the per-key size limit is left out of both.

    A successful response carries ``complete: true`` when ``result`` is every
    key the control plane holds in this slice, so an empty list means it holds
    none. While a live key has no stored hash (or is omitted for size) the
    marker is left out; an error response never carries it. The payload and
    completeness marker use the same primary-database rows.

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
                values_qs = qs.values(*BULK_KEY_VALUE_FIELDS)
                if limit is not None:
                    rows = list(values_qs[: limit + 1])
                    has_more = len(rows) > limit
                    page_rows = rows[:limit]
                else:
                    page_rows = list(values_qs)
                    has_more = False

                result = []
                for row in page_rows:
                    if not row["key_hash"]:
                        continue
                    key_row = BulkKeyRow(**row)
                    payload = gateway_key_payload(key_row)
                    size = _rendered_size(payload)
                    if size is None or size > GATEWAY_KEY_MAX_BYTES:
                        logger.warning(
                            "gateway_key_over_size_limit",
                            gateway_key_id=key_row.gateway_key_id,
                            bytes=size,
                            limit=GATEWAY_KEY_MAX_BYTES,
                        )
                        continue
                    result.append(payload)
                complete = all(row["key_hash"] for row in page_rows) and len(
                    result
                ) == len(page_rows)

            response = self._gm.success_response(result)
            response.data["versioned"] = True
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
