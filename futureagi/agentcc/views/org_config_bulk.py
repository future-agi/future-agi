from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple
from uuid import UUID

import structlog
from django.core.cache import caches
from django.db import DatabaseError, InterfaceError
from django.db.models import Exists, OuterRef
from django_redis.cache import RedisCache
from redis import exceptions as redis_errors
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from agentcc.db_routing import DATABASE_FOR_ORG_CONFIG_BULK
from agentcc.models import AgentccAPIKey, AgentccOrgConfig
from agentcc.permissions import IsAdminToken
from agentcc.serializers.contracts import (
    AgentccErrorResponseSerializer,
    OrgConfigBulkQuerySerializer,
    OrgConfigBulkResponseSerializer,
)
from agentcc.services.config_push import (
    BULK_RESULT_MAX_BYTES,
    OrgPayloadUnbuildable,
    _build_payload,
    bulk_entry_size,
    current_sync_token,
    error_log_fields,
    last_bulk_served_sizes,
    log_org_config_unbuilt,
    remember_last_bulk_sync,
    rendered_org_payload,
    unbuilt_reason,
)
from agentcc.services.usage_state import HEADER as USAGE_STATE_HEADER
from agentcc.services.usage_state import usage_state_mark
from tfc.routers import uses_db
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_WARNING_TTL = 3600

# Errors that fail the whole sync (503) because they say nothing about one
# org's config. Any other error while building an org leaves only that org out.
TRANSIENT_ERRORS = (
    DatabaseError,
    InterfaceError,
    TimeoutError,
    ConnectionError,
    redis_errors.ConnectionError,
    redis_errors.TimeoutError,
)


class _Unbuilt(NamedTuple):
    org_id: str
    row_id: UUID
    version: int
    reason: str
    error_fields: dict[str, object]

    @classmethod
    def from_error(
        cls, org_id: str, row_id: UUID, version: int, exc: Exception
    ) -> "_Unbuilt":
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


def _bulk_budget_sort_key(
    item: tuple[int, str, Any, int, Any],
    prev_served: frozenset[str],
    prev_sizes: Mapping[str, int],
) -> tuple[int, int, int, str]:
    """Order orgs for budget packing, reserving slots for existing served orgs.

    Tier 0: orgs served in the last bulk that did not grow (smallest first).
    Tier 1: orgs served in the last bulk that grew (smallest growth first).
    Tier 2: orgs not served in the last bulk (smallest first).
    """
    size, org_id = item[0], item[1]
    if org_id in prev_served:
        prev_size = prev_sizes.get(org_id)
        if prev_size is None or size <= prev_size:
            return (0, size, size, org_id)
        return (1, size - prev_size, size, org_id)
    return (2, size, size, org_id)


def _synthetic_hosted_org_configs(
    *, after_id: UUID | None = None, limit: int | None = None
) -> list[AgentccOrgConfig]:
    """Read-only synthetic org configs for hosted orgs with active gateway keys
    but no AgentccOrgConfig row yet (e.g. pre-cutoff orgs created before
    always-on managed models). Never writes to the DB (replica-safe) and stays
    completely inert on self-hosted deployments."""
    from agentcc.services.managed_models_default import hosted_managed_models_deployment

    if not hosted_managed_models_deployment():
        return []
    active_configs = AgentccOrgConfig.no_workspace_objects.db_manager(
        DATABASE_FOR_ORG_CONFIG_BULK
    ).filter(
        organization_id=OuterRef("organization_id"),
        is_active=True,
        deleted=False,
    )
    qs = (
        AgentccAPIKey.no_workspace_objects.db_manager(DATABASE_FOR_ORG_CONFIG_BULK)
        .filter(status=AgentccAPIKey.ACTIVE)
        .annotate(_has_active_cfg=Exists(active_configs))
        .filter(_has_active_cfg=False)
    )
    if after_id is not None:
        qs = qs.filter(organization_id__gt=after_id)
    org_ids_qs = (
        qs.values_list("organization_id", flat=True)
        .distinct()
        .order_by("organization_id")
    )
    if limit is not None:
        org_ids_qs = org_ids_qs[:limit]
    return [
        AgentccOrgConfig(
            organization_id=org_id,
            version=0,
            is_active=True,
            managed_models={"enabled": True},
        )
        for org_id in org_ids_qs
    ]


