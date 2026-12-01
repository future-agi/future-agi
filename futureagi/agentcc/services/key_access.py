"""Per-key model and provider access patterns, and a preview of a rule change.

The gateway enforces these rules (``MatchPatterns`` in
agentcc-gateway/internal/auth/patterns.go). This module mirrors them so the key
editor can show which of a key's recent requests a new rule would refuse. Keep
the two in step; both test suites share the same cases.
"""

from collections import Counter
from datetime import timedelta

from django.db.models import Count
from django.utils import timezone

from agentcc.models import AgentccRequestLog

PREVIEW_WINDOW_DAYS = 7
PREVIEW_TOP_N = 10


def _glob_match(pattern, name):
    """Match ``name`` against ``pattern``, where ``*`` is the only wildcard."""
    if "*" not in pattern:
        return pattern == name
    parts = pattern.split("*")
    if not name.startswith(parts[0]):
        return False
    rest = name[len(parts[0]) :]
    # The leftmost match of each middle piece leaves the most room for the
    # pieces after it, so no backtracking is needed.
    for part in parts[1:-1]:
        index = rest.find(part)
        if index < 0:
            return False
        rest = rest[index + len(part) :]
    return rest.endswith(parts[-1])


def key_patterns_allow(patterns, name):
    """Whether ``name`` passes a key's allow list of patterns.

    An empty list allows every name. A leading ``-`` excludes, and an exclude
    wins over an include. A list of excludes only allows everything else. An
    empty name never passes a non-empty list. Matching is case-sensitive.
    """
    if not patterns:
        return True
    if not name:
        return False
    included = False
    has_include = False
    for pattern in patterns:
        if pattern.startswith("-"):
            if _glob_match(pattern[1:], name):
                return False
            continue
        has_include = True
        if not included and _glob_match(pattern, name):
            included = True
    return included or not has_include


def key_model_patterns_allow(patterns, model):
    """``key_patterns_allow`` for model names (``MatchModelPatterns``).

    A caller may put a ``<provider>/`` prefix on a model, which routing strips
    before the upstream call, so excludes are also tried against every part of
    the name that follows a ``/``. Includes are not, so a prefix never widens
    what a key may use.
    """
    if not patterns:
        return True
    if not key_patterns_allow(patterns, model):
        return False
    rest = model
    while "/" in rest:
        rest = rest.split("/", 1)[1]
        for pattern in patterns:
            if pattern.startswith("-") and _glob_match(pattern[1:], rest):
                return False
    return True


def _top(counter, label):
    ranked = sorted(counter.items(), key=lambda item: (-item[1], item[0]))
    return [{label: value, "count": count} for value, count in ranked[:PREVIEW_TOP_N]]


def preview_key_access(api_key, allowed_models, allowed_providers, now=None):
    """Count the key's recent logged requests the candidate rules would refuse.

    Requests are grouped by (model, provider) in the database, so the result
    holds counts and names only, never request content. As at the gateway, a
    request with no model or no provider is not checked on that dimension.
    """
    since = (now or timezone.now()) - timedelta(days=PREVIEW_WINDOW_DAYS)
    result = {
        "window_days": PREVIEW_WINDOW_DAYS,
        "total_requests": 0,
        "denied_requests": 0,
        "denied_models": [],
        "denied_providers": [],
    }
    # Logs carry the gateway's key id. Without one there is nothing of this
    # key's to read, and an empty id would match every unkeyed request.
    if not api_key.gateway_key_id:
        return result

    groups = (
        AgentccRequestLog.no_workspace_objects.filter(
            organization_id=api_key.organization_id,
            api_key_id=api_key.gateway_key_id,
            deleted=False,
            created_at__gte=since,
        )
        .order_by()
        .values("model", "provider")
        .annotate(count=Count("id"))
    )

    denied_models = Counter()
    denied_providers = Counter()
    for group in groups:
        model = group["model"] or ""
        provider = group["provider"] or ""
        count = group["count"]
        result["total_requests"] += count
        model_denied = bool(model) and not key_model_patterns_allow(
            allowed_models, model
        )
        provider_denied = bool(provider) and not key_patterns_allow(
            allowed_providers, provider
        )
        if model_denied:
            denied_models[model] += count
        if provider_denied:
            denied_providers[provider] += count
        if model_denied or provider_denied:
            result["denied_requests"] += count

    result["denied_models"] = _top(denied_models, "model")
    result["denied_providers"] = _top(denied_providers, "provider")
    return result
