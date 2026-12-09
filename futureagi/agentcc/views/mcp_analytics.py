"""Live MCP Connectors Usage & Attribution Analytics.

Serves both:
- `GET /agentcc/mcp/analytics/` (and without trailing slash)
- `GET /agentcc/gateways/<gateway_id>/mcp-analytics/` (and without trailing slash)

Queries real `AgentccToolCall` rows scoped strictly to the caller's
organization and time window, enriching `api_key_id` and `user_id` in batches.
"""

import statistics
from collections import Counter, defaultdict
from datetime import UTC, datetime

from django.db.models import Q
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.utils import get_user_organization
from agentcc.models import AgentccMCPCredential, AgentccToolCall
from agentcc.permissions import may_change_gateway
from agentcc.services.attribution_enrichment import (
    api_key_info_for,
    format_iso_utc,
    parse_analytics_window,
    resolve_api_keys,
    resolve_users,
    user_info_for,
)

_RECENT_CALLS_LIMIT = 50
_GUARDRAIL_DENIED_BY = frozenset({"guardrail", "policy", "dlp"})
_GUARDRAIL_ERROR_CODES = frozenset({"guardrail_blocked", "policy_denied", "tool_denied"})
_GUARDRAIL_BLOCK_ACTIONS = frozenset({"block", "deny", "blocked", "denied"})
_ERROR_OUTCOMES = frozenset({"error", "is_error", "timeout", "cancelled"})


def _error_response(http_status, code, message):
    resp = Response(
        {"error": {"code": code, "message": message}},
        status=http_status,
    )
    resp["Cache-Control"] = "no-store"
    return resp


def _resolve_verified_org(request):
    """Verify authentication, org/workspace context, and org membership.

    Returns ``(org, None)`` on success or ``(None, Response)`` on refusal.
    """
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


def _connector_display_name(server_id):
    cleaned = (server_id or "").strip()
    if not cleaned:
        return "Unknown"
    return cleaned.replace("_", " ").replace("-", " ").title()


def _call_timestamp(row):
    started_at = row.get("started_at")
    if started_at is not None:
        return started_at
    ts_ms = row.get("ts_ms")
    if ts_ms:
        return datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
    return None


def _call_scope(row, cred_scopes):
    evidence = row.get("evidence")
    if isinstance(evidence, dict):
        ev_scope = str(evidence.get("scope") or evidence.get("credential_scope") or "").strip().lower()
        if ev_scope in ("personal", "workspace"):
            return ev_scope
        if ev_scope in ("user", "end_user"):
            return "personal"
        if ev_scope == "shared":
            return "workspace"

    cred_src = str(row.get("credential_source") or "").strip().lower()
    if cred_src in ("personal", "user", "end_user"):
        return "personal"
    if cred_src in ("workspace", "shared"):
        return "workspace"

    server_id = str(row.get("server_id") or "").strip()
    if server_id and server_id in cred_scopes:
        return "personal" if cred_scopes[server_id] in ("user", "end_user") else "workspace"

    return "workspace"


def _classify_call(row):
    """Return ``(is_success, is_guardrail_block, is_error_call, status_str, decision_str)``."""
    outcome = str(row.get("outcome") or "").strip().lower()
    denied_by = str(row.get("denied_by") or "").strip().lower()
    error_code = str(row.get("error_code") or "").strip().lower()
    guardrail = row.get("guardrail")

    guardrail_flagged = False
    if isinstance(guardrail, dict):
        action = str(guardrail.get("action") or "").strip().lower()
        if action in _GUARDRAIL_BLOCK_ACTIONS or bool(guardrail.get("blocked")):
            guardrail_flagged = True
        elif outcome == "denied" and bool(guardrail):
            guardrail_flagged = True

    is_guardrail_block = (
        denied_by in _GUARDRAIL_DENIED_BY
        or error_code in _GUARDRAIL_ERROR_CODES
        or guardrail_flagged
    )

    is_success = (
        outcome == "success"
        and not bool(row.get("is_error"))
        and not is_guardrail_block
    )

    is_error_call = (
        not is_success
        and (
            outcome in _ERROR_OUTCOMES
            or bool(row.get("is_error"))
            or (outcome == "denied" and not is_guardrail_block)
        )
    )

    if is_success:
        status_str = "ok"
    elif is_guardrail_block:
        status_str = "blocked"
    else:
        status_str = "error"

    decision_str = "deny" if (is_guardrail_block or outcome == "denied") else "allow"
    return is_success, is_guardrail_block, is_error_call, status_str, decision_str


