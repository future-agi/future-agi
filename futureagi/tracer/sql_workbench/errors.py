"""Sanitized user-facing TrajectDB errors.

The server's own text is never shown: it can quote the compiled statement, its
physical tables and other values. What it says is only matched here.
"""

from __future__ import annotations

GENERIC = "Query failed. Check the query and try again."
TOO_LARGE = "Result exceeds 8 MB. Aggregate, select fewer columns or add a tighter LIMIT."
REFUSED = "TrajectDB could not run this query. Check its functions and the types they are given."
MESSAGES = {
    159: "Query exceeded the 30-second execution limit. Narrow the window or simplify the query.",
    241: "Query exceeded the memory limit. Narrow the window, add aggregations or a tighter LIMIT.",
    202: "Query engine is temporarily busy. Retry in a few seconds.",
    164: "Query blocked by read-only or tenant access policy.",
    497: "Query blocked by read-only or tenant access policy.",
    516: "Query blocked by read-only or tenant access policy.",
    394: "Query cancelled.",
    46: "The query uses a function that TrajectDB does not have.",
    62: "The query has a syntax error. Check for typos, missing commas and quotes.",
}
# Said in the server's text where its code says less.
DETAILS = {
    "not supported on coordinator": "This ATQL command requires single-node mode and is unavailable on sharded clusters.",
    "unknown sql function": MESSAGES[46],
}


def error_code(exc):
    value = getattr(exc, "code", None)
    return value if type(value) is int else None


def user_message(exc, user_sql=""):
    code = error_code(exc)
    error_class = str(getattr(exc, "error_class", "") or "").lower()
    status = getattr(exc, "status", None)
    if error_class == "payload_too_large":
        return TOO_LARGE
    if code in MESSAGES:
        return MESSAGES[code]
    if status == 504 or error_class == "timeout":
        return MESSAGES[159]
    if status in {413, 429} or error_class in {"resource_exhausted", "limit_reached"}:
        return MESSAGES[241]
    if status in {502, 503}:
        return MESSAGES[202]
    if status in {401, 403}:
        return MESSAGES[164]
    detail = str(getattr(exc, "detail", "") or "").lower()
    for said, message in DETAILS.items():
        if said in detail:
            return message
    if status is not None and 400 <= status < 500:
        return REFUSED
    return GENERIC


__all__ = ["error_code", "user_message"]
