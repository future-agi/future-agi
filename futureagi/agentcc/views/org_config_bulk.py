import structlog
from drf_yasg.utils import swagger_auto_schema
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from agentcc.db_routing import DATABASE_FOR_ORG_CONFIG_BULK
from agentcc.models import AgentccOrgConfig
from agentcc.permissions import IsAdminToken
from agentcc.serializers.contracts import (
    AgentccErrorResponseSerializer,
    OrgConfigBulkResponseSerializer,
)
from agentcc.services.config_push import (
    BULK_RESULT_MAX_BYTES,
    OrgPayloadUnbuildable,
    _build_payload,
    error_log_fields,
    log_org_config_unbuilt,
    rendered_org_payload,
    unbuilt_reason,
)
from tfc.routers import uses_db
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


class OrgConfigBulkView(APIView):
    """
    Bulk endpoint for gateway startup sync.
    Returns all active org configs keyed by org ID, plus the ids of orgs whose
    payload could not be built, so the gateway keeps their last good config.
    Authenticated by admin token (not user JWT).
    """

    authentication_classes = []
    permission_classes = [IsAdminToken]
    renderer_classes = [JSONRenderer]  # bypass camelCase — Go expects snake_case
    _gm = GeneralMethods()

    @uses_db(DATABASE_FOR_ORG_CONFIG_BULK, feature_key="feature:org_config_bulk")
    @swagger_auto_schema(
        responses={
            200: OrgConfigBulkResponseSerializer,
            400: AgentccErrorResponseSerializer,
        }
    )
    def get(self, request):
        try:
            # Pure routing: same query as before, just on the replica alias
            # when "feature:org_config_bulk" is opted in.
            # In org order, so which orgs fit the response budget does not
            # change from one sync to the next.
            configs = (
                AgentccOrgConfig.no_workspace_objects.db_manager(
                    DATABASE_FOR_ORG_CONFIG_BULK
                )
                .filter(is_active=True, deleted=False)
                .select_related("organization")
                .order_by("organization_id")
            )

            result = {}
            skipped = []
            result_bytes = 0
            for cfg in configs:
                org_id = str(cfg.organization_id)
                try:
                    payload = _build_payload(org_id, cfg)
                    # Rendered here as the response renders it, so a payload
                    # JSON cannot hold (a number that is not finite, say), or
                    # one over the per-org size limit, fails this org only,
                    # not the response for every org.
                    size = len(rendered_org_payload(payload)) + len(org_id) + 4
                    # The gateway decodes none of a response over its read
                    # limit, so an org that would take the response past it
                    # is left out too.
                    if result_bytes + size > BULK_RESULT_MAX_BYTES:
                        raise OrgPayloadUnbuildable("too_large")
                    result[org_id] = payload
                    result_bytes += size
                except Exception as e:
                    # One org's payload must not fail the response for every
                    # org. The gateway drops an org that is absent from both
                    # result and unbuilt_org_ids, so naming it here keeps its
                    # last good config, which is then stale: the gateway has
                    # no shape that drops only an org's providers and keeps
                    # the rest. Saves refuse a version that cannot be sent,
                    # so this path is for a row saved before that check, a
                    # config grown through its provider rows, or one that
                    # stops building for another reason. The error's text can
                    # repeat a value from the payload, a key included, so only
                    # its class, field locations and reason class are logged.
                    skipped.append(org_id)
                    log_org_config_unbuilt(org_id, unbuilt_reason(e))
                    logger.warning(
                        "org_config_bulk_org_skipped",
                        org_id=org_id,
                        version=cfg.version,
                        **error_log_fields(e),
                    )

            if skipped:
                logger.error(
                    "org_config_bulk_partial",
                    skipped_count=len(skipped),
                    served_count=len(result),
                )

            response = self._gm.success_response(result)
            response.data["unbuilt_org_ids"] = skipped
            return response
        except Exception as e:
            logger.warning("org_config_bulk_error", **error_log_fields(e))
            return self._gm.bad_request(
                f"Org configs could not be listed ({type(e).__name__})."
            )
