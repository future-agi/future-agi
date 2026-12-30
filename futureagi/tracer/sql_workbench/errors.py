"""Sanitized user-facing TrajectDB errors."""

from __future__ import annotations

GENERIC = "Query failed. Check the query and try again."
MESSAGES = {
    159: "Query timed out after 30s. Narrow your time window or add a project/trace filter.",
    241: "Query exceeded memory or result limits. Add aggregations or a tighter LIMIT.",
    202: "Query engine is temporarily busy. Retry in a few seconds.",
    164: "Query blocked by read-only or tenant access policy.",
    497: "Query blocked by read-only or tenant access policy.",
    394: "Query cancelled.",
    62: "The query has a syntax error. Check for typos, missing commas and quotes.",
}


def error_code(exc):
    value = getattr(exc, "code", None)
    return value if type(value) is int else None


def user_message(exc, user_sql=""):
    code = error_code(exc)
    error_class = str(getattr(exc, "error_class", "") or "").lower()
    status = getattr(exc, "status", None)
    if code in MESSAGES:
        return MESSAGES[code]
    if status == 504 or error_class == "timeout":
        return MESSAGES[159]
    if status in {413, 429} or error_class in {"resource_exhausted", "limit_reached"}:
        return MESSAGES[241]
    if status == 503:
        return MESSAGES[202]
    if status == 403:
        return MESSAGES[164]
    detail = str(getattr(exc, "detail", "") or "")
    if "not supported on coordinator" in detail.lower():
        return "This ATQL command requires single-node mode and is unavailable on sharded clusters."
    if status == 400:
        return "The query was rejected. Check the SQL or ATQL catalog syntax."
    return GENERIC


__all__ = ["error_code", "user_message"]
