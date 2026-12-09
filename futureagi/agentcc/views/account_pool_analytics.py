"""Connected Accounts Usage & Attribution Analytics (`GET /agentcc/account-pools/analytics`).

Aggregates real `AgentccRequestLog` rows scoped strictly to the caller's
organization and requested time window, attributing usage by connected account
(`account_pool_id`), user (`user_id` / `end_user`), and API key (`api_key_id`).
"""

from collections import Counter, defaultdict

import structlog
from django.db.models import Q
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from agentcc.models import AgentccRequestLog
from agentcc.services import gateway_client
from agentcc.services.attribution_enrichment import (
    api_key_info_for,
    format_iso_utc,
    parse_analytics_window,
    resolve_api_keys,
    resolve_users,
    user_info_for,
)
from agentcc.views.account_pools import (
    _pool_error,
    _proxy_headers,
    _verified_caller_context,
)

logger = structlog.get_logger(__name__)

_RECENT_LOGS_LIMIT = 50
_POOL_META_TIMEOUT = 3.0


def _fetch_account_pool_metadata(org_id, user_id, role):
    """Best-effort enrichment of account pool labels/providers/scopes from Go Gateway.

    Never fails the analytics endpoint if the gateway is unreachable (e.g. in
    unit tests or during a transient gateway restart).
    """
    try:
        client = gateway_client.get_gateway_client()
        gw_status, body = client.account_pools_request(
            "GET",
            "/-/account-pools",
            headers=_proxy_headers(org_id, user_id, role),
            timeout=_POOL_META_TIMEOUT,
        )
    except Exception:
        return {}

    if gw_status != status.HTTP_200_OK or not isinstance(body, dict):
        return {}

    accounts = body.get("accounts")
    if not isinstance(accounts, list):
        accounts = body.get("data")
    if not isinstance(accounts, list):
        return {}

    meta_by_id = {}
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        acc_id = str(acc.get("id") or "").strip()
        if not acc_id:
            continue
        meta_by_id[acc_id] = {
            "label": str(acc.get("label") or acc.get("name") or acc_id),
            "provider": str(acc.get("provider") or ""),
            "scope": str(acc.get("scope") or "").lower(),
        }
    return meta_by_id


def _top_key(counter):
    if not counter:
        return ""
    # Deterministic tie-breaker: highest count, then lexicographically smallest key.
    return min(counter.items(), key=lambda kv: (-kv[1], kv[0]))[0]


def _pct(numerator, denominator):
    if not denominator:
        return 0.0
    return round((numerator / denominator) * 100.0, 2)


def _max_ts(current, candidate):
    if candidate is None:
        return current
    if current is None or candidate > current:
        return candidate
    return current


