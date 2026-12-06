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
    remember_last_bulk_unbuilt,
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
            configs = (
                AgentccOrgConfig.no_workspace_objects.db_manager(
                    DATABASE_FOR_ORG_CONFIG_BULK
                )
                .filter(is_active=True, deleted=False)
                .select_related("organization")
                .order_by("organization_id")
            )

            skipped = []

            def _skip(org_id, version, error):
                # The gateway drops an org that is absent from both result
                # and unbuilt_org_ids, so naming it here keeps its last good
                # config, which is then stale: the gateway has no shape that
                # drops only an org's providers and keeps the rest. Saves
                # refuse a version that cannot be sent, so this path is for
                # a row saved before that check, a config grown through its
                # provider rows, one that stops building for another reason,
                # or one the response budget has no room for. The error's
                # text can repeat a value from the payload, a key included,
                # so only its class, field locations and reason class are
                # logged.
                skipped.append(org_id)
                log_org_config_unbuilt(org_id, unbuilt_reason(error))
                logger.warning(
                    "org_config_bulk_org_skipped",
                    org_id=org_id,
                    version=version,
                    **error_log_fields(error),
                )

            built = []
            for cfg in configs:
                org_id = str(cfg.organization_id)
                try:
                    payload = _build_payload(org_id, cfg)
                    # Rendered here as the response renders it, so a payload
                    # the gateway cannot read (a number that is not finite or
                    # out of its range, text that is not valid UTF-8), or one
                    # over the per-org size limit, fails this org only, not
                    # the response for every org.
                    size = len(rendered_org_payload(payload)) + len(org_id) + 4
                except Exception as e:  # noqa: BLE001 - one org never fails the sync
                    _skip(org_id, cfg.version, e)
                    continue
                built.append((size, org_id, cfg.version, payload))

            # The gateway decodes none of a response over its read limit, so
            # the orgs the budget has no room for are left out. It is filled
            # smallest first (org id between equal sizes): an org is only
            # ever left out for orgs no larger than itself, so the ones left
            # out are the largest, not the ones whose ids sort last.
            result = {}
            result_bytes = 0
            for size, org_id, version, payload in sorted(
                built, key=lambda item: item[:2]
            ):
                if result_bytes + size > BULK_RESULT_MAX_BYTES:
                    _skip(org_id, version, OrgPayloadUnbuildable("too_large"))
                    continue
                result[org_id] = payload
                result_bytes += size

            skipped.sort()
            # A later write for one of these orgs reports that it is not
            # synced, even when its own push reaches a replica.
            remember_last_bulk_unbuilt(skipped)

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
