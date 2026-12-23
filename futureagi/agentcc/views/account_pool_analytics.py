"""Connected Accounts Usage & Attribution Analytics (`GET /agentcc/account-pools/analytics`)."""

from datetime import UTC, timedelta
from typing import Any
from uuid import UUID

from django.db.models import (
    Avg,
    BigIntegerField,
    Case,
    Count,
    F,
    FloatField,
    Max,
    Q,
    Sum,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Lower, NullIf, Trim
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User
from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.serializers.account_pools import (
    AccountPoolsAnalyticsQuerySerializer,
    AccountPoolsAnalyticsResponseSerializer,
)
from agentcc.services import gateway_client
from agentcc.services.account_pool_persistence import persisted_pool_meta
from agentcc.services.gateway_client import GatewayClientError
from agentcc.views.account_pools import (
    _pool_error,
    _proxy_headers,
    _verified_caller_context,
)
from tfc.utils.api_contracts import validated_request

_RANGE_DELTAS = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
}
_VALID_SCOPES = frozenset({"all", "personal", "workspace"})
MAX_GROUP_BUCKETS = 200
MAX_MODEL_BREAKDOWN_ROWS = 5_000
MAX_RECENT_LOGS = 50
_ERROR_Q = Q(is_error=True) | Q(status_code__gte=400)


def _iso_utc(dt):
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _pct(num, den):
    return round((num / den) * 100.0, 2) if den else 0.0


def _fetch_pool_meta(org_id, user_id, role):
    try:
        gw_status, body = gateway_client.get_gateway_client().account_pools_request(
            "GET",
            "/-/account-pools",
            headers=_proxy_headers(org_id, user_id, role),
            timeout=3.0,
        )
    except (GatewayClientError, OSError):
        return persisted_pool_meta(org_id)
    if gw_status != status.HTTP_200_OK or not isinstance(body, dict):
        return persisted_pool_meta(org_id)
    accounts = body.get("accounts") or body.get("data") or []
    persisted = persisted_pool_meta(org_id)
    merged = {k: dict(v) for k, v in persisted.items()}
    for a in accounts:
        if not isinstance(a, dict):
            continue
        aid = str(a.get("id") or "").strip()
        if not aid:
            continue
        base = merged.get(aid, {})
        live_label = str(a.get("label") or a.get("name") or "").strip()
        live_provider = str(a.get("provider") or "").strip()
        live_scope = str(a.get("scope") or "").strip().lower()
        live_owner = str(a.get("owner_user_id") or "").strip()
        # Never let an unlabeled live entry overwrite a saved human-readable
        # label with a raw pool id.
        merged[aid] = {
            "label": live_label or str(base.get("label") or "").strip(),
            "provider": live_provider or str(base.get("provider") or "").strip(),
            "scope": live_scope or str(base.get("scope") or "").strip().lower(),
            "owner_user_id": live_owner or str(base.get("owner_user_id") or "").strip(),
        }
    return merged


def _resolve_api_keys(org_id, key_ids):
    unique = {k for k in key_ids if k}
    if not unique:
        return {}
    rows = AgentccAPIKey.no_workspace_objects.filter(
        organization_id=org_id, gateway_key_id__in=unique
    ).values("gateway_key_id", "name", "key_prefix")
    return {
        str(r["gateway_key_id"]): {
            "name": r["name"] or str(r["gateway_key_id"]),
            "key_prefix": r["key_prefix"] or "",
        }
        for r in rows
    }


def _parse_uuid(value):
    try:
        return UUID(str(value).strip())
    except (ValueError, TypeError, AttributeError):
        return None


def _resolve_users(org_id, user_ids):
    """Batch-resolve org-member user UUIDs to ``{email, name}``.

    Strictly scoped to active members of ``org_id`` and matched by UUID only
    (never by email) so caller-controlled ``user_id`` values in request logs
    can never resolve or enumerate users from other tenants.
    """
    unique = {str(u).strip() for u in user_ids if u and str(u).strip()}
    if not unique or not org_id:
        return {}
    uuid_map: dict[UUID, str] = {}
    for raw in unique:
        parsed = _parse_uuid(raw)
        if parsed is not None:
            uuid_map[parsed] = raw
    if not uuid_map:
        return {}
    rows = (
        User.objects.filter(
            id__in=list(uuid_map.keys()),
            organization_memberships__organization_id=org_id,
            organization_memberships__deleted=False,
        )
        .distinct()
        .values("id", "email", "name")
    )
    out = {}
    for r in rows:
        email = r.get("email") or ""
        name = (r.get("name") or "").strip() or email or str(r["id"])
        info = {"email": email, "name": name}
        out[str(r["id"])] = info
        orig = uuid_map.get(r["id"])
        if orig:
            out[orig] = info
    return out


