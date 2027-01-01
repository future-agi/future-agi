"""Live MCP Connectors Usage & Attribution Analytics.

Serves both:
- ``GET /agentcc/mcp/analytics/`` (and without trailing slash)
- ``GET /agentcc/gateways/<gateway_id>/mcp-analytics/`` (and without trailing slash)

Aggregates real ``AgentccToolCall`` rows directly in PostgreSQL scoped
strictly to the caller's organization, gateway/virtual-server filter, scope,
and contiguous bucket window `[slots[0], window_end)`, enriching only distinct
``api_key_id`` and ``user_id`` values plus the 50 most recent calls.
"""

import math
import statistics
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from django.db import transaction
from django.db.models import (
    BigIntegerField,
    BooleanField,
    Case,
    Count,
    DateTimeField,
    F,
    FloatField,
    Func,
    Max,
    Min,
    Q,
    Sum,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import (
    Cast,
    Coalesce,
    Lower,
    NullIf,
    Trim,
    TruncDay,
    TruncHour,
)
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.utils import get_user_organization
from agentcc.models import AgentccMCPCredential, AgentccOrgConfig, AgentccToolCall
from agentcc.models.mcp_tool_call import GUARDRAIL_BLOCK_CODES
from agentcc.permissions import may_change_gateway
from agentcc.serializers.mcp_analytics import (
    MCPAnalyticsErrorResponseSerializer,
    MCPAnalyticsQuerySerializer,
    MCPAnalyticsResponseSerializer,
)
from agentcc.services.attribution_enrichment import (
    api_key_info_for,
    format_iso_utc,
    parse_analytics_window,
    resolve_api_keys,
    resolve_users,
    user_info_for,
)
from agentcc.services.percentile import OrderedPercentile
from agentcc.services.read_time_limit import limit_read_time
from tfc.permissions.rbac import _is_workspace_bound_key
from tfc.utils.api_contracts import validated_request

_RECENT_CALLS_LIMIT = 50
_TOP_CLIENTS_LIMIT = 10
_GUARDRAIL_BLOCK_ACTIONS = ("block", "deny", "blocked", "denied")
_ERROR_OUTCOMES = ("error", "is_error", "timeout", "cancelled")
_MANAGED_OR_OAUTH_TYPES = (
    "managed",
    "managed_vendor",
    "oauth",
    "platform_oauth",
    "managed_oauth",
)
_PERSONAL_SCOPE_HINTS = ("personal", "user", "end_user")
_WORKSPACE_SCOPE_HINTS = ("workspace", "shared")

logger = structlog.get_logger(__name__)


@dataclass
class _TimeSlotAccumulator:
    calls: int = 0
    success: int = 0
    errors: int = 0
    guardrail_blocks: int = 0
    latencies: list[int] = field(default_factory=list)


def _error_response(http_status: int, code: str, message: str) -> Response:
    resp = Response(
        {
            "type": "error",
            "code": code,
            "detail": message,
            "error": {"code": code, "message": message},
        },
        status=http_status,
    )
    resp["Cache-Control"] = "no-store"
    return resp


def _resolve_verified_org(request):
    """Verify authentication, org/workspace context, and org membership."""
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None, _error_response(
            status.HTTP_401_UNAUTHORIZED,
            "unauthorized",
            "Authentication required.",
        )

    org = getattr(request, "organization", None)
    if org is None:
        org = get_user_organization(user)
    if org is None or getattr(org, "id", None) is None:
        return None, _error_response(
            status.HTTP_400_BAD_REQUEST,
            "invalid_request",
            "Organization context is required.",
        )

    workspace = getattr(request, "workspace", None)
    if workspace is not None:
        ws_org_id = getattr(workspace, "organization_id", None)
        if ws_org_id is not None and str(ws_org_id) != str(org.id):
            return None, _error_response(
                status.HTTP_400_BAD_REQUEST,
                "invalid_request",
                "Organization and workspace context mismatch.",
            )

    get_level = getattr(user, "get_membership_level", None)
    if callable(get_level) and get_level(org) is None:
        return None, _error_response(
            status.HTTP_403_FORBIDDEN,
            "forbidden",
            "You are not a member of this organization.",
        )

    return org, None


def _connector_display_name(server_id: str) -> str:
    cleaned = (server_id or "").strip()
    if not cleaned:
        return "Unknown"
    return cleaned.replace("_", " ").replace("-", " ").title()


def _round_ms(value: float | int | None) -> int:
    if value is None:
        return 0
    return int(round(value))


def _p50_ms(latencies: list[int]) -> int:
    if not latencies:
        return 0
    return int(round(statistics.median(latencies)))


def _percentile_ms(latencies: list[int], pct: int) -> int:
    """Nearest-rank percentile latency in integer milliseconds."""
    if not latencies:
        return 0
    ordered = sorted(latencies)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return int(round(ordered[idx]))


def _rate_pct(numerator: int, denominator: int) -> float:
    if not denominator:
        return 0.0
    return round((numerator / denominator) * 100.0, 1)


def _time_bucket_slots(
    range_key: str, now: datetime
) -> tuple[list[datetime], str, timedelta]:
    """Return contiguous UTC bucket timestamps, display format, and slot width."""
    now_utc = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
    if range_key == "24h":
        end_slot = now_utc.replace(minute=0, second=0, microsecond=0)
        count = 24
        step = timedelta(hours=1)
        label_fmt = "%H:%M"
    else:
        end_slot = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
        count = 7 if range_key == "7d" else 30
        step = timedelta(days=1)
        label_fmt = "%b %d"
    slots = [end_slot - step * (count - 1 - i) for i in range(count)]
    return slots, label_fmt, step


def _normalize_slot(ts: datetime, range_key: str) -> datetime:
    ts_utc = ts.astimezone(UTC) if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    if range_key == "24h":
        return ts_utc.replace(minute=0, second=0, microsecond=0)
    return ts_utc.replace(hour=0, minute=0, second=0, microsecond=0)


def _build_time_buckets(
    matched: list[Mapping[str, Any]], range_key: str, now: datetime
) -> list[dict[str, Any]]:
    """Aggregate ``matched`` rows into contiguous UTC time buckets without clamping."""
    if not matched:
        return []
    slots, label_fmt, _ = _time_bucket_slots(range_key, now)
    buckets_map: dict[datetime, _TimeSlotAccumulator] = {
        slot: _TimeSlotAccumulator() for slot in slots
    }
    first_slot = slots[0]
    last_slot = slots[-1]

    for row in matched:
        ts = row.get("ts")
        if ts is None:
            continue
        slot = _normalize_slot(ts, range_key)
        if slot < first_slot or slot > last_slot:
            continue
        bucket = buckets_map[slot]
        bucket.calls += 1
        if row["is_success"]:
            bucket.success += 1
        if row["is_err"]:
            bucket.errors += 1
        if row["is_block"]:
            bucket.guardrail_blocks += 1
        if row.get("latency_ms") is not None:
            bucket.latencies.append(row["latency_ms"])

    return [
        {
            "ts": format_iso_utc(slot),
            "label": slot.strftime(label_fmt),
            "total_calls": buckets_map[slot].calls,
            "success_calls": buckets_map[slot].success,
            "errors": buckets_map[slot].errors,
            "guardrail_blocks": buckets_map[slot].guardrail_blocks,
            "p50_latency_ms": _p50_ms(buckets_map[slot].latencies),
            "p95_latency_ms": _percentile_ms(buckets_map[slot].latencies, 95),
        }
        for slot in slots
    ]


def _load_org_mcp_hints(org, filter_gateway_id: str) -> tuple[set[str], set[str]]:
    """Read personal-scoped server IDs and gateway match aliases from active OrgConfig."""
    match_ids = {filter_gateway_id} if filter_gateway_id else set()
    personal_servers: set[str] = set()
    try:
        # A failed query must not break the transaction that the view runs in.
        with transaction.atomic():
            mcp = (
                AgentccOrgConfig.no_workspace_objects.filter(
                    organization=org, is_active=True, deleted=False
                )
                .order_by("-version")
                .values_list("mcp", flat=True)
                .first()
            )
        if isinstance(mcp, dict):
            if filter_gateway_id:
                vservers = mcp.get("virtual_servers")
                if isinstance(vservers, dict):
                    for slug, spec in vservers.items():
                        vs_id = (
                            str(spec.get("id") or "").strip()
                            if isinstance(spec, dict)
                            else ""
                        )
                        if filter_gateway_id == slug or (
                            vs_id and filter_gateway_id == vs_id
                        ):
                            match_ids.add(slug)
                            if vs_id:
                                match_ids.add(vs_id)

            servers = mcp.get("servers")
            if isinstance(servers, dict):
                for sid, spec in servers.items():
                    if not isinstance(spec, dict):
                        continue
                    raw_scope = (
                        str(
                            spec.get("credential_scope")
                            or spec.get("auth_scope")
                            or spec.get("scope")
                            or ""
                        )
                        .strip()
                        .lower()
                    )
                    if raw_scope in _PERSONAL_SCOPE_HINTS:
                        personal_servers.add(str(sid))
    except Exception as exc:  # noqa: BLE001 - boundary exception handling
        logger.warning(
            "mcp_analytics_org_config_read_failed",
            organization_id=str(getattr(org, "id", "")),
            error_type=type(exc).__name__,
        )
    # Fall back to stored MCP credential scopes when a server has only user /
    # end_user credentials (no shared credential) and no explicit org-config scope.
    for sid, scope in _credential_scopes_for_org(org.id).items():
        if scope in (
            AgentccMCPCredential.Scope.USER,
            AgentccMCPCredential.Scope.END_USER,
        ):
            personal_servers.add(sid)
    return match_ids, personal_servers


def _credential_scopes_for_org(org_id) -> dict[str, str]:
    """Resolve per-server credential scope from stored MCP credentials.

    If any shared credential exists for a server, prefer shared/workspace;
    otherwise classify servers with user or end_user credentials as personal.
    """
    try:
        with transaction.atomic():
            rows = list(
                AgentccMCPCredential.objects.filter(organization_id=org_id).values(
                    "server_id", "scope"
                )
            )
        scopes: dict[str, str] = {}
        for row in rows:
            sid = str(row["server_id"] or "").strip()
            if not sid:
                continue
            if sid not in scopes or row["scope"] == AgentccMCPCredential.Scope.SHARED:
                scopes[sid] = row["scope"]
        return scopes
    except Exception:  # noqa: BLE001 - boundary exception handling
        return {}


def _txt_val(value: str) -> Value:
    return Value(value, output_field=TextField())


def _trim_text(expr) -> Trim:
    src = Cast(F(expr), output_field=TextField()) if isinstance(expr, str) else expr
    return Trim(Coalesce(src, _txt_val(""), output_field=TextField()))


def _scope_case(personal_server_ids: set[str]):
    scope_whens = [
        When(_ev_scope_raw__in=_PERSONAL_SCOPE_HINTS, then=_txt_val("personal")),
        When(_ev_scope_raw__in=_WORKSPACE_SCOPE_HINTS, then=_txt_val("workspace")),
        When(_cred_src__in=_PERSONAL_SCOPE_HINTS, then=_txt_val("personal")),
        When(_cred_src__in=_WORKSPACE_SCOPE_HINTS, then=_txt_val("workspace")),
    ]
    if personal_server_ids:
        scope_whens.append(
            When(
                _server_trimmed__in=sorted(personal_server_ids),
                then=_txt_val("personal"),
            )
        )
    return Case(
        *scope_whens,
        default=_txt_val("workspace"),
        output_field=TextField(),
    )


def filter_tool_calls_by_scope(queryset, org, scope: str):
    """Filter an ``AgentccToolCall`` queryset using the MCP analytics scope rule."""
    normalized = (scope or "").strip().lower()
    if normalized not in {"all", "personal", "workspace"}:
        raise ValueError("scope must be all, personal, or workspace")
    if normalized == "all":
        return queryset
    _, personal_server_ids = (
        _load_org_mcp_hints(org, "") if org is not None else (set(), set())
    )
    ev_scope_raw = Coalesce(
        NullIf(Lower(_trim_text(KeyTextTransform("scope", "evidence"))), _txt_val("")),
        Lower(_trim_text(KeyTextTransform("credential_scope", "evidence"))),
        output_field=TextField(),
    )
    return (
        queryset.annotate(
            _ev_scope_raw=ev_scope_raw,
            _cred_src=Lower(_trim_text("credential_source")),
            _server_trimmed=_trim_text("server_id"),
        )
        .annotate(eff_scope=_scope_case(personal_server_ids))
        .filter(eff_scope=normalized)
    )


def _annotate_analytics_fields(qs, personal_server_ids: set[str]):
    """Annotate SQL expressions matching MCP analytics classification rules."""
    ev_scope_raw = Coalesce(
        NullIf(Lower(_trim_text(KeyTextTransform("scope", "evidence"))), _txt_val("")),
        Lower(_trim_text(KeyTextTransform("credential_scope", "evidence"))),
        output_field=TextField(),
    )
    cred_src_norm = Lower(_trim_text("credential_source"))
    server_trimmed = _trim_text("server_id")

    eff_ts = Coalesce(
        F("started_at"),
        Case(
            When(
                ts_ms__isnull=False,
                ts_ms__gt=0,
                then=Func(
                    Cast(F("ts_ms"), FloatField()) / Value(1000.0),
                    function="to_timestamp",
                    output_field=DateTimeField(),
                ),
            ),
            default=Value(None, output_field=DateTimeField()),
            output_field=DateTimeField(),
        ),
        output_field=DateTimeField(),
    )

    qs = qs.annotate(
        _ev_scope_raw=ev_scope_raw,
        _cred_src=cred_src_norm,
        _server_trimmed=server_trimmed,
        eff_ts=eff_ts,
        eff_connector_id=Coalesce(
            NullIf(server_trimmed, _txt_val("")),
            _txt_val("unknown"),
            output_field=TextField(),
        ),
        tool_trimmed=_trim_text("tool"),
        api_key_trimmed=_trim_text("api_key_id"),
        eff_user_id=Coalesce(
            NullIf(_trim_text("user_id"), _txt_val("")),
            _trim_text(KeyTextTransform("end_user", "evidence")),
            output_field=TextField(),
        ),
        eff_client_id=Coalesce(
            NullIf(_trim_text("client_id"), _txt_val("")),
            NullIf(_trim_text("agent_framework"), _txt_val("")),
            NullIf(_trim_text("agent_id"), _txt_val("")),
            NullIf(
                _trim_text(KeyTextTransform("client_name", "evidence")), _txt_val("")
            ),
            NullIf(_trim_text(KeyTextTransform("client_id", "evidence")), _txt_val("")),
            NullIf(_trim_text("principal_kind"), _txt_val("")),
            _txt_val("unknown"),
            output_field=TextField(),
        ),
        _ev_gateway=_trim_text(KeyTextTransform("gateway_id", "evidence")),
        _ev_vs_id=_trim_text(KeyTextTransform("virtual_server_id", "evidence")),
        _ev_vs_slug=_trim_text(KeyTextTransform("virtual_server_slug", "evidence")),
        _row_vs=_trim_text("virtual_server_id"),
        _outcome=Lower(_trim_text("outcome")),
        _error_code=Lower(_trim_text("error_code")),
        _error_class=Lower(_trim_text("error_class")),
        _gr_action=Lower(_trim_text(KeyTextTransform("action", "guardrail"))),
        _gr_blocked_text=Lower(_trim_text(KeyTextTransform("blocked", "guardrail"))),
        _billing_mode=Lower(_trim_text("billing_mode")),
        _cred_type=Lower(_trim_text("credential_type")),
        _ev_auth_mode=Lower(
            Coalesce(
                NullIf(
                    _trim_text(KeyTextTransform("auth_mode", "evidence")), _txt_val("")
                ),
                _trim_text(KeyTextTransform("credential_type", "evidence")),
                output_field=TextField(),
            )
        ),
        eff_cost_micros=Case(
            When(
                ~Q(billed_cost_micros=0) & Q(billed_cost_micros__isnull=False),
                then=F("billed_cost_micros"),
            ),
            default=Coalesce(
                F("upstream_cost_micros"),
                Value(0, output_field=BigIntegerField()),
                output_field=BigIntegerField(),
            ),
            output_field=BigIntegerField(),
        ),
    )

    # The gateway sends the guardrail lists with every call. An older gateway
    # leaves them empty also when a guardrail blocked the call, so an object
    # with an empty "blocked" says nothing: the error code decides.
    guardrail_flagged_q = (
        Q(_gr_action__in=_GUARDRAIL_BLOCK_ACTIONS)
        | (
            Q(guardrail__has_key="blocked")
            & ~Q(_gr_blocked_text__in=("", "false", "0", "[]"))
        )
        | (
            Q(_outcome="denied")
            & Q(guardrail__isnull=False)
            & ~Q(guardrail={})
            & ~Q(guardrail__has_key="blocked")
        )
    )
    is_block_q = Q(_error_code__in=GUARDRAIL_BLOCK_CODES) | guardrail_flagged_q
    is_success_q = Q(_outcome="success") & Q(is_error=False) & ~is_block_q
    # A denied call that waits for an approval, as the list of tool calls reads
    # it: in the total only. An admin's Try a tool opens no approval, so it is an
    # error.
    is_held_q = (
        Q(_outcome="denied")
        & ~Q(principal_kind="admin")
        & (
            Q(_error_code="approval_required")
            | Q(_error_code="", _error_class="approval_required")
        )
        & ~is_block_q
    )
    is_error_call_q = (
        ~is_success_q
        & ~is_block_q
        & ~is_held_q
        & (Q(_outcome__in=_ERROR_OUTCOMES) | Q(is_error=True) | Q(_outcome="denied"))
    )
    is_managed_oauth_q = (
        Q(_billing_mode="managed")
        | Q(_cred_type__in=_MANAGED_OR_OAUTH_TYPES)
        | Q(_cred_src__in=_MANAGED_OR_OAUTH_TYPES)
        | Q(_ev_auth_mode__in=_MANAGED_OR_OAUTH_TYPES)
    )

    scope_whens = [
        When(_ev_scope_raw__in=_PERSONAL_SCOPE_HINTS, then=_txt_val("personal")),
        When(_ev_scope_raw__in=_WORKSPACE_SCOPE_HINTS, then=_txt_val("workspace")),
        When(_cred_src__in=_PERSONAL_SCOPE_HINTS, then=_txt_val("personal")),
        When(_cred_src__in=_WORKSPACE_SCOPE_HINTS, then=_txt_val("workspace")),
    ]
    if personal_server_ids:
        scope_whens.append(
            When(
                _server_trimmed__in=sorted(personal_server_ids),
                then=_txt_val("personal"),
            )
        )

    return qs.annotate(
        eff_scope=Case(
            *scope_whens,
            default=_txt_val("workspace"),
            output_field=TextField(),
        ),
        is_block=Case(
            When(is_block_q, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        ),
        is_success=Case(
            When(is_success_q, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        ),
        is_held=Case(
            When(is_held_q, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        ),
        is_error_call=Case(
            When(is_error_call_q, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        ),
        is_managed_oauth=Case(
            When(is_managed_oauth_q, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        ),
    )


def filter_scope(org, qs, scope: str):
    """The tool calls Analytics counts under ``scope`` (personal or workspace)."""
    if org is None:
        return qs
    _, personal_server_ids = _load_org_mcp_hints(org, "")
    return _annotate_analytics_fields(qs, personal_server_ids).filter(eff_scope=scope)


def _apply_gateway_filter(qs, filter_gateway_id: str, gateway_match_ids: set[str]):
    if not filter_gateway_id:
        return qs
    if filter_gateway_id.lower() == "default":
        return qs.filter(Q(_ev_gateway="") | Q(_ev_gateway__iexact="default"))

    match_list = sorted(gateway_match_ids)
    direct_ev_q = Q(_ev_gateway__in=match_list) | Q(
        _ev_gateway__iexact=filter_gateway_id
    )
    candidate_in_match = (
        Q(_row_vs__in=match_list)
        | Q(_ev_vs_id__in=match_list)
        | Q(_ev_vs_slug__in=match_list)
    )
    candidate_exact_gw = (
        Q(_row_vs=filter_gateway_id)
        | Q(_ev_vs_id=filter_gateway_id)
        | Q(_ev_vs_slug=filter_gateway_id)
    )
    no_named_ev_gw = Q(_ev_gateway="") | Q(_ev_gateway__iexact="default")
    return qs.filter(
        direct_ev_q
        | (no_named_ev_gw & candidate_in_match)
        | (candidate_in_match & candidate_exact_gw)
    )


def _top_values_map(
    qs, group_field: str, value_field: str, *, exclude_empty_value: bool = False
) -> dict[str, str]:
    """Return deterministic top value per ``group_field`` from grouped SQL counts."""
    filtered = qs.exclude(**{group_field: ""})
    if exclude_empty_value:
        filtered = filtered.exclude(**{value_field: ""})
    rows = (
        filtered.values(group_field, value_field)
        .annotate(cnt=Count("id"))
        .order_by(group_field, "-cnt", value_field)
    )
    top: dict[str, str] = {}
    for row in rows:
        top.setdefault(row[group_field], row[value_field])
    return top


def _aggregate_buckets_sql(
    qs, range_key: str, slots: list[datetime], label_fmt: str
) -> list[dict[str, Any]]:
    """Aggregate time buckets directly in SQL (max 30 output rows)."""
    trunc_expr = (
        TruncHour("eff_ts", tzinfo=UTC)
        if range_key == "24h"
        else TruncDay("eff_ts", tzinfo=UTC)
    )
    bucket_rows = (
        qs.exclude(eff_ts__isnull=True)
        .annotate(bucket_ts=trunc_expr)
        .values("bucket_ts")
        .annotate(
            total_calls=Count("id"),
            success_calls=Count("id", filter=Q(is_success=True)),
            errors=Count("id", filter=Q(is_error_call=True)),
            guardrail_blocks=Count("id", filter=Q(is_block=True)),
            p50_latency=OrderedPercentile(
                "PERCENTILE_CONT",
                0.5,
                F("latency_ms"),
                filter=Q(latency_ms__isnull=False),
            ),
            p95_latency=OrderedPercentile(
                "PERCENTILE_DISC",
                0.95,
                F("latency_ms"),
                filter=Q(latency_ms__isnull=False),
            ),
        )
    )
    by_slot: dict[datetime, Mapping[str, Any]] = {}
    for row in bucket_rows:
        bt = row["bucket_ts"]
        if bt is None:
            continue
        by_slot[_normalize_slot(bt, range_key)] = row

    result = []
    for slot in slots:
        row = by_slot.get(slot)
        result.append(
            {
                "ts": format_iso_utc(slot),
                "label": slot.strftime(label_fmt),
                "total_calls": row["total_calls"] if row else 0,
                "success_calls": row["success_calls"] if row else 0,
                "errors": row["errors"] if row else 0,
                "guardrail_blocks": row["guardrail_blocks"] if row else 0,
                "p50_latency_ms": _round_ms(row["p50_latency"]) if row else 0,
                "p95_latency_ms": _round_ms(row["p95_latency"]) if row else 0,
            }
        )
    return result


class MCPAnalyticsView(APIView):
    """GET /agentcc/mcp/analytics/ and GET /agentcc/gateways/<gateway_id>/mcp-analytics/"""

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=MCPAnalyticsQuerySerializer,
        responses={
            200: MCPAnalyticsResponseSerializer,
            400: MCPAnalyticsErrorResponseSerializer,
            401: MCPAnalyticsErrorResponseSerializer,
            403: MCPAnalyticsErrorResponseSerializer,
        },
    )
    @limit_read_time(answer=_error_response)
    def get(self, request, gateway_id: str | None = None):
        org, err_resp = _resolve_verified_org(request)
        if err_resp is not None or org is None:
            return err_resp
        org_id = str(org.id)

        params = request.query_params
        now = timezone.now()
        range_key, scope_key, _cutoff, err_msg = parse_analytics_window(params, now=now)
        if err_msg is not None or range_key is None or scope_key is None:
            return _error_response(
                status.HTTP_400_BAD_REQUEST,
                "invalid_request",
                err_msg or "Invalid analytics query parameters.",
            )

        filter_connector_id = (
            params.get("connector_id") or params.get("server_id") or ""
        ).strip()
        filter_api_key_id = (params.get("api_key_id") or "").strip()
        filter_user_id = (params.get("user_id") or "").strip()
        filter_gateway_id = str(
            gateway_id if gateway_id is not None else (params.get("gateway_id") or "")
        ).strip()

        slots, label_fmt, slot_step = _time_bucket_slots(range_key, now)
        window_start = slots[0]
        window_end = slots[-1] + slot_step
        window_start_ms = int(window_start.timestamp() * 1000)
        window_end_ms = int(window_end.timestamp() * 1000)

        gateway_match_ids, personal_server_ids = _load_org_mcp_hints(
            org, filter_gateway_id
        )

        qs = AgentccToolCall.objects.filter(organization=org).filter(
            Q(started_at__gte=window_start, started_at__lt=window_end)
            | Q(
                started_at__isnull=True,
                ts_ms__gte=window_start_ms,
                ts_ms__lt=window_end_ms,
            )
        )
        # Non-admin members, and a workspace-bound key whoever owns it, may only
        # see their own tool-call attribution (as in views/mcp_tool_calls.py).
        if _is_workspace_bound_key(request) or not may_change_gateway(
            request.user, org
        ):
            qs = qs.filter(user_id=str(request.user.pk))
        if filter_connector_id:
            qs = qs.filter(server_id=filter_connector_id)
        if filter_api_key_id:
            qs = qs.filter(api_key_id=filter_api_key_id)

        qs = _annotate_analytics_fields(qs, personal_server_ids)
        qs = _apply_gateway_filter(qs, filter_gateway_id, gateway_match_ids)
        if scope_key != "all":
            qs = qs.filter(eff_scope=scope_key)
        if filter_user_id:
            qs = qs.filter(eff_user_id=filter_user_id)

        summary_agg = qs.aggregate(
            total_calls=Count("id"),
            total_success=Count("id", filter=Q(is_success=True)),
            total_blocks=Count("id", filter=Q(is_block=True)),
            total_errors=Count("id", filter=Q(is_error_call=True)),
            total_cost_micros=Coalesce(Sum("eff_cost_micros"), Value(0)),
            managed_oauth_calls=Count("id", filter=Q(is_managed_oauth=True)),
            unique_users=Count("eff_user_id", distinct=True, filter=~Q(eff_user_id="")),
            unique_api_keys=Count(
                "api_key_trimmed", distinct=True, filter=~Q(api_key_trimmed="")
            ),
            active_connectors=Count("eff_connector_id", distinct=True),
            p50_latency=OrderedPercentile(
                "PERCENTILE_CONT",
                0.5,
                F("latency_ms"),
                filter=Q(latency_ms__isnull=False),
            ),
            p95_latency=OrderedPercentile(
                "PERCENTILE_DISC",
                0.95,
                F("latency_ms"),
                filter=Q(latency_ms__isnull=False),
            ),
        )
        total_calls = int(summary_agg["total_calls"] or 0)
        total_success = int(summary_agg["total_success"] or 0)
        total_blocks = int(summary_agg["total_blocks"] or 0)
        total_errors = int(summary_agg["total_errors"] or 0)
        total_cost_micros = int(summary_agg["total_cost_micros"] or 0)
        managed_oauth_calls = int(summary_agg["managed_oauth_calls"] or 0)
        byo_calls = total_calls - managed_oauth_calls

        if total_calls == 0:
            apps: list[dict[str, Any]] = []
            top_clients: list[dict[str, Any]] = []
            buckets: list[dict[str, Any]] = []
            by_user: list[dict[str, Any]] = []
            by_api_key: list[dict[str, Any]] = []
            recent_calls: list[dict[str, Any]] = []
        else:
            buckets = _aggregate_buckets_sql(qs, range_key, slots, label_fmt)

            app_rows = list(
                qs.values("eff_connector_id")
                .annotate(
                    scope=Min("eff_scope"),
                    calls=Count("id"),
                    success_calls=Count("id", filter=Q(is_success=True)),
                    guardrail_blocks=Count("id", filter=Q(is_block=True)),
                    errors=Count("id", filter=Q(is_error_call=True)),
                    p50_latency=OrderedPercentile(
                        "PERCENTILE_CONT",
                        0.5,
                        F("latency_ms"),
                        filter=Q(latency_ms__isnull=False),
                    ),
                    p95_latency=OrderedPercentile(
                        "PERCENTILE_DISC",
                        0.95,
                        F("latency_ms"),
                        filter=Q(latency_ms__isnull=False),
                    ),
                    unique_users=Count(
                        "eff_user_id", distinct=True, filter=~Q(eff_user_id="")
                    ),
                    unique_api_keys=Count(
                        "api_key_trimmed", distinct=True, filter=~Q(api_key_trimmed="")
                    ),
                )
                .order_by("-calls", "eff_connector_id")
            )
            app_top_tools = _top_values_map(
                qs, "eff_connector_id", "tool_trimmed", exclude_empty_value=True
            )
            apps = [
                {
                    "id": row["eff_connector_id"],
                    "name": _connector_display_name(row["eff_connector_id"]),
                    "scope": row["scope"] or "workspace",
                    "calls": row["calls"],
                    "success_rate": _rate_pct(row["success_calls"], row["calls"]),
                    "p50_latency_ms": _round_ms(row["p50_latency"]),
                    "p95_latency_ms": _round_ms(row["p95_latency"]),
                    "guardrail_blocks": row["guardrail_blocks"],
                    "errors": row["errors"],
                    "top_tool": app_top_tools.get(row["eff_connector_id"], ""),
                    "unique_users": row["unique_users"],
                    "unique_api_keys": row["unique_api_keys"],
                }
                for row in app_rows
            ]

            client_rows = list(
                qs.values("eff_client_id")
                .annotate(
                    calls=Count("id"),
                    success_calls=Count("id", filter=Q(is_success=True)),
                    errors=Count("id", filter=Q(is_error_call=True)),
                    guardrail_blocks=Count("id", filter=Q(is_block=True)),
                    p50_latency=OrderedPercentile(
                        "PERCENTILE_CONT",
                        0.5,
                        F("latency_ms"),
                        filter=Q(latency_ms__isnull=False),
                    ),
                    p95_latency=OrderedPercentile(
                        "PERCENTILE_DISC",
                        0.95,
                        F("latency_ms"),
                        filter=Q(latency_ms__isnull=False),
                    ),
                )
                .order_by("-calls", "eff_client_id")[:_TOP_CLIENTS_LIMIT]
            )
            top_clients = [
                {
                    "client_id": row["eff_client_id"],
                    "name": _connector_display_name(row["eff_client_id"]),
                    "calls": row["calls"],
                    "success_rate": _rate_pct(row["success_calls"], row["calls"]),
                    "errors": row["errors"],
                    "guardrail_blocks": row["guardrail_blocks"],
                    "p50_latency_ms": _round_ms(row["p50_latency"]),
                    "p95_latency_ms": _round_ms(row["p95_latency"]),
                }
                for row in client_rows
            ]

            user_rows = list(
                qs.exclude(eff_user_id="")
                .values("eff_user_id")
                .annotate(
                    calls=Count("id"),
                    success_calls=Count("id", filter=Q(is_success=True)),
                    errors=Count("id", filter=Q(is_error_call=True)),
                    guardrail_blocks=Count("id", filter=Q(is_block=True)),
                    last_called_at=Max("eff_ts"),
                )
                .order_by("-calls", "eff_user_id")
            )
            key_rows = list(
                qs.exclude(api_key_trimmed="")
                .values("api_key_trimmed")
                .annotate(
                    calls=Count("id"),
                    success_calls=Count("id", filter=Q(is_success=True)),
                    errors=Count("id", filter=Q(is_error_call=True)),
                    guardrail_blocks=Count("id", filter=Q(is_block=True)),
                    last_called_at=Max("eff_ts"),
                )
                .order_by("-calls", "api_key_trimmed")
            )

            resolved_users = resolve_users(
                org_id, [row["eff_user_id"] for row in user_rows]
            )
            resolved_keys = resolve_api_keys(
                org_id, [row["api_key_trimmed"] for row in key_rows]
            )

            user_top_connectors = _top_values_map(qs, "eff_user_id", "eff_connector_id")
            user_top_tools = _top_values_map(
                qs, "eff_user_id", "tool_trimmed", exclude_empty_value=True
            )
            by_user = []
            for row in user_rows:
                uid = row["eff_user_id"]
                uinfo = user_info_for(resolved_users, uid)
                by_user.append(
                    {
                        "user_id": uid,
                        "email": uinfo["email"],
                        "display_name": uinfo["display_name"],
                        "calls": row["calls"],
                        "success_rate": _rate_pct(row["success_calls"], row["calls"]),
                        "errors": row["errors"],
                        "guardrail_blocks": row["guardrail_blocks"],
                        "top_connector": user_top_connectors.get(uid, ""),
                        "top_tool": user_top_tools.get(uid, ""),
                        "last_called_at": format_iso_utc(row["last_called_at"]),
                    }
                )

            key_top_connectors = _top_values_map(
                qs, "api_key_trimmed", "eff_connector_id"
            )
            key_top_tools = _top_values_map(
                qs, "api_key_trimmed", "tool_trimmed", exclude_empty_value=True
            )
            by_api_key = []
            for row in key_rows:
                kid = row["api_key_trimmed"]
                kinfo = api_key_info_for(resolved_keys, kid)
                by_api_key.append(
                    {
                        "api_key_id": kid,
                        "key_name": kinfo["key_name"],
                        "key_prefix": kinfo["key_prefix"],
                        "calls": row["calls"],
                        "success_rate": _rate_pct(row["success_calls"], row["calls"]),
                        "errors": row["errors"],
                        "guardrail_blocks": row["guardrail_blocks"],
                        "top_connector": key_top_connectors.get(kid, ""),
                        "top_tool": key_top_tools.get(kid, ""),
                        "last_called_at": format_iso_utc(row["last_called_at"]),
                    }
                )

            recent_rows = list(
                qs.order_by(F("eff_ts").desc(nulls_last=True), "-id").values(
                    "id",
                    "eff_ts",
                    "eff_connector_id",
                    "tool_trimmed",
                    "api_key_trimmed",
                    "eff_user_id",
                    "is_success",
                    "is_block",
                    "_outcome",
                    "latency_ms",
                    "error_code",
                    "is_held",
                )[:_RECENT_CALLS_LIMIT]
            )
            recent_calls = []
            for row in recent_rows:
                kinfo = api_key_info_for(resolved_keys, row["api_key_trimmed"])
                uinfo = user_info_for(resolved_users, row["eff_user_id"])
                if row["is_success"]:
                    status_str = "ok"
                elif row["is_block"]:
                    status_str = "blocked"
                elif row["is_held"]:
                    status_str = "held_for_approval"
                elif row["_outcome"] == "denied":
                    status_str = "denied"
                else:
                    status_str = "error"
                decision_str = (
                    "deny"
                    if (row["is_block"] or row["_outcome"] == "denied")
                    else "allow"
                )
                recent_calls.append(
                    {
                        "id": row["id"],
                        "created_at": format_iso_utc(row["eff_ts"]),
                        "connector_id": row["eff_connector_id"],
                        "connector_name": _connector_display_name(
                            row["eff_connector_id"]
                        ),
                        "tool_name": row["tool_trimmed"],
                        "api_key_id": row["api_key_trimmed"],
                        "api_key_name": kinfo["key_name"],
                        "user_id": row["eff_user_id"],
                        "user_email": uinfo["email"],
                        "status": status_str,
                        "decision": decision_str,
                        "latency_ms": (
                            int(row["latency_ms"])
                            if row["latency_ms"] is not None
                            else 0
                        ),
                        "error_code": row["error_code"] or "",
                    }
                )

        payload: dict[str, Any] = {
            "source": "live",
            "range": range_key,
            "scope": scope_key,
            **({"gateway_id": filter_gateway_id} if filter_gateway_id else {}),
            "summary": {
                "total_calls": total_calls,
                "success_rate": _rate_pct(total_success, total_calls),
                "p50_latency_ms": _round_ms(summary_agg["p50_latency"]),
                "p95_latency_ms": _round_ms(summary_agg["p95_latency"]),
                "guardrail_blocks": total_blocks,
                "errors": total_errors,
                "error_count": total_errors,
                "unique_users": int(summary_agg["unique_users"] or 0),
                "unique_api_keys": int(summary_agg["unique_api_keys"] or 0),
                "active_connectors": int(summary_agg["active_connectors"] or 0),
                "estimated_spend_usd": round(total_cost_micros / 1_000_000.0, 6),
                "byo_calls": byo_calls,
                "managed_oauth_calls": managed_oauth_calls,
            },
            "buckets": buckets,
            "apps": apps,
            "top_apps": apps,
            "top_clients": top_clients,
            "by_user": by_user,
            "by_api_key": by_api_key,
            "recent_calls": recent_calls,
        }
        resp = Response(payload, status=status.HTTP_200_OK)
        resp["Cache-Control"] = "no-store"
        return resp