def _build_org(cfg: AgentccOrgConfig) -> tuple[int, Any] | _Unbuilt:
    """``(entry size, payload)`` for one org, or why it cannot be built."""
    org_id = str(cfg.organization_id)
    try:
        payload = _build_payload(org_id, cfg)
        # Rendered here as the response renders it, so a payload the gateway
        # cannot read (a number that is not finite or out of its range, text
        # that is not valid UTF-8), or one over the per-org size limit, fails
        # this org only, not the response for every org.
        return bulk_entry_size(org_id, len(rendered_org_payload(payload))), payload
    except TRANSIENT_ERRORS:
        # A database, network or timeout error is not a property of the
        # config: the whole sync fails (503), which the gateway keeps every
        # org's last config through, and the next sync retries.
        raise
    except Exception as e:  # noqa: BLE001 - one org must not fail all
        # Any other error is this org's config: the org is named unbuilt and
        # the sync goes on for the others.
        return _Unbuilt.from_error(org_id, cfg.pk, cfg.version, e)


def _record_and_warn_unbuilt(
    unbuilt: list[_Unbuilt],
    *,
    served_org_ids: Iterable[str] = (),
    org_sizes: Mapping[str, int] | None = None,
    record: bool = True,
    snapshot_token: int | None = None,
) -> list[str]:
    """Record the bulk sync snapshot, warn for unbuilt orgs, return skipped ids.

    A page of a paged sync passes ``record=False``: the snapshot is what one
    full answer held, and it limits what all orgs may take together, which
    does not apply to a gateway that loads in pages.
    """
    skipped = sorted(row.org_id for row in unbuilt)
    try:
        claims = _claim_warnings(unbuilt) if unbuilt else []
    except Exception:  # noqa: BLE001 - a cache failure must not hide an unbuilt org
        claims = None

    # Claim first so marker writes cannot evict this sync's last-sync record.
    # Replace the record even if there were no omissions or the claims failed.
    recorded = not record or remember_last_bulk_sync(
        served_org_ids,
        skipped,
        org_sizes=org_sizes,
        snapshot_token=snapshot_token,
    )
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
    payload cannot be built (any error but a transient one), or has no room in
    the response budget. A transient error (database, timeout, connection)
    fails the request (503) instead.

    With ``limit`` the orgs come in pages, in org id order. A page ends at
    ``limit`` orgs, or before the org that would take it over the response
    budget, so no org is left out for the size of the others. While more orgs
    remain, ``next_after_id`` is the ``after_id`` of the next page.

    Authenticated by admin token (not user JWT).
    """

    authentication_classes = []
    permission_classes = [IsAdminToken]
    renderer_classes = [JSONRenderer]  # bypass camelCase — Go expects snake_case
    _gm = GeneralMethods()

    @uses_db(DATABASE_FOR_ORG_CONFIG_BULK, feature_key="feature:org_config_bulk")
    @validated_request(
        query_serializer=OrgConfigBulkQuerySerializer,
        responses={
            200: OrgConfigBulkResponseSerializer,
            400: AgentccErrorResponseSerializer,
        },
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
            query = request.validated_query_data
            if "limit" in query:
                return self._page(configs, query["limit"], query.get("after_id"))

            snapshot_token = current_sync_token()
            persisted = list(configs)
            persisted_ids = {cfg.organization_id for cfg in persisted}
            synthetic = [
                cfg
                for cfg in _synthetic_hosted_org_configs()
                if cfg.organization_id not in persisted_ids
            ]
            all_configs = sorted(
                [*persisted, *synthetic], key=lambda item: item.organization_id
            )

            unbuilt: list[_Unbuilt] = []
            built: list[tuple[int, str, Any, int, Any]] = []
            for cfg in all_configs:
                entry = _build_org(cfg)
                if isinstance(entry, _Unbuilt):
                    unbuilt.append(entry)
                    continue
                size, payload = entry
                built.append(
                    (size, str(cfg.organization_id), cfg.pk, cfg.version, payload)
                )

            # The gateway decodes none of a response over its read limit, so
            # the orgs the budget has no room for are named unbuilt, which
            # keeps their other settings on the gateway. When the total exceeds
            # the budget, orgs served in the last bulk keep priority (unchanged
            # or smaller before growing, then newcomers smallest-first), so new
            # or growing orgs cannot crowd an existing org out.
            org_sizes = {item[1]: item[0] for item in built}
            total_bytes = sum(item[0] for item in built)
            if built and total_bytes > BULK_RESULT_MAX_BYTES:
                prev_served, prev_sizes = last_bulk_served_sizes(log_errors=False)
            else:
                prev_served, prev_sizes = frozenset(), {}

            result = {}
            result_bytes = 0
            for size, org_id, row_id, version, payload in sorted(
                built,
                key=lambda item: _bulk_budget_sort_key(item, prev_served, prev_sizes),
            ):
                if result_bytes + size > BULK_RESULT_MAX_BYTES:
                    unbuilt.append(
                        _Unbuilt.from_error(
                            org_id,
                            row_id,
                            version,
                            OrgPayloadUnbuildable("too_large"),
                        )
                    )
                    continue
                result[org_id] = payload
                result_bytes += size

            # The gateway needs every unbuilt ID, even when its warning is quiet.
            skipped = _record_and_warn_unbuilt(
                unbuilt,
                served_org_ids=result.keys(),
                org_sizes=org_sizes,
                snapshot_token=snapshot_token,
            )
            return self._answer(result, skipped)
        except Exception as e:
            # The sync failed: no org list is returned, the gateway retries.
            logger.warning("org_config_bulk_sync_failed", **error_log_fields(e))
            return self._gm.custom_error_response(
                503, f"Org configs could not be listed ({type(e).__name__})."
            )

    def _page(self, configs, limit: int, after_id: UUID | None):
        if after_id is not None:
            configs = configs.filter(organization_id__gt=after_id)
        persisted_rows = list(configs[: limit + 1])
        persisted_ids = {cfg.organization_id for cfg in persisted_rows}
        synthetic_rows = [
            cfg
            for cfg in _synthetic_hosted_org_configs(after_id=after_id, limit=limit + 1)
            if cfg.organization_id not in persisted_ids
        ]
        rows = sorted(
            [*persisted_rows, *synthetic_rows], key=lambda item: item.organization_id
        )[: limit + 1]

        unbuilt: list[_Unbuilt] = []
        result: dict[str, Any] = {}
        result_bytes = 0
        last_id: UUID | None = None
        for cfg in rows[:limit]:
            entry = _build_org(cfg)
            if isinstance(entry, _Unbuilt):
                unbuilt.append(entry)
            else:
                size, payload = entry
                # The per-org limit is under the budget, so a page always
                # holds at least one org and the cursor always moves.
                if result and result_bytes + size > BULK_RESULT_MAX_BYTES:
                    break
                result[str(cfg.organization_id)] = payload
                result_bytes += size
            last_id = cfg.organization_id

        response = self._answer(result, _record_and_warn_unbuilt(unbuilt, record=False))
        if rows and rows[-1].organization_id != last_id:
            response.data["next_after_id"] = str(last_id)
        return response

    def _answer(self, result, skipped: list[str]):
        if skipped:
            logger.error(
                "org_config_bulk_partial",
                skipped_count=len(skipped),
                served_count=len(result),
            )
        response = self._gm.success_response(result)
        response.data["unbuilt_org_ids"] = skipped
        if mark := usage_state_mark():
            response[USAGE_STATE_HEADER] = mark
        return response
