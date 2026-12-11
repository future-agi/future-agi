"""Connected Accounts Usage & Attribution Analytics (`GET /agentcc/account-pools/analytics`)."""

from collections import Counter, defaultdict
from datetime import UTC, timedelta
from typing import Any
from uuid import UUID

from django.db.models import Q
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


def _iso_utc(dt):
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _pct(num, den):
    return round((num / den) * 100.0, 2) if den else 0.0


def _top_key(counter):
    return min(counter.items(), key=lambda kv: (-kv[1], kv[0]))[0] if counter else ""


def _fetch_pool_meta(org_id, user_id, role):
    try:
        gw_status, body = gateway_client.get_gateway_client().account_pools_request(
            "GET",
            "/-/account-pools",
            headers=_proxy_headers(org_id, user_id, role),
            timeout=3.0,
        )
    except (GatewayClientError, OSError):
        return {}
    if gw_status != status.HTTP_200_OK or not isinstance(body, dict):
        return {}
    accounts = body.get("accounts") or body.get("data") or []
    return {
        str(a.get("id")).strip(): {
            "label": str(a.get("label") or a.get("name") or a.get("id")),
            "provider": str(a.get("provider") or ""),
            "scope": str(a.get("scope") or "").lower(),
        }
        for a in accounts
        if isinstance(a, dict) and str(a.get("id") or "").strip()
    }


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

        qs = AgentccRequestLog.no_workspace_objects.filter(
            organization_id=org_id, deleted=False
        ).filter(
            Q(started_at__gte=cutoff)
            | Q(started_at__isnull=True, created_at__gte=cutoff)
        )
        if role not in ("admin", "owner"):
            qs = qs.filter(user_id=caller_user_id)
        if filter_api_key_id:
            qs = qs.filter(api_key_id=filter_api_key_id)

        raw_rows = list(
            qs.values(
                "id",
                "started_at",
                "created_at",
                "provider",
                "model",
                "resolved_model",
                "api_key_id",
                "user_id",
                "status_code",
                "is_error",
                "total_tokens",
                "cost",
                "latency_ms",
                "metadata",
            )
        )
        pool_meta = _fetch_pool_meta(org_id, caller_user_id, role)

        matched: list[dict[str, Any]] = []
        for row in raw_rows:
            meta = row.get("metadata")
            if not isinstance(meta, dict):
                continue
            acc_id = str(meta.get("account_pool_id") or "").strip()
            if not acc_id or (filter_account_id and acc_id != filter_account_id):
                continue
            acc_meta = pool_meta.get(acc_id, {})
            acc_scope = (
                str(meta.get("account_pool_scope") or "").strip().lower()
                or acc_meta.get("scope")
                or "workspace"
            )
            if scope_key != "all" and acc_scope != scope_key:
                continue
            eff_user = str(row.get("user_id") or meta.get("end_user") or "").strip()
            if filter_user_id and eff_user != filter_user_id:
                continue
            status_code = int(row.get("status_code") or 0)
            matched.append(
                {
                    "id": str(row["id"]),
                    "ts": row.get("started_at") or row.get("created_at"),
                    "account_pool_id": acc_id,
                    "label": acc_meta.get("label")
                    or str(meta.get("account_pool_label") or "").strip()
                    or acc_id,
                    "scope": acc_scope,
                    "provider": str(
                        row.get("provider") or acc_meta.get("provider") or ""
                    ),
                    "model": str(row.get("model") or row.get("resolved_model") or ""),
                    "api_key_id": str(row.get("api_key_id") or "").strip(),
                    "user_id": eff_user,
                    "status_code": status_code,
                    "is_error": bool(row.get("is_error")) or status_code >= 400,
                    "total_tokens": int(row.get("total_tokens") or 0),
                    "cached_tokens": int(meta.get("cached_tokens") or 0),
                    "cost_usd": float(row.get("cost") or 0.0),
                    "latency_ms": int(row.get("latency_ms") or 0),
                }
            )

        resolved_keys = _resolve_api_keys(org_id, [r["api_key_id"] for r in matched])
        resolved_users = _resolve_users(org_id, [r["user_id"] for r in matched])

        by_acc: defaultdict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "label": "",
                "provider": "",
                "scope": "workspace",
                "requests": 0,
                "tokens": 0,
                "cost_usd": 0.0,
                "errors": 0,
                "latency_sum": 0,
                "models": Counter(),
            }
        )
        by_user: defaultdict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "requests": 0,
                "tokens": 0,
                "cost_usd": 0.0,
                "errors": 0,
                "accounts": set(),
                "models": Counter(),
            }
        )
        by_key: defaultdict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "requests": 0,
                "tokens": 0,
                "cost_usd": 0.0,
                "errors": 0,
                "accounts": set(),
                "models": Counter(),
            }
        )
        tot_tokens = tot_cached = tot_errors = tot_latency = 0
        tot_cost = 0.0
        uniq_users, uniq_keys = set(), set()

        for r in matched:
            tot_tokens += r["total_tokens"]
            tot_cached += r["cached_tokens"]
            tot_cost += r["cost_usd"]
            tot_latency += r["latency_ms"]
            tot_errors += int(r["is_error"])
            if r["user_id"]:
                uniq_users.add(r["user_id"])
            if r["api_key_id"]:
                uniq_keys.add(r["api_key_id"])

            ab = by_acc[r["account_pool_id"]]
            ab.update(
                {"label": r["label"], "provider": r["provider"], "scope": r["scope"]}
            )
            ab["requests"] += 1
            ab["tokens"] += r["total_tokens"]
            ab["cost_usd"] += r["cost_usd"]
            ab["latency_sum"] += r["latency_ms"]
            ab["errors"] += int(r["is_error"])
            if r["model"]:
                ab["models"][r["model"]] += 1

            for bucket in (
                by_user[r["user_id"] or "unattributed"],
                by_key[r["api_key_id"] or "unattributed"],
            ):
                bucket["requests"] += 1
                bucket["tokens"] += r["total_tokens"]
                bucket["cost_usd"] += r["cost_usd"]
                bucket["errors"] += int(r["is_error"])
                bucket["accounts"].add(r["account_pool_id"])
                if r["model"]:
                    bucket["models"][r["model"]] += 1

        matched.sort(key=lambda r: r["ts"] or timezone.now(), reverse=True)
        total_req = len(matched)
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
                    "avg_latency_ms": round(tot_latency / total_req, 1)
                    if total_req
                    else 0.0,
                    "unique_users": len(uniq_users),
                    "unique_api_keys": len(uniq_keys),
                },
                "by_account": [
                    {
                        "account_pool_id": aid,
                        "label": b["label"],
                        "provider": b["provider"],
                        "scope": b["scope"],
                        "requests": b["requests"],
                        "tokens": b["tokens"],
                        "cost_usd": round(b["cost_usd"], 6),
                        "error_rate_pct": _pct(b["errors"], b["requests"]),
                        "top_model": _top_key(b["models"]),
                    }
                    for aid, b in sorted(
                        by_acc.items(), key=lambda kv: (-kv[1]["requests"], kv[0])
                    )
                ],
                "by_user": [
                    {
                        "user_id": uid,
                        "email": resolved_users.get(uid, {}).get("email", ""),
                        "name": resolved_users.get(uid, {}).get("name", uid),
                        "requests": b["requests"],
                        "tokens": b["tokens"],
                        "cost_usd": round(b["cost_usd"], 6),
                        "error_rate_pct": _pct(b["errors"], b["requests"]),
                        "account_count": len(b["accounts"]),
                    }
                    for uid, b in sorted(
                        by_user.items(), key=lambda kv: (-kv[1]["requests"], kv[0])
                    )
                ],
                "by_api_key": [
                    {
                        "api_key_id": kid,
                        "name": resolved_keys.get(kid, {}).get("name", kid),
                        "key_prefix": resolved_keys.get(kid, {}).get("key_prefix", ""),
                        "requests": b["requests"],
                        "tokens": b["tokens"],
                        "cost_usd": round(b["cost_usd"], 6),
                        "error_rate_pct": _pct(b["errors"], b["requests"]),
                        "account_count": len(b["accounts"]),
                    }
                    for kid, b in sorted(
                        by_key.items(), key=lambda kv: (-kv[1]["requests"], kv[0])
                    )
                ],
                "recent_logs": [
                    {
                        "id": r["id"],
                        "timestamp": _iso_utc(r["ts"]),
                        "account_pool_id": r["account_pool_id"],
                        "account_label": r["label"],
                        "provider": r["provider"],
                        "model": r["model"],
                        "user_id": r["user_id"],
                        "api_key_id": r["api_key_id"],
                        "status_code": r["status_code"],
                        "total_tokens": r["total_tokens"],
                        "cost_usd": round(r["cost_usd"], 6),
                        "latency_ms": r["latency_ms"],
                    }
                    for r in matched[:50]
                ],
            }
        )
