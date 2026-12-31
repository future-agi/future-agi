import hashlib
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import structlog
from django.db.models import (
    DecimalField,
    Exists,
    OuterRef,
    Q,
    Subquery,
    Sum,
    TextField,
    Value,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization import Organization
from agentcc.models import (
    AgentccAPIKey,
    AgentccOrgConfig,
    AgentccRequestMetricBucket,
    AgentccSpendLedger,
)
from agentcc.permissions import IsAdminToken
from agentcc.serializers.contracts import (
    AgentccErrorResponseSerializer,
    SpendSummaryQuerySerializer,
    SpendSummaryResponseSerializer,
)
from agentcc.services.budget_validation import budget_key_identifiers
from agentcc.services.request_tag_budgets import gateway_budget_spend
from agentcc.services.retention import spend_request_logs
from tfc.constants.levels import Level
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import workspace_q
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


def _matching_request_log_key_ids(org_id, org_api_key) -> set[str]:
    """Return AgentccRequestLog.api_key_id values owned by ``org_api_key``."""
    key_ids: set[str] = set()
    if getattr(org_api_key, "id", None) is not None:
        key_ids.add(str(org_api_key.id))
    raw_api_key = getattr(org_api_key, "api_key", None)
    if raw_api_key:
        key_ids.add(str(raw_api_key))
        key_hash = hashlib.sha256(str(raw_api_key).encode()).hexdigest()
        matched_gateway_ids = AgentccAPIKey.no_workspace_objects.filter(
            organization_id=org_id,
            key_hash=key_hash,
            deleted=False,
        ).values_list("gateway_key_id", flat=True)
        for gw_id in matched_gateway_ids:
            if gw_id:
                key_ids.add(str(gw_id))
    return key_ids


def _page_of_organizations(logs, buckets, ledger, cursor, page_size):
    """The ids of the next organizations with logs, buckets, or spend ledger rows.

    The cursor is "" on the last page.
    """
    own = {"organization_id": OuterRef("pk")}
    organizations = Organization.objects.filter(
        Exists(logs.filter(**own))
        | Exists(buckets.filter(**own))
        | Exists(ledger.filter(**own))
    ).order_by("pk")
    if cursor is not None:
        organizations = organizations.filter(pk__gt=cursor)
    ids = list(organizations.values_list("pk", flat=True)[: page_size + 1])
    page = ids[:page_size]
    return page, str(page[-1]) if len(ids) > page_size else ""


class _IsAdminTokenOrConsoleOrg(BasePermission):
    """Allow gateway admin token (all orgs) or APIKeyAuthentication-scoped callers."""

    def has_permission(self, request, view):
        if IsAdminToken().has_permission(request, view):
            request._spend_summary_admin = True
            return True

        request._spend_summary_admin = False
        raw_req = getattr(request, "_request", request)
        auth = APIKeyAuthentication()

        # In-process DRF force_authenticate sets raw_req._force_auth_user (never
        # settable over HTTP); route it through _set_workspace_context so org
        # resolution, membership verification, and _authenticated_request_scope
        # match real HTTP authentication. Never trust raw_req.user directly.
        if getattr(raw_req, "_force_auth_user", None) is not None:
            user = getattr(request, "user", None)
            if not user or not getattr(user, "is_authenticated", False):
                return False
            auth._set_workspace_context(request, user)
        else:
            try:
                authenticated = auth.authenticate(request)
            except AuthenticationFailed:
                return False
            if not authenticated:
                return False
            user, token = authenticated
            if not user or not getattr(user, "is_authenticated", False):
                return False
            request.user = user
            request.auth = token

        scope = getattr(raw_req, "_authenticated_request_scope", None)
        org = scope[0] if isinstance(scope, tuple) and scope else None
        if org is None:
            return False

        request._spend_summary_org_id = org.id
        org_api_key = getattr(request, "org_api_key", None)
        if org_api_key is not None:
            request._spend_summary_scope = "api_key"
            request._spend_summary_org_api_key = org_api_key
            return True

        level = user.get_membership_level(org)
        if level is None:
            return False
        if level >= Level.ADMIN:
            request._spend_summary_scope = "org_admin"
        else:
            request._spend_summary_scope = "member"
            request._spend_summary_user_id = str(user.id)
        return True


def _period_start(period):
    """Calculate the start of the current budget period (UTC)."""
    now = datetime.now(UTC)
    if period == "daily":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "weekly":
        days_since_monday = now.weekday()
        start = now - timedelta(days=days_since_monday)
        return start.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "monthly":
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    elif period == "total":
        return datetime.min.replace(tzinfo=UTC)
    # default monthly
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _days_before(moment):
    """The ledger rows of the UTC days that began before ``moment``.

    A row has the spend of a whole day. It counts in the window that the day
    begins in, so windows that together are the period count it once."""
    moment = moment.astimezone(UTC)
    if moment.time() == time.min:
        return Q(spend_date__lt=moment.date())
    return Q(spend_date__lte=moment.date())


_ORG_BUDGET_KEYS = (
    "org_limit",
    "hard_limit",
    "organization",
    "org",
    "orgLimit",
    "hardLimit",
)


def _has_positive_budget_limit(value: Any) -> bool:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return value > 0
    if isinstance(value, dict):
        limit = value.get("limit")
        return (
            isinstance(limit, int | float) and not isinstance(limit, bool) and limit > 0
        )
    return False


def _configured_budget_scopes(org_id) -> tuple[bool, bool]:
    """Return ``(has_org_budget, has_tag_budgets)`` for the org's active config."""
    config = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization_id=org_id, is_active=True, deleted=False
        )
        .only("budgets")
        .first()
    )
    budgets = config.budgets if config is not None else None
    if not isinstance(budgets, dict):
        return False, False
    has_org = any(
        _has_positive_budget_limit(budgets.get(key)) for key in _ORG_BUDGET_KEYS
    )
    has_tags = bool(budgets.get("tags"))
    return has_org, has_tags


