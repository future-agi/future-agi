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
from agentcc.services.config_push import _build_payload, error_log_fields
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
            configs = (
                AgentccOrgConfig.no_workspace_objects.db_manager(
                    DATABASE_FOR_ORG_CONFIG_BULK
                )
                .filter(is_active=True, deleted=False)
                .select_related("organization")
            )

            result = {}
            skipped = []
            renderer = JSONRenderer()
            for cfg in configs:
                org_id = str(cfg.organization_id)
                try:
                    payload = _build_payload(org_id, cfg)
                    # Rendered here as the response renders it, so a payload
                    # JSON cannot hold (a number that is not finite, say)
                    # fails this org only, not the response for every org.
                    renderer.render(payload)
                    result[org_id] = payload
                except Exception as e:
                    # One org's payload must not fail the response for every
                    # org. The gateway drops an org that is absent from both
                    # result and unbuilt_org_ids, so naming it here keeps its
                    # last good config. Saves are validated before a version
                    # becomes active, so this path is for a payload that stops
                    # building for another reason. The error's text can repeat
                    # a value from the payload, a key included, so only its
                    # class and field locations are logged.
                    skipped.append(org_id)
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
