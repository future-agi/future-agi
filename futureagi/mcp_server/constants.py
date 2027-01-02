"""MCP Server constants."""

from collections.abc import Iterable, Mapping
from typing import Any

TOOL_GROUP_ACCESS_LEVELS = ("read", "write", "destructive")

TOOL_GROUPS: dict[str, dict[str, Any]] = {
    "context": {
        "name": "Context & Navigation",
        "description": "User profile, workspace management, schema discovery, search",
        "access": "read",
        "consent_disclosure": None,
    },
    "evaluations": {
        "name": "Evaluations",
        "description": (
            "Run, compare, and analyze LLM evaluations; manage eval templates "
            "and composite evals"
        ),
        "access": "destructive",
        "consent_disclosure": (
            "Can create, update, run, and delete evaluations; deleting one also "
            "deletes its results, and runs may incur evaluation charges."
        ),
    },
    "datasets": {
        "name": "Datasets & Knowledge Bases",
        "description": "Create, manage, query datasets; manage knowledge bases for RAG",
        "access": "destructive",
        "consent_disclosure": (
            "Can create, modify, and delete datasets and knowledge bases, and copy "
            "traces into datasets; running dataset evaluations or prompts may "
            "incur charges."
        ),
    },
    "annotations": {
        "name": "Annotations",
        "description": "Human annotation tasks, labels, and review workflows",
        "access": "write",
        "consent_disclosure": (
            "Can create annotation queues, add items to them, and submit and "
            "complete human annotation items."
        ),
    },
    "optimization": {
        "name": "Prompt Optimization",
        "description": (
            "Optimize prompts using algorithms "
            "(random search, bayesian, metaprompt, etc.)"
        ),
        "access": "write",
        "consent_disclosure": (
            "Can start and stop prompt optimization runs, which may incur model "
            "charges."
        ),
    },
    "observability": {
        "name": "Observability / Traces",
        "description": (
            "Search traces, projects, error analysis, alerts, and annotations"
        ),
        "access": "read",
        "consent_disclosure": None,
    },
    "observability_eval_writes": {
        "name": "Observability Writes",
        "description": (
            "Online evaluation tasks and configs, alert rules, and error issue triage"
        ),
        "access": "destructive",
        "consent_disclosure": (
            "Can create, pause, resume, update, rerun, and delete online evaluation "
            "tasks and configs; fresh reruns and deletes remove previous results. "
            "Can create, change, and mute alert rules that send email or Slack "
            "messages, change the status and assignee of error issues, and start "
            "error analysis. Reruns and analysis may incur charges."
        ),
    },
    "error_feed": {
        "name": "Error Feed",
        "description": (
            "Browse the error feed: list and drill into error clusters, "
            "analyze project-wide traces to populate the feed, and submit "
            "findings/scores that feed into it."
        ),
        "access": "read",
        "consent_disclosure": None,
    },
    "experiments": {
        "name": "Experiments",
        "description": "Create and analyze A/B experiments with variant comparison",
        "access": "write",
        "consent_disclosure": (
            "Can create, run, and stop experiments, which may incur evaluation charges."
        ),
    },
    "agents": {
        "name": "Agents & Simulation",
        "description": "Browse agents and their runs (test executions)",
        "access": "read",
        "consent_disclosure": None,
    },
    "simulation": {
        "name": "Simulation",
        "description": (
            "Agents and their versions, environments, scenarios, runs, "
            "and call analysis"
        ),
        "access": "destructive",
        "consent_disclosure": (
            "Can create, edit, run, stop, archive, discard, and delete agents, "
            "environments, scenarios, and actors; runs may incur model charges."
        ),
    },
    "epoch": {
        "name": "Epoch",
        "description": (
            "Debug failures on a finished run, turn evidence into tests, "
            "and run, follow and ship an Epoch"
        ),
        "access": "destructive",
        "consent_disclosure": (
            "Can create, run, ship, and discard Epoch workflows and evidence; "
            "runs may incur model charges."
        ),
    },
    "prompts": {
        "name": "Prompt Workbench",
        "description": (
            "Manage prompt templates, versions, labels, folders, simulations, "
            "and evaluations"
        ),
        "access": "destructive",
        "consent_disclosure": (
            "Can create, update, run, and delete prompt templates and change their "
            "default version, which live applications may read; runs may incur "
            "model charges."
        ),
    },
    "skills": {
        "name": "Skills",
        "description": "Discover, publish, promote and read versioned agent skills",
        "access": "destructive",
        "consent_disclosure": (
            "Can publish and promote versioned agent skills and submit and revise "
            "release requests. Revisions can remove or replace reviewers and reset "
            "approval. Submissions can supersede your stale requests for the same "
            "candidate and label."
        ),
    },
    "usage": {
        "name": "Usage & Costs",
        "description": "Cost analytics and billing information",
        "access": "read",
        "consent_disclosure": None,
    },
    "gateway": {
        "name": "AI Gateway",
        "description": "Gateway configuration, request logs, and analytics",
        "access": "read",
        "consent_disclosure": None,
    },
    "dashboards": {
        "name": "Dashboards",
        "description": "Dashboards, widgets, metric discovery, and chart data queries",
        "access": "destructive",
        "consent_disclosure": (
            "Can create, update, and delete dashboards and dashboard widgets."
        ),
    },
}

DEFAULT_TOOL_GROUPS = [
    "context",
    "evaluations",
    "datasets",
    "annotations",
    "optimization",
    "observability",
    "observability_eval_writes",
    "error_feed",
    "experiments",
    "agents",
    "simulation",
    "epoch",
    "prompts",
    "skills",
    "usage",
    "gateway",
    "dashboards",
]