def _p50_ms(latencies):
    if not latencies:
        return 0
    return int(round(statistics.median(latencies)))


def _rate_pct(numerator, denominator):
    if not denominator:
        return 0.0
    return round((numerator / denominator) * 100.0, 1)


def _top_key(counter):
    if not counter:
        return ""
    return min(counter.items(), key=lambda kv: (-kv[1], kv[0]))[0]


def _max_ts(current, candidate):
    if candidate is None:
        return current
    if current is None or candidate > current:
        return candidate
    return current


def _credential_scopes_for_org(org_id, server_ids):
    if not server_ids:
        return {}
    try:
        rows = AgentccMCPCredential.objects.filter(
            organization_id=org_id,
            server_id__in=server_ids,
        ).values("server_id", "scope")
        scopes = {}
        for row in rows:
            sid = row["server_id"]
            # If any shared credential exists for the server, prefer workspace unless only user exists.
            if sid not in scopes or row["scope"] == AgentccMCPCredential.Scope.SHARED:
                scopes[sid] = row["scope"]
        return scopes
    except Exception:
        return {}


class MCPAnalyticsView(APIView):
    """GET /agentcc/mcp/analytics/ and GET /agentcc/gateways/<gateway_id>/mcp-analytics/"""

    permission_classes = [IsAuthenticated]

    def get(self, request, gateway_id=None):
        org, err_resp = _resolve_verified_org(request)
        if err_resp is not None:
            return err_resp
        org_id = str(org.id)

        params = request.query_params
        range_key, scope_key, cutoff, err_msg = parse_analytics_window(params)
        if err_msg is not None:
            return _error_response(
                status.HTTP_400_BAD_REQUEST,
                "invalid_request",
                err_msg,
            )

        filter_connector_id = (
            params.get("connector_id") or params.get("server_id") or ""
        ).strip()
        filter_api_key_id = (params.get("api_key_id") or "").strip()
        filter_user_id = (params.get("user_id") or "").strip()

        cutoff_ms = int(cutoff.timestamp() * 1000)
        qs = AgentccToolCall.objects.filter(organization=org).filter(
            Q(started_at__gte=cutoff)
            | Q(started_at__isnull=True, ts_ms__gte=cutoff_ms)
        )
        # Non-admin members may only see their own tool-call attribution, never
        # org-wide user emails, API-key names, or usage of other members.
        if not may_change_gateway(request.user, org):
            qs = qs.filter(user_id=str(request.user.pk))
        if filter_connector_id:
            qs = qs.filter(server_id=filter_connector_id)
        if filter_api_key_id:
            qs = qs.filter(api_key_id=filter_api_key_id)

        raw_rows = list(
            qs.values(
                "id",
                "started_at",
                "ts_ms",
                "server_id",
                "tool",
                "api_key_id",
                "user_id",
                "outcome",
                "denied_by",
                "is_error",
                "error_code",
                "guardrail",
                "latency_ms",
                "credential_source",
                "evidence",
            )
        )

        server_ids = {
            str(r.get("server_id") or "").strip()
            for r in raw_rows
            if r.get("server_id")
        }
        cred_scopes = _credential_scopes_for_org(org_id, server_ids)

        matched = []
        for row in raw_rows:
            call_scope = _call_scope(row, cred_scopes)
            if scope_key != "all" and call_scope != scope_key:
                continue

            evidence = row.get("evidence")
            ev_end_user = (
                str(evidence.get("end_user") or "").strip()
                if isinstance(evidence, dict)
                else ""
            )
            eff_user_id = str(row.get("user_id") or "").strip() or ev_end_user
            if filter_user_id and eff_user_id != filter_user_id:
                continue

            connector_id = str(row.get("server_id") or "").strip() or "unknown"
            connector_name = _connector_display_name(connector_id)
            tool_name = str(row.get("tool") or "").strip()
            api_key_id = str(row.get("api_key_id") or "").strip()
            ts = _call_timestamp(row)
            latency_raw = row.get("latency_ms")
            latency_ms = int(latency_raw) if latency_raw is not None else None
            is_success, is_block, is_err, status_str, decision_str = _classify_call(row)

            matched.append(
                {
                    "id": row["id"],
                    "ts": ts,
                    "connector_id": connector_id,
                    "connector_name": connector_name,
                    "scope": call_scope,
                    "tool_name": tool_name,
                    "api_key_id": api_key_id,
                    "user_id": eff_user_id,
                    "is_success": is_success,
                    "is_block": is_block,
                    "is_err": is_err,
                    "status": status_str,
                    "decision": decision_str,
                    "latency_ms": latency_ms,
                    "error_code": str(row.get("error_code") or ""),
                }
            )

        resolved_keys = resolve_api_keys(
            org_id, [r["api_key_id"] for r in matched if r["api_key_id"]]
        )
        resolved_users = resolve_users(
            org_id, [r["user_id"] for r in matched if r["user_id"]]
        )

        total_calls = len(matched)
        total_success = 0
        total_blocks = 0
        total_errors = 0
        all_latencies = []
        summary_users = set()
        summary_keys = set()

        app_buckets = defaultdict(
            lambda: {
                "name": "",
                "scope": "workspace",
                "calls": 0,
                "success": 0,
                "guardrail_blocks": 0,
                "errors": 0,
                "latencies": [],
                "tools": Counter(),
                "users": set(),
                "api_keys": set(),
            }
        )
        user_buckets = defaultdict(
            lambda: {
                "calls": 0,
                "success": 0,
                "errors": 0,
                "guardrail_blocks": 0,
                "connectors": Counter(),
                "tools": Counter(),
                "last_called_at": None,
            }
        )
        key_buckets = defaultdict(
            lambda: {
                "calls": 0,
                "success": 0,
                "errors": 0,
                "guardrail_blocks": 0,
                "connectors": Counter(),
                "tools": Counter(),
                "last_called_at": None,
            }
        )

        for r in matched:
            if r["is_success"]:
                total_success += 1
            if r["is_block"]:
                total_blocks += 1
            if r["is_err"]:
                total_errors += 1
            if r["latency_ms"] is not None:
                all_latencies.append(r["latency_ms"])
            if r["user_id"]:
                summary_users.add(r["user_id"])
            if r["api_key_id"]:
                summary_keys.add(r["api_key_id"])

            ab = app_buckets[r["connector_id"]]
            ab["name"] = r["connector_name"]
            ab["scope"] = r["scope"]
            ab["calls"] += 1
            if r["is_success"]:
                ab["success"] += 1
            if r["is_block"]:
                ab["guardrail_blocks"] += 1
            if r["is_err"]:
                ab["errors"] += 1
            if r["latency_ms"] is not None:
                ab["latencies"].append(r["latency_ms"])
            if r["tool_name"]:
                ab["tools"][r["tool_name"]] += 1
            if r["user_id"]:
                ab["users"].add(r["user_id"])
            if r["api_key_id"]:
                ab["api_keys"].add(r["api_key_id"])

            if r["user_id"]:
                ub = user_buckets[r["user_id"]]
                ub["calls"] += 1
                if r["is_success"]:
                    ub["success"] += 1
                if r["is_err"]:
                    ub["errors"] += 1
                if r["is_block"]:
                    ub["guardrail_blocks"] += 1
                ub["connectors"][r["connector_id"]] += 1
                if r["tool_name"]:
                    ub["tools"][r["tool_name"]] += 1
                ub["last_called_at"] = _max_ts(ub["last_called_at"], r["ts"])

            if r["api_key_id"]:
                kb = key_buckets[r["api_key_id"]]
                kb["calls"] += 1
                if r["is_success"]:
                    kb["success"] += 1
                if r["is_err"]:
                    kb["errors"] += 1
                if r["is_block"]:
                    kb["guardrail_blocks"] += 1
                kb["connectors"][r["connector_id"]] += 1
                if r["tool_name"]:
                    kb["tools"][r["tool_name"]] += 1
                kb["last_called_at"] = _max_ts(kb["last_called_at"], r["ts"])

        apps = [
            {
                "id": cid,
                "name": b["name"],
                "scope": b["scope"],
                "calls": b["calls"],
                "success_rate": _rate_pct(b["success"], b["calls"]),
                "p50_latency_ms": _p50_ms(b["latencies"]),
                "guardrail_blocks": b["guardrail_blocks"],
                "errors": b["errors"],
                "top_tool": _top_key(b["tools"]),
                "unique_users": len(b["users"]),
                "unique_api_keys": len(b["api_keys"]),
            }
            for cid, b in sorted(
                app_buckets.items(),
                key=lambda kv: (-kv[1]["calls"], kv[0]),
            )
        ]

        by_user = []
        for uid, b in sorted(
            user_buckets.items(),
            key=lambda kv: (-kv[1]["calls"], kv[0]),
        ):
            uinfo = user_info_for(resolved_users, uid)
            by_user.append(
                {
                    "user_id": uid,
                    "email": uinfo["email"],
                    "display_name": uinfo["display_name"],
                    "calls": b["calls"],
                    "success_rate": _rate_pct(b["success"], b["calls"]),
                    "errors": b["errors"],
                    "guardrail_blocks": b["guardrail_blocks"],
                    "top_connector": _top_key(b["connectors"]),
                    "top_tool": _top_key(b["tools"]),
                    "last_called_at": format_iso_utc(b["last_called_at"]),
                }
            )

        by_api_key = []
        for kid, b in sorted(
            key_buckets.items(),
            key=lambda kv: (-kv[1]["calls"], kv[0]),
        ):
            kinfo = api_key_info_for(resolved_keys, kid)
            by_api_key.append(
                {
                    "api_key_id": kid,
                    "key_name": kinfo["key_name"],
                    "key_prefix": kinfo["key_prefix"],
                    "calls": b["calls"],
                    "success_rate": _rate_pct(b["success"], b["calls"]),
                    "errors": b["errors"],
                    "guardrail_blocks": b["guardrail_blocks"],
                    "top_connector": _top_key(b["connectors"]),
                    "top_tool": _top_key(b["tools"]),
                    "last_called_at": format_iso_utc(b["last_called_at"]),
                }
            )

        matched.sort(
            key=lambda r: (r["ts"] is not None, r["ts"] or "", r["id"]),
            reverse=True,
        )
        recent_calls = []
        for r in matched[:_RECENT_CALLS_LIMIT]:
            kinfo = api_key_info_for(resolved_keys, r["api_key_id"])
            uinfo = user_info_for(resolved_users, r["user_id"])
            recent_calls.append(
                {
                    "id": r["id"],
                    "created_at": format_iso_utc(r["ts"]),
                    "connector_id": r["connector_id"],
                    "connector_name": r["connector_name"],
                    "tool_name": r["tool_name"],
                    "api_key_id": r["api_key_id"],
                    "api_key_name": kinfo["key_name"],
                    "user_id": r["user_id"],
                    "user_email": uinfo["email"],
                    "status": r["status"],
                    "decision": r["decision"],
                    "latency_ms": r["latency_ms"] if r["latency_ms"] is not None else 0,
                    "error_code": r["error_code"],
                }
            )

        payload = {
            "source": "live",
            "range": range_key,
            "scope": scope_key,
            "summary": {
                "total_calls": total_calls,
                "success_rate": _rate_pct(total_success, total_calls),
                "p50_latency_ms": _p50_ms(all_latencies),
                "guardrail_blocks": total_blocks,
                "errors": total_errors,
                "unique_users": len(summary_users),
                "unique_api_keys": len(summary_keys),
                "active_connectors": len(app_buckets),
            },
            "apps": apps,
            "by_user": by_user,
            "by_api_key": by_api_key,
            "recent_calls": recent_calls,
        }
        resp = Response(payload, status=status.HTTP_200_OK)
        resp["Cache-Control"] = "no-store"
        return resp