class AccountPoolsAnalyticsView(APIView):
    """GET /agentcc/account-pools/analytics[/]"""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        caller, err_resp = _verified_caller_context(request)
        if err_resp is not None:
            return err_resp
        org_id, caller_user_id, role = caller

        params = request.query_params
        range_key, scope_key, cutoff, err_msg = parse_analytics_window(params)
        if err_msg is not None:
            return _pool_error(
                status.HTTP_400_BAD_REQUEST,
                "invalid_request",
                err_msg,
            )

        filter_account_pool_id = (params.get("account_pool_id") or "").strip()
        filter_api_key_id = (params.get("api_key_id") or "").strip()
        filter_user_id = (params.get("user_id") or "").strip()

        qs = AgentccRequestLog.no_workspace_objects.filter(
            organization_id=org_id,
            deleted=False,
        ).filter(
            Q(started_at__gte=cutoff) | Q(started_at__isnull=True, created_at__gte=cutoff)
        )
        # Non-admin members may only see their own attributed usage, never
        # org-wide user emails, API-key names, or spend of other members.
        if role not in ("admin", "owner"):
            qs = qs.filter(Q(user_id=caller_user_id) | Q(end_user=caller_user_id))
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
                "end_user",
                "status_code",
                "is_error",
                "total_tokens",
                "cached_tokens",
                "cost",
                "latency_ms",
                "metadata",
            )
        )

        pool_meta = _fetch_account_pool_metadata(org_id, caller_user_id, role)

        matched = []
        for row in raw_rows:
            meta = row.get("metadata")
            if not isinstance(meta, dict):
                continue
            acc_id = str(meta.get("account_pool_id") or "").strip()
            if not acc_id:
                continue

            if filter_account_pool_id and acc_id != filter_account_pool_id:
                continue

            acc_meta = pool_meta.get(acc_id, {})
            acc_scope = (
                str(meta.get("account_pool_scope") or "").strip().lower()
                or acc_meta.get("scope")
                or "workspace"
            )
            if scope_key != "all" and acc_scope != scope_key:
                continue

            eff_user_id = str(row.get("user_id") or row.get("end_user") or "").strip()
            if filter_user_id and eff_user_id != filter_user_id:
                continue

            eff_ts = row.get("started_at") or row.get("created_at")
            status_code = int(row.get("status_code") or 0)
            is_err = bool(row.get("is_error")) or status_code >= 400
            total_tokens = int(row.get("total_tokens") or 0)
            cached_tokens = int(row.get("cached_tokens") or 0)
            cost_usd = float(row.get("cost") or 0.0)
            latency_ms = int(row.get("latency_ms") or 0)
            model_name = str(row.get("model") or row.get("resolved_model") or "")
            provider_name = str(row.get("provider") or acc_meta.get("provider") or "")
            api_key_id = str(row.get("api_key_id") or "").strip()
            label = (
                acc_meta.get("label")
                or str(meta.get("account_pool_label") or "").strip()
                or acc_id
            )

            matched.append(
                {
                    "id": str(row["id"]),
                    "ts": eff_ts,
                    "account_pool_id": acc_id,
                    "label": label,
                    "account_pool_scope": acc_scope,
                    "provider": provider_name,
                    "model": model_name,
                    "api_key_id": api_key_id,
                    "user_id": eff_user_id,
                    "status_code": status_code,
                    "is_error": is_err,
                    "total_tokens": total_tokens,
                    "cached_tokens": cached_tokens,
                    "cost_usd": cost_usd,
                    "latency_ms": latency_ms,
                }
            )

        resolved_keys = resolve_api_keys(
            org_id, [r["api_key_id"] for r in matched if r["api_key_id"]]
        )
        resolved_users = resolve_users(
            org_id, [r["user_id"] for r in matched if r["user_id"]]
        )

        # Summary & group accumulators
        total_requests = len(matched)
        total_tokens_sum = 0
        cached_tokens_sum = 0
        total_cost_sum = 0.0
        error_count = 0
        latency_sum = 0
        summary_users = set()
        summary_keys = set()

        acc_buckets = defaultdict(
            lambda: {
                "label": "",
                "provider": "",
                "scope": "workspace",
                "requests": 0,
                "tokens": 0,
                "cached_tokens": 0,
                "cost_usd": 0.0,
                "errors": 0,
                "latency_sum": 0,
                "users": set(),
                "api_keys": set(),
                "last_used_at": None,
            }
        )
        user_buckets = defaultdict(
            lambda: {
                "requests": 0,
                "tokens": 0,
                "cached_tokens": 0,
                "cost_usd": 0.0,
                "errors": 0,
                "accounts": Counter(),
                "models": Counter(),
                "last_used_at": None,
            }
        )
        key_buckets = defaultdict(
            lambda: {
                "requests": 0,
                "tokens": 0,
                "cached_tokens": 0,
                "cost_usd": 0.0,
                "errors": 0,
                "accounts": Counter(),
                "models": Counter(),
                "last_used_at": None,
            }
        )

        for r in matched:
            total_tokens_sum += r["total_tokens"]
            cached_tokens_sum += r["cached_tokens"]
            total_cost_sum += r["cost_usd"]
            latency_sum += r["latency_ms"]
            if r["is_error"]:
                error_count += 1
            if r["user_id"]:
                summary_users.add(r["user_id"])
            if r["api_key_id"]:
                summary_keys.add(r["api_key_id"])

            ab = acc_buckets[r["account_pool_id"]]
            ab["label"] = r["label"]
            if not ab["provider"] and r["provider"]:
                ab["provider"] = r["provider"]
            ab["scope"] = r["account_pool_scope"]
            ab["requests"] += 1
            ab["tokens"] += r["total_tokens"]
            ab["cached_tokens"] += r["cached_tokens"]
            ab["cost_usd"] += r["cost_usd"]
            if r["is_error"]:
                ab["errors"] += 1
            ab["latency_sum"] += r["latency_ms"]
            if r["user_id"]:
                ab["users"].add(r["user_id"])
            if r["api_key_id"]:
                ab["api_keys"].add(r["api_key_id"])
            ab["last_used_at"] = _max_ts(ab["last_used_at"], r["ts"])

            if r["user_id"]:
                ub = user_buckets[r["user_id"]]
                ub["requests"] += 1
                ub["tokens"] += r["total_tokens"]
                ub["cached_tokens"] += r["cached_tokens"]
                ub["cost_usd"] += r["cost_usd"]
                if r["is_error"]:
                    ub["errors"] += 1
                ub["accounts"][r["account_pool_id"]] += 1
                if r["model"]:
                    ub["models"][r["model"]] += 1
                ub["last_used_at"] = _max_ts(ub["last_used_at"], r["ts"])

            if r["api_key_id"]:
                kb = key_buckets[r["api_key_id"]]
                kb["requests"] += 1
                kb["tokens"] += r["total_tokens"]
                kb["cached_tokens"] += r["cached_tokens"]
                kb["cost_usd"] += r["cost_usd"]
                if r["is_error"]:
                    kb["errors"] += 1
                kb["accounts"][r["account_pool_id"]] += 1
                if r["model"]:
                    kb["models"][r["model"]] += 1
                kb["last_used_at"] = _max_ts(kb["last_used_at"], r["ts"])

        by_account = [
            {
                "account_pool_id": acc_id,
                "label": b["label"],
                "provider": b["provider"],
                "scope": b["scope"],
                "requests": b["requests"],
                "tokens": b["tokens"],
                "cached_tokens": b["cached_tokens"],
                "cache_hit_rate": _pct(b["cached_tokens"], b["tokens"]),
                "cost_usd": round(b["cost_usd"], 6),
                "errors": b["errors"],
                "error_rate": _pct(b["errors"], b["requests"]),
                "avg_latency_ms": round(b["latency_sum"] / b["requests"], 2)
                if b["requests"]
                else 0.0,
                "unique_users": len(b["users"]),
                "unique_api_keys": len(b["api_keys"]),
                "last_used_at": format_iso_utc(b["last_used_at"]),
            }
            for acc_id, b in sorted(
                acc_buckets.items(),
                key=lambda kv: (-kv[1]["requests"], -kv[1]["tokens"], kv[0]),
            )
        ]

        by_user = []
        for uid, b in sorted(
            user_buckets.items(),
            key=lambda kv: (-kv[1]["requests"], -kv[1]["cost_usd"], kv[0]),
        ):
            uinfo = user_info_for(resolved_users, uid)
            by_user.append(
                {
                    "user_id": uid,
                    "email": uinfo["email"],
                    "display_name": uinfo["display_name"],
                    "requests": b["requests"],
                    "tokens": b["tokens"],
                    "cached_tokens": b["cached_tokens"],
                    "cost_usd": round(b["cost_usd"], 6),
                    "errors": b["errors"],
                    "top_account": _top_key(b["accounts"]),
                    "top_model": _top_key(b["models"]),
                    "last_used_at": format_iso_utc(b["last_used_at"]),
                }
            )

        by_api_key = []
        for kid, b in sorted(
            key_buckets.items(),
            key=lambda kv: (-kv[1]["requests"], -kv[1]["cost_usd"], kv[0]),
        ):
            kinfo = api_key_info_for(resolved_keys, kid)
            by_api_key.append(
                {
                    "api_key_id": kid,
                    "key_name": kinfo["key_name"],
                    "key_prefix": kinfo["key_prefix"],
                    "requests": b["requests"],
                    "tokens": b["tokens"],
                    "cached_tokens": b["cached_tokens"],
                    "cost_usd": round(b["cost_usd"], 6),
                    "errors": b["errors"],
                    "top_account": _top_key(b["accounts"]),
                    "top_model": _top_key(b["models"]),
                    "last_used_at": format_iso_utc(b["last_used_at"]),
                }
            )

        # Sort matched logs descending by timestamp for recent_logs
        matched.sort(
            key=lambda r: (r["ts"] is not None, r["ts"] or ""),
            reverse=True,
        )
        recent_logs = []
        for r in matched[:_RECENT_LOGS_LIMIT]:
            kinfo = api_key_info_for(resolved_keys, r["api_key_id"])
            uinfo = user_info_for(resolved_users, r["user_id"])
            recent_logs.append(
                {
                    "id": r["id"],
                    "created_at": format_iso_utc(r["ts"]),
                    "account_pool_id": r["account_pool_id"],
                    "account_pool_scope": r["account_pool_scope"],
                    "provider": r["provider"],
                    "model": r["model"],
                    "api_key_id": r["api_key_id"],
                    "api_key_name": kinfo["key_name"],
                    "user_id": r["user_id"],
                    "user_email": uinfo["email"],
                    "status_code": r["status_code"],
                    "total_tokens": r["total_tokens"],
                    "cached_tokens": r["cached_tokens"],
                    "cost_usd": round(r["cost_usd"], 6),
                    "latency_ms": r["latency_ms"],
                }
            )

        payload = {
            "source": "live",
            "range": range_key,
            "scope": scope_key,
            "summary": {
                "total_requests": total_requests,
                "total_tokens": total_tokens_sum,
                "cached_tokens": cached_tokens_sum,
                "cache_hit_rate": _pct(cached_tokens_sum, total_tokens_sum),
                "total_cost_usd": round(total_cost_sum, 6),
                "error_count": error_count,
                "error_rate": _pct(error_count, total_requests),
                "avg_latency_ms": round(latency_sum / total_requests, 2)
                if total_requests
                else 0.0,
                "unique_users": len(summary_users),
                "unique_api_keys": len(summary_keys),
                "active_accounts": len(acc_buckets),
            },
            "by_account": by_account,
            "by_user": by_user,
            "by_api_key": by_api_key,
            "recent_logs": recent_logs,
        }
        resp = Response(payload, status=status.HTTP_200_OK)
        resp["Cache-Control"] = "no-store"
        return resp