def consent_group_description(meta: Mapping[str, Any]) -> str:
    """Return the OAuth consent description for a tool group."""
    description = str(meta["description"])
    disclosure = meta.get("consent_disclosure")
    if not disclosure:
        return description
    return f"{description.rstrip('.')}. {disclosure}"


def build_oauth_consent_groups(
    requested_scopes: Iterable[str],
) -> list[dict[str, Any]]:
    """Build ``available_groups`` entries for both OAuth consent endpoints."""
    requested = {scope for scope in requested_scopes if scope}
    return [
        {
            "slug": slug,
            "name": meta["name"],
            "description": consent_group_description(meta),
            "checked": slug in requested if requested else True,
        }
        for slug, meta in TOOL_GROUPS.items()
    ]


def validate_tool_group_consent(
    tools: Iterable[Mapping[str, Any]],
    tool_groups: Mapping[str, Mapping[str, Any]] = TOOL_GROUPS,
) -> list[str]:
    """Verify every write/destructive tool group declares explicit consent metadata."""
    errors: list[str] = []
    for slug, meta in tool_groups.items():
        access = meta.get("access")
        if access not in TOOL_GROUP_ACCESS_LEVELS:
            errors.append(
                f"Tool group {slug!r} has invalid access declaration: {access!r}"
            )
            continue
        disclosure = meta.get("consent_disclosure")
        if access in {"write", "destructive"} and (
            not isinstance(disclosure, str) or not disclosure.strip()
        ):
            errors.append(
                f"Tool group {slug!r} ({access}) requires a non-empty "
                "consent_disclosure"
            )

    for tool in tools:
        name = str(tool.get("name", "<unknown>"))
        group = tool.get("group")
        if not isinstance(group, str) or group not in tool_groups:
            errors.append(f"Tool {name!r} references unknown tool group {group!r}")
            continue
        meta = tool_groups[group]
        access = meta.get("access")
        disclosure = meta.get("consent_disclosure")
        has_disclosure = isinstance(disclosure, str) and bool(disclosure.strip())
        annotations = tool.get("annotations") or {}
        read_only = annotations.get("readOnlyHint", True)
        destructive = bool(annotations.get("destructiveHint", False))
        if destructive:
            if access != "destructive" or not has_disclosure:
                errors.append(
                    f"Destructive tool {name!r} in group {group!r} requires "
                    "access='destructive' and explicit consent_disclosure"
                )
        elif read_only is False:
            if access not in {"write", "destructive"} or not has_disclosure:
                errors.append(
                    f"Write tool {name!r} in group {group!r} requires "
                    "access in ('write', 'destructive') and explicit "
                    "consent_disclosure"
                )
    return errors


# Per-tier MCP quotas. Every limit must be monotonically non-decreasing from
# ``free`` -> ``basic`` -> ``pro`` -> ``enterprise``;
# ``test_rate_limits_are_monotonic_across_tiers`` enforces that so a paying
# tier can never end up throttled harder than a lower one.
RATE_LIMITS = {
    "free": {"per_minute": 200, "per_day": 5000, "concurrent_sessions": 5},
    # Basic and Basic Yearly: same burst allowance as Free, higher daily cap.
    "basic": {"per_minute": 200, "per_day": 10_000, "concurrent_sessions": 5},
    "pro": {"per_minute": 200, "per_day": 10_000, "concurrent_sessions": 5},
    "enterprise": {"per_minute": 500, "per_day": 100_000, "concurrent_sessions": None},
}

# Public OAuth token endpoint defaults (overridable via MCP_OAUTH_TOKEN_* Django settings).
DEFAULT_OAUTH_TOKEN_IP_THROTTLE_RATE = "30/min"
DEFAULT_OAUTH_TOKEN_CLIENT_THROTTLE_RATE = "10/min"
# Failed client authentication, counted per client_id and source address.
DEFAULT_OAUTH_TOKEN_CLIENT_AUTH_FAILURE_THROTTLE_RATE = "10/min"
# Failed client authentication, counted per client_id across all addresses.
DEFAULT_OAUTH_TOKEN_CLIENT_AUTH_FAILURE_GLOBAL_THROTTLE_RATE = "10/min"
# How long an address that authenticated a client has its secret checked
# without first reserving a slot in the shared failure cap.
DEFAULT_OAUTH_TOKEN_CLIENT_KNOWN_SOURCE_TTL_SECONDS = 86400
DEFAULT_OAUTH_TOKEN_INVALID_ATTEMPT_LIMIT = 5
DEFAULT_OAUTH_TOKEN_INVALID_ATTEMPT_WINDOW_SECONDS = 300
DEFAULT_OAUTH_TOKEN_INVALID_LOCKOUT_SECONDS = 300

# Lifetime of an MCP OAuth refresh token (overridable via the
# MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS Django setting / env var). Each refresh
# rotates the token and starts a new lifetime; an unused token expires.
DEFAULT_OAUTH_REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600

SESSION_STATUS_CHOICES = [
    ("active", "Active"),
    ("idle", "Idle"),
    ("disconnected", "Disconnected"),
    ("revoked", "Revoked"),
]

TRANSPORT_CHOICES = [
    ("streamable_http", "Streamable HTTP"),
    ("sse", "SSE"),  # Legacy
    ("stdio", "Stdio"),
]

CONNECTION_MODE_CHOICES = [
    ("remote", "Remote"),
    ("stdio", "Stdio"),
]

RESPONSE_STATUS_CHOICES = [
    ("success", "Success"),
    ("error", "Error"),
    ("rate_limited", "Rate Limited"),
]
