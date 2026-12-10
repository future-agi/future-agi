from typing import NamedTuple
from uuid import UUID

import structlog
from django.core.cache import caches
from django_redis.cache import RedisCache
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
    UNBUILDABLE_ERRORS,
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

_WARNING_TTL = 3600


class _Unbuilt(NamedTuple):
    org_id: str
    row_id: UUID
    version: int
    reason: str
    error_fields: dict[str, object]

    @classmethod
    def from_error(cls, org_id, row_id, version, exc):
        # Keep only the log fields, not the traceback and its config payload.
        return cls(org_id, row_id, version, unbuilt_reason(exc), error_log_fields(exc))

    @property
    def warning_key(self) -> str:
        return (
            f"agentcc:org_config_bulk:warn:{self.org_id}:{self.row_id}:"
            f"{self.version}:{self.reason}"
        )


def _claim_warnings(unbuilt: list[_Unbuilt]) -> list[bool]:
    backend = caches["default"]
    if isinstance(backend, RedisCache):
        client = backend.client.get_client(write=True)
        with client.pipeline(transaction=False) as pipe:
            for row in unbuilt:
                key = backend.make_key(row.warning_key)
                pipe.set(key, 1, nx=True, ex=_WARNING_TTL)
            replies = pipe.execute()
        # redis-py returns True for OK and None for an existing NX key. Do
        # not suppress any warnings until the whole reply is accounted for.
        if (
            not isinstance(replies, (list, tuple))
            or len(replies) != len(unbuilt)
            or any(reply is not True and reply is not None for reply in replies)
        ):
            raise ValueError("Unexpected SET NX replies")
        return [reply is True for reply in replies]

    claims = [backend.add(row.warning_key, 1, timeout=_WARNING_TTL) for row in unbuilt]
    if not all(isinstance(claim, bool) for claim in claims):
        raise ValueError("Unexpected cache.add reply")
    return claims


def _record_and_warn_unbuilt(
    unbuilt: list[_Unbuilt], deferred: list[str] | None = None
) -> list[str]:
    """Record and warn for the unbuilt orgs; return their ids.

    ``deferred`` orgs (over the response budget) are only recorded, so a later
    write for one still reports it as not synced; they are not returned.
    """
    skipped = sorted(row.org_id for row in unbuilt)
    try:
        claims = _claim_warnings(unbuilt) if unbuilt else []
    except Exception:  # noqa: BLE001 - a cache failure must not hide an unbuilt org
        claims = None

    # Claim first so marker writes cannot evict this sync's last-unbuilt record.
    # Replace the record even if there were no omissions or the claims failed.
    recorded = remember_last_bulk_unbuilt([*skipped, *(deferred or ())])
    if not recorded or claims is None:
        logger.warning(
            "org_config_bulk_warning_cache_failed", skipped_count=len(unbuilt)
        )
        claims = [True] * len(unbuilt)

    for row, claimed in zip(unbuilt, claims, strict=True):
        if claimed:
            log_org_config_unbuilt(
                row.org_id, row.reason, version=row.version, **row.error_fields
            )
    return skipped


class OrgConfigBulkView(APIView):
    """
    Bulk endpoint for gateway startup sync.
    Returns all active org configs keyed by org ID, plus the ids of orgs whose
    payload cannot be built. A transient error fails the request instead, and
    orgs over the response budget are left out to be served on a later sync.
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

            unbuilt = []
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
                except UNBUILDABLE_ERRORS as e:
                    # Only a config that cannot be built is unbuilt. Any other
                    # error (database, network, timeout) is not a property of
                    # the config: it fails the sync, which the gateway keeps
                    # every org's last config through, and the next one retries.
                    unbuilt.append(_Unbuilt.from_error(org_id, cfg.pk, cfg.version, e))
                    continue
                built.append((size, org_id, cfg.pk, cfg.version, payload))

            # The gateway decodes none of a response over its read limit, so
            # the orgs the budget has no room for are left out of this
            # response. They are well-formed, so they are deferred to a later
            # sync, never named unbuilt (which would suspend their providers
            # because of other orgs' sizes). It is filled smallest first (org
            # id between equal sizes): an org is only ever deferred for orgs
            # no larger than itself.
            result = {}
            deferred = []
            result_bytes = 0
            for size, org_id, _row_id, _version, payload in sorted(
                built, key=lambda item: item[:2]
            ):
                if result_bytes + size > BULK_RESULT_MAX_BYTES:
                    deferred.append(org_id)
                    continue
                result[org_id] = payload
                result_bytes += size

            # The gateway needs every unbuilt ID, even when its warning is quiet.
            skipped = _record_and_warn_unbuilt(unbuilt, deferred)
            if skipped:
                logger.error(
                    "org_config_bulk_partial",
                    skipped_count=len(skipped),
                    served_count=len(result),
                )
            if deferred:
                logger.warning(
                    "org_config_bulk_deferred",
                    deferred_count=len(deferred),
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
