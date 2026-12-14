from datetime import UTC, datetime, timedelta

import structlog
from django.db.models import DecimalField, OuterRef, Subquery, Sum, TextField, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication
from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.permissions import IsAdminToken
from agentcc.serializers.contracts import (
    AgentccErrorResponseSerializer,
    SpendSummaryQuerySerializer,
    SpendSummaryResponseSerializer,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


class _IsAdminTokenOrConsoleOrg(BasePermission):
    """Allow gateway admin token (all orgs) or authenticated console user (own org only)."""

    def has_permission(self, request, view):
        if IsAdminToken().has_permission(request, view):
            request._spend_summary_admin = True
            return True
        request._spend_summary_admin = False
        raw_req = getattr(request, "_request", request)
        user = getattr(request, "user", None)
        if not user or not getattr(user, "is_authenticated", False):
            user = getattr(raw_req, "user", None)
        if not user or not getattr(user, "is_authenticated", False):
            # The view has no authentication classes, so the gateway's admin
            # token is never decoded as a JWT. A console user's Bearer JWT is
            # authenticated here instead, once the admin-token check failed.
            try:
                authenticated = APIKeyAuthentication().authenticate(request)
            except AuthenticationFailed:
                return False
            if not authenticated:
                return False
            user = authenticated[0]
        if not user or not getattr(user, "is_authenticated", False):
            return False
        org = (
            getattr(request, "organization", None)
            or getattr(raw_req, "organization", None)
            or getattr(user, "organization", None)
        )
        if org is None:
            return False
        request._spend_summary_org_id = org.id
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


class SpendSummaryView(APIView):
    """
    Returns aggregated spend data so the gateway can seed budget counters
    on startup.  Authenticated by admin token (not user JWT).

    GET /agentcc/spend-summary/?period=monthly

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

            logs = AgentccRequestLog.no_workspace_objects.filter(
                started_at__gte=start,
                deleted=False,
            )
            if not getattr(request, "_spend_summary_admin", False):
                org_id = getattr(request, "_spend_summary_org_id", None)
                if org_id is None:
                    return self._gm.forbidden_response("Organization required")
                logs = logs.filter(organization_id=org_id)

            cost_sum = Coalesce(Sum("cost"), Value(0), output_field=DecimalField())

            # Per-org total spend
            org_rows = (
                logs.values("organization_id")
                .annotate(total=cost_sum)
                .filter(total__gt=0)
            )

            result = {}
            for row in org_rows:
                org_str = str(row["organization_id"])
                result[org_str] = {
                    "total_spend": float(row["total"]),
                    "per_key": {},
                    "per_user": {},
                    "per_model": {},
                }

            # The gateway charges the name at request time, even if the key is
            # later renamed. For ID-only logs, resolve the name within the org.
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
                if org_str in result and row["key_name"]:
                    result[org_str]["per_key"][row["key_name"]] = float(row["total"])

            # Per-org, per-user spend
            for row in (
                logs.exclude(user_id__isnull=True)
                .exclude(user_id="")
                .values("organization_id", "user_id")
                .annotate(total=cost_sum)
                .filter(total__gt=0)
            ):
                org_str = str(row["organization_id"])
                if org_str in result:
                    result[org_str]["per_user"][row["user_id"]] = float(row["total"])

            # Per-org, per-model spend
            for row in (
                logs.exclude(model__isnull=True)
                .exclude(model="")
                .values("organization_id", "model")
                .annotate(total=cost_sum)
                .filter(total__gt=0)
            ):
                org_str = str(row["organization_id"])
                if org_str in result:
                    result[org_str]["per_model"][row["model"]] = float(row["total"])

            return self._gm.success_response(
                {
                    "period": period,
                    "period_start": start.isoformat(),
                    "orgs": result,
                }
            )
        except Exception as e:
            logger.exception("spend_summary_error", error=str(e))
            return self._gm.internal_server_error_response("Internal server error")
