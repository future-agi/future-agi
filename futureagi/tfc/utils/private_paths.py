"""Paths whose request content stays out of telemetry and request logs.

The request telemetry middleware and the request-log middleware both read these
definitions, so the two never disagree about which paths are private.
"""

import re


def sensitive_path_pattern(prefix: str) -> re.Pattern[str]:
    """``prefix`` as a pattern, ``*`` standing for one path segment. It ends at a
    segment boundary rather than at the trailing slash, so every routed form of
    the resource is covered: with no trailing slash (the body is read before
    Django redirects it), with a format suffix such as ".json", or before a query."""
    stem = re.escape(prefix.rstrip("/")).replace(r"\*", "[^/]+")
    return re.compile(stem + r"(?:[/.?#]|$)")


# Insights reads and writes carry the customer's own trace text: questions,
# answers, topic names, split labels and filter values. For these paths the
# request telemetry records no query, body or response body, and request logs
# keep the path without its query. Each entry covers its whole namespace, so a
# route added under it later is covered without a change here.
INSIGHTS_PATH_PREFIXES = (
    "/tracer/insights/",
    "/tracer/internal/insights/",
    "/tracer/instant-eval/",
    "/tracer/why/",
    "/tracer/topics/",
    # The Topics list for the customer's own code (tracer/topics_urls.py).
    "/tracer/v1/projects/*/topics/",
    # The same reports over the calls of a simulation run (views/run_insights.py).
    "/simulate/v3/test-executions/*/insights/",
)

INSIGHTS_PATHS = tuple(
    sensitive_path_pattern(prefix) for prefix in INSIGHTS_PATH_PREFIXES
)


def is_insights_path(path: str) -> bool:
    """Whether ``path`` is an Insights API path."""
    return any(pattern.match(path) for pattern in INSIGHTS_PATHS)