def _build_filtered_queryset(
    *,
    org_id: str,
    caller_user_id: str,
    role: str,
    cutoff,
    scope_key: str,
    filter_account_id: str,
    filter_api_key_id: str,
    filter_user_id: str,
    pool_meta: dict[str, dict[str, Any]],
):
    """Build a SQL-annotated, fully filtered queryset with zero Python row loading."""
    qs = AgentccRequestLog.no_workspace_objects.filter(
        organization_id=org_id, deleted=False
    ).filter(
        Q(started_at__gte=cutoff) | Q(started_at__isnull=True, created_at__gte=cutoff)
    )
    if role not in ("admin", "owner"):
        qs = qs.filter(user_id=caller_user_id)
    if filter_api_key_id:
        qs = qs.filter(api_key_id=filter_api_key_id)

    empty_text = Value("", output_field=TextField())
    cached_tokens_raw = Trim(
        Coalesce(
            KeyTextTransform("cached_tokens", "metadata"),
            empty_text,
            output_field=TextField(),
        ),
        output_field=TextField(),
    )
    qs = qs.annotate(
        _acc_id=Trim(
            Coalesce(
                KeyTextTransform("account_pool_id", "metadata"),
                empty_text,
                output_field=TextField(),
            ),
            output_field=TextField(),
        ),
        _meta_scope=Lower(
            Trim(
                Coalesce(
                    KeyTextTransform("account_pool_scope", "metadata"),
                    empty_text,
                    output_field=TextField(),
                ),
                output_field=TextField(),
            ),
            output_field=TextField(),
        ),
        _meta_label=Trim(
            Coalesce(
                KeyTextTransform("account_pool_label", "metadata"),
                empty_text,
                output_field=TextField(),
            ),
            output_field=TextField(),
        ),
        _eff_user=Trim(
            Coalesce(
                NullIf(
                    Trim(Cast(F("user_id"), output_field=TextField())),
                    empty_text,
                    output_field=TextField(),
                ),
                NullIf(
                    Trim(
                        KeyTextTransform("end_user", "metadata"),
                        output_field=TextField(),
                    ),
                    empty_text,
                    output_field=TextField(),
                ),
                empty_text,
                output_field=TextField(),
            ),
            output_field=TextField(),
        ),
        _eff_api_key=Trim(
            Coalesce(
                Cast(F("api_key_id"), output_field=TextField()),
                empty_text,
                output_field=TextField(),
            ),
            output_field=TextField(),
        ),
        _eff_model=Coalesce(
            NullIf(
                Cast(F("model"), output_field=TextField()),
                empty_text,
                output_field=TextField(),
            ),
            NullIf(
                Cast(F("resolved_model"), output_field=TextField()),
                empty_text,
                output_field=TextField(),
            ),
            empty_text,
            output_field=TextField(),
        ),
        _eff_ts=Coalesce(F("started_at"), F("created_at")),
        _cached_tokens_raw=cached_tokens_raw,
    ).annotate(
        _cached_tokens=Case(
            When(
                _cached_tokens_raw__regex=r"^[0-9]+$",
                then=Cast("_cached_tokens_raw", output_field=BigIntegerField()),
            ),
            default=Value(0),
            output_field=BigIntegerField(),
        ),
        _user_bucket=Coalesce(
            NullIf("_eff_user", empty_text, output_field=TextField()),
            Value("unattributed", output_field=TextField()),
            output_field=TextField(),
        ),
        _key_bucket=Coalesce(
            NullIf("_eff_api_key", empty_text, output_field=TextField()),
            Value("unattributed", output_field=TextField()),
            output_field=TextField(),
        ),
    )

    qs = qs.exclude(_acc_id="")
    personal_pool_ids = [
        aid
        for aid, meta in pool_meta.items()
        if str(meta.get("scope") or "").strip().lower() == "personal"
    ]
    caller_uid = str(caller_user_id or "").strip()
    other_personal_pool_ids = [
        aid
        for aid, meta in pool_meta.items()
        if str(meta.get("scope") or "").strip().lower() == "personal"
        and str(meta.get("owner_user_id") or "").strip() not in ("", caller_uid)
    ]
    own_personal_pool_ids = [
        aid
        for aid, meta in pool_meta.items()
        if str(meta.get("scope") or "").strip().lower() == "personal"
        and caller_uid
        and str(meta.get("owner_user_id") or "").strip() == caller_uid
    ]
    is_personal_q = Q(_meta_scope="personal")
    if personal_pool_ids:
        is_personal_q |= Q(_meta_scope="", _acc_id__in=personal_pool_ids)

    if role in ("admin", "owner"):
        # Personal-scope Connected Accounts remain private to their owner: org
        # admins and owners see workspace-scope usage plus only their own
        # personal-account usage, never other users' personal-account rows.
        if caller_uid:
            own_personal_q = Q(user_id=caller_uid) | Q(_eff_user=caller_uid)
            if own_personal_pool_ids:
                own_personal_q |= Q(_eff_user="", _acc_id__in=own_personal_pool_ids)
            if other_personal_pool_ids:
                own_personal_q &= ~Q(_acc_id__in=other_personal_pool_ids)
            qs = qs.filter(~is_personal_q | (is_personal_q & own_personal_q))
        else:
            qs = qs.filter(~is_personal_q)
    elif other_personal_pool_ids:
        qs = qs.exclude(_acc_id__in=other_personal_pool_ids)

    if filter_account_id:
        qs = qs.filter(_acc_id=filter_account_id)
    if scope_key != "all":
        if scope_key == "personal":
            qs = qs.filter(is_personal_q)
        else:
            # The gateway records a shared account's requests as "workspace_pool".
            scope_q = Q(_meta_scope__in=("workspace", "workspace_pool"))
            if personal_pool_ids:
                scope_q |= Q(_meta_scope="") & ~Q(_acc_id__in=personal_pool_ids)
            else:
                scope_q |= Q(_meta_scope="")
            qs = qs.filter(scope_q)
    if filter_user_id:
        qs = qs.filter(_eff_user=filter_user_id)
    return qs