class SpendSummaryView(APIView):
    """
    Returns aggregated spend data so the gateway can seed budget counters
    on startup.  Authenticated by admin token (not user JWT).

    GET /agentcc/spend-summary/?period=monthly

    With page_size=N an answer has at most N organizations, and next_cursor:
    send it as cursor to get the next page, until it is empty. Every
    organization is on one page. With org_id=ID it has that organization only.

    With since=T, until=T or both it counts the requests of the period that
    started in [since, until), and names both. What is known by the day only
    counts in the window that the day begins in. The answers for windows that
    cover the period add up to the one for all of it, so a caller can read a
    period that is too long for one answer in pieces.

    Response:
    {
      "status": true,
      "result": {
        "period": "monthly",
        "period_start": "2026-03-01T00:00:00+00:00",
        "orgs": {
          "<org_id>": {
            "total_spend": 82.50,
            "per_key": {"build-service": 40.0, ...},
            "per_user": {"alice": 30.0, ...},
            "per_model": {"gpt-4o": 50.0, ...}
          }
        }
      }
    }
    """

    authentication_classes = []
    permission_classes = [_IsAdminTokenOrConsoleOrg]
    renderer_classes = [JSONRenderer]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=SpendSummaryQuerySerializer,
        responses={
            200: SpendSummaryResponseSerializer,
            500: AgentccErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def get(self, request):
        try:
            period = request.validated_query_data.get("period", "monthly")
            start = _period_start(period)

            logs = spend_request_logs().filter(started_at__gte=start, cache_hit=False)
            buckets = AgentccRequestMetricBucket.no_workspace_objects.filter(
                bucket_start__gte=start,
                deleted=False,
            )
            ledger = AgentccSpendLedger.no_workspace_objects.filter(deleted=False)
            if period != "total":
                ledger = ledger.filter(spend_date__gte=start.date())
            window = {}
            if since := request.validated_query_data.get("since"):
                logs = logs.filter(started_at__gte=since)
                buckets = buckets.filter(bucket_start__gte=since)
                ledger = ledger.exclude(_days_before(since))
                window["since"] = since.isoformat()
            if until := request.validated_query_data.get("until"):
                logs = logs.filter(started_at__lt=until)
                buckets = buckets.filter(bucket_start__lt=until)
                ledger = ledger.filter(_days_before(until))
                window["until"] = until.isoformat()
            if only_org := request.validated_query_data.get("org_id"):
                logs = logs.filter(organization_id=only_org)
                buckets = buckets.filter(organization_id=only_org)
                ledger = ledger.filter(organization_id=only_org)
            scope_kind = None
            console_org_id: Any = None
            gateway_org_spend: Decimal | None = None
            extra: dict[str, Any] = {}
            if not getattr(request, "_spend_summary_admin", False):
                org_id = getattr(request, "_spend_summary_org_id", None)
                if org_id is None:
                    return self._gm.forbidden_response("Organization required")
                console_org_id = org_id
                matches_requested_org = not only_org or str(only_org) == str(org_id)
                logs = logs.filter(organization_id=org_id)
                buckets = buckets.filter(organization_id=org_id)
                ledger = ledger.filter(organization_id=org_id)
                scope_kind = getattr(request, "_spend_summary_scope", None)
                if scope_kind == "api_key":
                    org_api_key = getattr(request, "_spend_summary_org_api_key", None)
                    if org_api_key is None:
                        return self._gm.forbidden_response("API key required")
                    key_ids = _matching_request_log_key_ids(org_id, org_api_key)
                    logs = (
                        logs.filter(api_key_id__in=key_ids) if key_ids else logs.none()
                    )
                    buckets = (
                        buckets.filter(api_key_id__in=key_ids)
                        if key_ids
                        else buckets.none()
                    )
                    ledger = (
                        ledger.filter(api_key_id__in=key_ids)
                        if key_ids
                        else ledger.none()
                    )
                elif scope_kind == "member":
                    caller_user_id = getattr(request, "_spend_summary_user_id", None)
                    if not caller_user_id:
                        return self._gm.forbidden_response("User required")
                    organization_logs = logs
                    logs = logs.filter(user_id=caller_user_id)
                    # No more than Analytics shows this member already: the
                    # gateway's requests stand in no workspace, and only the
                    # default workspace of the organization reads those.
                    workspace = getattr(request, "workspace", None)
                    if getattr(workspace, "is_default", False):
                        org_spend = float(
                            sum(
                                qs.filter(
                                    workspace_q(workspace, "workspace", qs.model)
                                ).aggregate(total=Sum("cost"))["total"]
                                or 0
                                for qs in (organization_logs, buckets)
                            )
                        )
                        if not window and matches_requested_org:
                            has_org_budget, _ = _configured_budget_scopes(org_id)
                            if has_org_budget:
                                gw_org_spend, _ = gateway_budget_spend(
                                    org_id, period, include_tags=False
                                )
                                if gw_org_spend is not None:
                                    org_spend = max(org_spend, float(gw_org_spend))
                        extra["organization_spend"] = org_spend
                    # Unstored metric buckets carry no user_id, so member-scoped
                    # callers only read stored logs and rolled-up spend ledger rows.
                    buckets = buckets.none()
                    ledger = ledger.filter(user_id=caller_user_id)
                elif scope_kind != "org_admin":
                    return self._gm.forbidden_response("Insufficient permissions")
                elif not window and matches_requested_org:
                    has_org_budget, has_tag_budgets = _configured_budget_scopes(org_id)
                    if has_org_budget or has_tag_budgets:
                        gw_org_spend, tag_extra = gateway_budget_spend(
                            org_id, period, include_tags=has_tag_budgets
                        )
                        extra |= tag_extra
                        if has_org_budget and gw_org_spend is not None:
                            gateway_org_spend = gw_org_spend

            paging = {}
            page_size = request.validated_query_data.get("page_size")
            if page_size is not None:
                paging["next_cursor"] = ""
                # Every other caller reads one organization.
                if scope_kind is None:
                    page, paging["next_cursor"] = _page_of_organizations(
                        logs,
                        buckets,
                        ledger,
                        request.validated_query_data.get("cursor"),
                        page_size,
                    )
                    logs = logs.filter(organization_id__in=page)
                    buckets = buckets.filter(organization_id__in=page)
                    ledger = ledger.filter(organization_id__in=page)

            cost_sum = Coalesce(Sum("cost"), Value(0), output_field=DecimalField())

            org_totals: dict[str, Decimal] = {}
            per_key_totals: dict[str, dict[str, Decimal]] = {}
            per_user_totals: dict[str, dict[str, Decimal]] = {}
            per_model_totals: dict[str, dict[str, Decimal]] = {}

            for qs in (logs, buckets, ledger):
                for row in (
                    qs.values("organization_id")
                    .annotate(total=cost_sum)
                    .filter(total__gt=0)
                ):
                    org_str = str(row["organization_id"])
                    org_totals[org_str] = org_totals.get(
                        org_str, Decimal("0")
                    ) + Decimal(row["total"])

            # The gateway charges the name at request time, even if the key is
            # later renamed. For ID-only logs, unstored buckets, and ID-only
            # ledger rows, resolve the name within the org.
            stored_name = (
                AgentccAPIKey.no_workspace_objects.filter(
                    organization_id=OuterRef("organization_id"),
                    gateway_key_id=OuterRef("api_key_id"),
                )
                .order_by()
                .values("name")[:1]
            )
            for row in (
                logs.annotate(
                    key_name=Coalesce(
                        KeyTextTransform("auth_key_name", "metadata"),
                        Subquery(stored_name),
                        output_field=TextField(),
                    ),
                )
                .values("organization_id", "key_name")
                .exclude(key_name="")
                .annotate(total=cost_sum)
                .filter(total__gt=0)
            ):
                org_str = str(row["organization_id"])
                if org_str in org_totals and row["key_name"]:
                    org_keys = per_key_totals.setdefault(org_str, {})
                    org_keys[row["key_name"]] = org_keys.get(
                        row["key_name"], Decimal("0")
                    ) + Decimal(row["total"])

            for row in (
                buckets.exclude(api_key_id="")
                .annotate(
                    key_name=Coalesce(
                        Subquery(stored_name),
                        Value(""),
                        output_field=TextField(),
                    ),
                )
                .values("organization_id", "key_name")
                .exclude(key_name="")
                .annotate(total=cost_sum)
                .filter(total__gt=0)
            ):
                org_str = str(row["organization_id"])
                if org_str in org_totals and row["key_name"]:
                    org_keys = per_key_totals.setdefault(org_str, {})
                    org_keys[row["key_name"]] = org_keys.get(
                        row["key_name"], Decimal("0")
                    ) + Decimal(row["total"])

            for row in (
                ledger.exclude(key_name="")
                .values("organization_id", "key_name")
                .annotate(total=cost_sum)
                .filter(total__gt=0)
            ):
                org_str = str(row["organization_id"])
                if org_str in org_totals and row["key_name"]:
                    org_keys = per_key_totals.setdefault(org_str, {})
                    org_keys[row["key_name"]] = org_keys.get(
                        row["key_name"], Decimal("0")
                    ) + Decimal(row["total"])

            for row in (
                ledger.filter(key_name="")
                .exclude(api_key_id="")
                .annotate(
                    resolved_key_name=Coalesce(
                        Subquery(stored_name),
                        Value(""),
                        output_field=TextField(),
                    ),
                )
                .values("organization_id", "resolved_key_name")
                .exclude(resolved_key_name="")
                .annotate(total=cost_sum)
                .filter(total__gt=0)
            ):
                org_str = str(row["organization_id"])
                if org_str in org_totals and row["resolved_key_name"]:
                    org_keys = per_key_totals.setdefault(org_str, {})
                    org_keys[row["resolved_key_name"]] = org_keys.get(
                        row["resolved_key_name"], Decimal("0")
                    ) + Decimal(row["total"])

            # Key budgets kept under a gateway key ID read back spend by api_key_id
            # so restarts without Redis keep pre- and post-rename spend together.
            if org_totals:
                budgeted_key_ids: dict[str, set[str]] = {}
                for oid, cfg_budgets in AgentccOrgConfig.no_workspace_objects.filter(
                    organization_id__in=list(org_totals),
                    is_active=True,
                    deleted=False,
                ).values_list("organization_id", "budgets"):
                    idents = budget_key_identifiers(cfg_budgets)
                    if idents:
                        budgeted_key_ids[str(oid)] = idents
                if budgeted_key_ids:
                    per_key_id_totals: dict[str, dict[str, Decimal]] = {}
                    budgeted_org_ids = list(budgeted_key_ids)
                    all_budgeted_key_ids = sorted(
                        {
                            ident
                            for idents in budgeted_key_ids.values()
                            for ident in idents
                        }
                    )
                    for qs in (logs, buckets, ledger):
                        for row in (
                            qs.filter(
                                organization_id__in=budgeted_org_ids,
                                api_key_id__in=all_budgeted_key_ids,
                            )
                            .values("organization_id", "api_key_id")
                            .annotate(total=cost_sum)
                            .filter(total__gt=0)
                        ):
                            org_str = str(row["organization_id"])
                            key_id = str(row["api_key_id"])
                            if key_id in budgeted_key_ids.get(org_str, ()):
                                by_id = per_key_id_totals.setdefault(org_str, {})
                                by_id[key_id] = by_id.get(
                                    key_id, Decimal("0")
                                ) + Decimal(row["total"])
                    for org_str, by_id in per_key_id_totals.items():
                        org_keys = per_key_totals.setdefault(org_str, {})
                        for key_id, total in by_id.items():
                            if key_id not in org_keys:
                                org_keys[key_id] = total

            # Per-org, per-user spend (omitted for API-key-pair callers, which
            # are scoped strictly to their own key's spend).
            if scope_kind != "api_key":
                for user_qs in (logs, ledger):
                    for row in (
                        user_qs.exclude(user_id__isnull=True)
                        .exclude(user_id="")
                        .values("organization_id", "user_id")
                        .annotate(total=cost_sum)
                        .filter(total__gt=0)
                    ):
                        org_str = str(row["organization_id"])
                        if org_str in org_totals:
                            org_users = per_user_totals.setdefault(org_str, {})
                            org_users[row["user_id"]] = org_users.get(
                                row["user_id"], Decimal("0")
                            ) + Decimal(row["total"])

            # Per-org, per-model spend
            for qs in (logs, buckets, ledger):
                for row in (
                    qs.exclude(model__isnull=True)
                    .exclude(model="")
                    .values("organization_id", "model")
                    .annotate(total=cost_sum)
                    .filter(total__gt=0)
                ):
                    org_str = str(row["organization_id"])
                    if org_str in org_totals:
                        org_models = per_model_totals.setdefault(org_str, {})
                        org_models[row["model"]] = org_models.get(
                            row["model"], Decimal("0")
                        ) + Decimal(row["total"])

            if (
                scope_kind == "org_admin"
                and console_org_id is not None
                and gateway_org_spend is not None
                and gateway_org_spend > Decimal("0")
            ):
                org_str = str(console_org_id)
                if gateway_org_spend > org_totals.get(org_str, Decimal("0")):
                    org_totals[org_str] = gateway_org_spend

            result = {
                org_str: {
                    "total_spend": float(total),
                    "per_key": {
                        k: float(v) for k, v in per_key_totals.get(org_str, {}).items()
                    },
                    "per_user": {
                        u: float(v) for u, v in per_user_totals.get(org_str, {}).items()
                    },
                    "per_model": {
                        m: float(v)
                        for m, v in per_model_totals.get(org_str, {}).items()
                    },
                }
                for org_str, total in org_totals.items()
            }

            return self._gm.success_response(
                {
                    "period": period,
                    "period_start": start.isoformat(),
                    **window,
                    "orgs": result,
                    **extra,
                    **paging,
                }
            )
        except Exception as e:
            logger.exception("spend_summary_error", error=str(e))
            return self._gm.internal_server_error_response("Internal server error")