class AccountPoolsAnalyticsView(APIView):
    """GET /agentcc/account-pools/analytics[/]"""

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=AccountPoolsAnalyticsQuerySerializer,
        responses={200: AccountPoolsAnalyticsResponseSerializer},
    )
    def get(self, request):
        caller, err = _verified_caller_context(request)
        if err is not None:
            return err
        org_id, caller_user_id, role = caller
        params = request.query_params

        range_key = (params.get("range") or "7d").strip().lower()
        scope_key = (params.get("scope") or "all").strip().lower()
        if range_key not in _RANGE_DELTAS:
            return _pool_error(
                status.HTTP_400_BAD_REQUEST,
                "invalid_request",
                "range must be one of 24h, 7d, 30d, 90d.",
            )
        if scope_key not in _VALID_SCOPES:
            return _pool_error(
                status.HTTP_400_BAD_REQUEST,
                "invalid_request",
                "scope must be one of all, personal, workspace.",
            )

        cutoff = timezone.now() - _RANGE_DELTAS[range_key]
        filter_account_id = (params.get("account_pool_id") or "").strip()
        filter_api_key_id = (params.get("api_key_id") or "").strip()
        filter_user_id = (params.get("user_id") or "").strip()

        pool_meta = _fetch_pool_meta(org_id, caller_user_id, role)
        qs = _build_filtered_queryset(
            org_id=org_id,
            caller_user_id=caller_user_id,
            role=role,
            cutoff=cutoff,
            scope_key=scope_key,
            filter_account_id=filter_account_id,
            filter_api_key_id=filter_api_key_id,
            filter_user_id=filter_user_id,
            pool_meta=pool_meta,
        )

        empty_text = Value("", output_field=TextField())

        # 1. Summary KPIs computed in SQL (exact distinct counts + SQL avg latency).
        summary_agg = qs.aggregate(
            total_requests=Count("id"),
            total_tokens=Coalesce(Sum("total_tokens"), Value(0)),
            cached_tokens=Coalesce(Sum("_cached_tokens"), Value(0)),
            total_cost_usd=Coalesce(Sum("cost"), Value(0.0), output_field=FloatField()),
            error_count=Count("id", filter=_ERROR_Q),
            avg_latency_ms=Avg("latency_ms"),
            unique_users=Count(
                NullIf("_eff_user", empty_text, output_field=TextField()),
                distinct=True,
            ),
            unique_api_keys=Count(
                NullIf("_eff_api_key", empty_text, output_field=TextField()),
                distinct=True,
            ),
        )
        total_req = int(summary_agg.get("total_requests") or 0)
        tot_tokens = int(summary_agg.get("total_tokens") or 0)
        tot_cached = int(summary_agg.get("cached_tokens") or 0)
        tot_cost = float(summary_agg.get("total_cost_usd") or 0.0)
        tot_errors = int(summary_agg.get("error_count") or 0)
        avg_lat_raw = summary_agg.get("avg_latency_ms")
        avg_latency = (
            round(float(avg_lat_raw), 1)
            if total_req and avg_lat_raw is not None
            else 0.0
        )
        uniq_users = int(summary_agg.get("unique_users") or 0)
        uniq_keys = int(summary_agg.get("unique_api_keys") or 0)

        # 2. Per-account rollup + SQL top-model lookup (bounded buckets).
        acc_rows = list(
            qs.values("_acc_id")
            .annotate(
                requests=Count("id"),
                tokens=Coalesce(Sum("total_tokens"), Value(0)),
                cost_usd=Coalesce(Sum("cost"), Value(0.0), output_field=FloatField()),
                errors=Count("id", filter=_ERROR_Q),
                sample_provider=Max(NullIf("provider", Value(""))),
                sample_label=Max(
                    NullIf("_meta_label", empty_text, output_field=TextField())
                ),
                sample_scope=Max(
                    NullIf("_meta_scope", empty_text, output_field=TextField())
                ),
            )
            .order_by("-requests", "_acc_id")[:MAX_GROUP_BUCKETS]
        )
        acc_ids = [r["_acc_id"] for r in acc_rows]
        top_models: dict[str, str] = {}
        if acc_ids:
            model_rows = (
                qs.filter(_acc_id__in=acc_ids)
                .exclude(_eff_model="")
                .values("_acc_id", "_eff_model")
                .annotate(model_requests=Count("id"))
                .order_by("_acc_id", "-model_requests", "_eff_model")[
                    :MAX_MODEL_BREAKDOWN_ROWS
                ]
            )
            for mr in model_rows:
                top_models.setdefault(mr["_acc_id"], mr["_eff_model"])

        by_account = []
        for row in acc_rows:
            aid = row["_acc_id"]
            acc_meta = pool_meta.get(aid, {})
            req_count = int(row["requests"] or 0)
            err_count = int(row["errors"] or 0)
            by_account.append(
                {
                    "account_pool_id": aid,
                    "label": acc_meta.get("label")
                    or row.get("sample_label")
                    or "Connected account",
                    "provider": str(
                        row.get("sample_provider") or acc_meta.get("provider") or ""
                    ),
                    "scope": (
                        row.get("sample_scope") or acc_meta.get("scope") or "workspace"
                    ),
                    "requests": req_count,
                    "tokens": int(row["tokens"] or 0),
                    "cost_usd": round(float(row["cost_usd"] or 0.0), 6),
                    "error_rate_pct": _pct(err_count, req_count),
                    "top_model": top_models.get(aid, ""),
                }
            )

        # 3. Per-user rollup in SQL (distinct account count per user).
        user_rows = list(
            qs.values("_user_bucket")
            .annotate(
                requests=Count("id"),
                tokens=Coalesce(Sum("total_tokens"), Value(0)),
                cost_usd=Coalesce(Sum("cost"), Value(0.0), output_field=FloatField()),
                errors=Count("id", filter=_ERROR_Q),
                account_count=Count("_acc_id", distinct=True),
            )
            .order_by("-requests", "_user_bucket")[:MAX_GROUP_BUCKETS]
        )

        # 4. Per-API-key rollup in SQL (distinct account count per key).
        key_rows = list(
            qs.values("_key_bucket")
            .annotate(
                requests=Count("id"),
                tokens=Coalesce(Sum("total_tokens"), Value(0)),
                cost_usd=Coalesce(Sum("cost"), Value(0.0), output_field=FloatField()),
                errors=Count("id", filter=_ERROR_Q),
                account_count=Count("_acc_id", distinct=True),
            )
            .order_by("-requests", "_key_bucket")[:MAX_GROUP_BUCKETS]
        )

        # 5. Recent logs strictly capped at MAX_RECENT_LOGS (50) in SQL.
        recent_rows = list(
            qs.order_by(F("_eff_ts").desc(nulls_last=True), "-id").values(
                "id",
                "_eff_ts",
                "_acc_id",
                "_meta_label",
                "provider",
                "_eff_model",
                "_eff_user",
                "_eff_api_key",
                "status_code",
                "total_tokens",
                "cost",
                "latency_ms",
            )[:MAX_RECENT_LOGS]
        )

        resolved_users = _resolve_users(
            org_id,
            [
                r["_user_bucket"]
                for r in user_rows
                if r["_user_bucket"] != "unattributed"
            ],
        )
        resolved_keys = _resolve_api_keys(
            org_id,
            [r["_key_bucket"] for r in key_rows if r["_key_bucket"] != "unattributed"],
        )

        by_user = [
            {
                "user_id": r["_user_bucket"],
                "email": resolved_users.get(r["_user_bucket"], {}).get("email", ""),
                "name": (
                    "Unattributed"
                    if r["_user_bucket"] == "unattributed"
                    else (
                        resolved_users.get(r["_user_bucket"], {}).get("name")
                        or resolved_users.get(r["_user_bucket"], {}).get("email")
                        or "Workspace member"
                    )
                ),
                "requests": int(r["requests"] or 0),
                "tokens": int(r["tokens"] or 0),
                "cost_usd": round(float(r["cost_usd"] or 0.0), 6),
                "error_rate_pct": _pct(int(r["errors"] or 0), int(r["requests"] or 0)),
                "account_count": int(r["account_count"] or 0),
            }
            for r in user_rows
        ]

        by_api_key = [
            {
                "api_key_id": r["_key_bucket"],
                "name": (
                    "Unattributed"
                    if r["_key_bucket"] == "unattributed"
                    else (
                        resolved_keys.get(r["_key_bucket"], {}).get("name")
                        or resolved_keys.get(r["_key_bucket"], {}).get("key_prefix")
                        or "API key"
                    )
                ),
                "key_prefix": resolved_keys.get(r["_key_bucket"], {}).get(
                    "key_prefix", ""
                ),
                "requests": int(r["requests"] or 0),
                "tokens": int(r["tokens"] or 0),
                "cost_usd": round(float(r["cost_usd"] or 0.0), 6),
                "error_rate_pct": _pct(int(r["errors"] or 0), int(r["requests"] or 0)),
                "account_count": int(r["account_count"] or 0),
            }
            for r in key_rows
        ]

        recent_logs = []
        for r in recent_rows:
            aid = r["_acc_id"]
            acc_meta = pool_meta.get(aid, {})
            recent_logs.append(
                {
                    "id": str(r["id"]),
                    "timestamp": _iso_utc(r.get("_eff_ts")),
                    "account_pool_id": aid,
                    "account_label": acc_meta.get("label")
                    or r.get("_meta_label")
                    or "Connected account",
                    "provider": str(
                        r.get("provider") or acc_meta.get("provider") or ""
                    ),
                    "model": str(r.get("_eff_model") or ""),
                    "user_id": str(r.get("_eff_user") or ""),
                    "api_key_id": str(r.get("_eff_api_key") or ""),
                    "status_code": int(r.get("status_code") or 0),
                    "total_tokens": int(r.get("total_tokens") or 0),
                    "cost_usd": round(float(r.get("cost") or 0.0), 6),
                    "latency_ms": int(r.get("latency_ms") or 0),
                }
            )

        return Response(
            {
                "range": range_key,
                "scope": scope_key,
                "summary": {
                    "total_requests": total_req,
                    "total_tokens": tot_tokens,
                    "cached_tokens": tot_cached,
                    "total_cost_usd": round(tot_cost, 6),
                    "error_count": tot_errors,
                    "error_rate_pct": _pct(tot_errors, total_req),
                    "avg_latency_ms": avg_latency,
                    "unique_users": uniq_users,
                    "unique_api_keys": uniq_keys,
                },
                "by_account": by_account,
                "by_user": by_user,
                "by_api_key": by_api_key,
                "recent_logs": recent_logs,
            }
        )
