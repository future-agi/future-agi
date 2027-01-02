import structlog

from ai_tools.registry import registry as tool_registry
from tfc.capabilities.optimization import allows_unlicensed_run_tool
from tfc.ee_gating import FeatureUnavailable, check_ee_feature

logger = structlog.get_logger(__name__)

CORE_TOOLS = [
    "whoami",
    "list_workspaces",
    "search",
    "read_schema",
    "read_taxonomy",
    "search_docs",
]

# Common tools included in every mode — cross-cutting capabilities
COMMON_TOOLS = [
    "list_datasets",
    "get_dataset",
    "list_projects",
    "search_traces",
    "get_trace",
    "list_eval_templates",
    "list_prompt_templates",
    "get_prompt_template",
    "list_agents",
    "list_experiments",
    "list_dashboards",
    "list_dashboard_metrics",
    # The only tool of the category "web" that every chat has: it reads the
    # workspace's own documents.
    "search_knowledge_base",
    "list_users",
    "get_user",
    "save_memory",
    "list_memories",
    "delete_memory",
]

# All categories for auto/general mode. API-backed categories come from the
# generated MCP catalog (see ai_tools.generated); the rest are native tools.
ALL_CATEGORIES = [
    "context",
    "datasets",
    "annotations",
    "evaluations",
    "tracing",
    # Eval tasks, alert rules and error issues, which the catalog groups apart.
    "observability_eval_writes",
    "error_feed",
    "dashboards",
    "experiments",
    "simulation",
    "prompts",
    "optimization",
    "gateway",
    "users",
    "usage",
    "docs",
    # `agents` holds list_agents, get_agent and list_test_executions. Without it
    # here auto mode cannot browse agents or find earlier runs.
    "agents",
    # Debug failures, evidence imports and Epochs. The Epoch tools need a plan
    # feature; drop_unentitled_tools removes them for an organization without it.
    "epoch",
    # Versioned skills and agent contexts. Their views check workspace access.
    "skills",
]

MODES = {
    "general": {
        "categories": ALL_CATEGORIES,
        "description": "All tools available — auto mode",
    },
    "datasets": {
        "categories": ["context", "datasets", "annotations"],
        # Dataset eval setup often needs a template made or read first.
        "extra_tools": ["create_eval_template", "get_eval_template"],
        "description": "Dataset management",
    },
    "evaluations": {
        "categories": ["context", "evaluations", "observability_eval_writes", "web"],
        # 'add evals' / 'run evals' lands here on any page (keyword match), and
        # the prompt points those asks at dataset eval tools, which the catalog
        # files under `datasets`. Tool calls resolve only from the mode's list.
        "extra_tools": [
            "configure_dataset_evaluation",
            "run_dataset_evals",
            "list_dataset_evaluations",
            "list_datasets",
            # Changing an eval task or an alert rule starts from its ID and state.
            "list_eval_tasks",
            "get_eval_task",
            "list_eval_task_errors",
            "list_eval_configs",
            "list_alert_rules",
        ],
        "description": "Evaluation analysis",
    },
    "tracing": {
        "categories": [
            "context",
            "tracing",
            "observability_eval_writes",
            "error_feed",
            "dashboards",
        ],
        "description": "Trace debugging",
    },
    "experiments": {
        "categories": ["context", "experiments"],
        "description": "Experiment management",
    },
    "agents": {
        # `agents` as well as `simulation`: the catalog splits the surface across
        # both groups, and list_agents, get_agent and list_test_executions live in
        # `agents`. Listing only `simulation` left the dedicated agents mode unable
        # to browse agents or find earlier runs.
        "categories": ["context", "simulation", "agents"],
        "description": "Agent testing",
    },
    "prompts": {
        "categories": ["context", "prompts", "optimization"],
        "description": "Prompt engineering",
    },
    "gateway": {
        "categories": ["context", "gateway", "usage"],
        "description": "AI gateway configuration, request logs, and analytics",
    },
    "admin": {
        "categories": ["context", "users", "usage", "gateway"],
        "description": "Administration",
    },
    "imagine": {
        "categories": ["context", "tracing", "dashboards", "visualization"],
        "description": "AI-powered trace visualization builder",
    },
}

PAGE_TO_MODE = {
    "datasets": "datasets",
    "data": "datasets",
    "evaluations": "evaluations",
    "evals": "evaluations",
    "tracing": "tracing",
    "observe": "tracing",
    "experiments": "experiments",
    "agents": "agents",
    "simulation": "agents",
    "prompts": "prompts",
    "develop": "prompts",
    "annotations": "datasets",
    "annotation_queues": "datasets",
    "annotation_labels": "datasets",
    "gateway": "gateway",
    "settings": "admin",
    "users": "admin",
    "admin": "admin",
    "imagine": "imagine",
}

# What every Imagine answer needs, however the message ranks the other tools
IMAGINE_TOOLS = {"render_widget", "get_trace", "get_span"}

# Dashboard asks often name a domain; route them where create_dashboard is offered
DASHBOARD_KEYWORDS = ["dashboard"]

KEYWORDS = {
    "datasets": ["dataset", "rows", "columns", "data", "synthetic"],
    "evaluations": [
        "eval",
        "evaluation",
        "score",
        "faithfulness",
        "hallucination",
        "eval template",
        "composite eval",
        "code eval",
        "agent eval",
        "ground truth",
    ],
    "tracing": ["trace", "span", "latency", "error rate", "debug"],
    "experiments": ["experiment", "a/b test", "variant"],
    "agents": ["agent", "simulation", "scenario", "persona"],
    "prompts": ["prompt engineering", "prompt version", "optimize prompt"],
    "gateway": ["gateway", "request log", "provider key", "routing"],
    "admin": ["user", "api key", "cost", "billing", "member"],
}


def detect_mode(page_context, user_message):
    """Detect mode without an LLM call (fast, deterministic)."""
    # Forced modes — some pages always use a specific mode regardless of message content
    if page_context == "imagine":
        return "imagine"

    message_lower = user_message.lower()
    if any(kw in message_lower for kw in DASHBOARD_KEYWORDS):
        return "general"

    # Check if message mentions multiple domains → use general (cross-domain)
    matched_modes = set()
    for mode, keywords in KEYWORDS.items():
        if any(kw in message_lower for kw in keywords):
            matched_modes.add(mode)

    # If multiple domains mentioned, use general mode (has all key tools)
    if len(matched_modes) > 1:
        return "general"

    # Single domain match
    if len(matched_modes) == 1:
        return matched_modes.pop()

    # Fall back to page context
    if page_context and page_context in PAGE_TO_MODE:
        return PAGE_TO_MODE[page_context]

    return "general"


def chosen_focus(mode, context_info):
    """The context picked in an Imagine chat, or None.

    The page stays "imagine", or the chat would lose its widget tool. The pick
    arrives beside it and only adds the tools of that context.
    """
    focus = (context_info or {}).get("focus")
    if mode != "imagine" or not isinstance(focus, str) or focus not in MODES:
        return None
    return None if focus in ("general", "imagine") else focus


def filter_tools_for_message(tools, user_message, recent_tool_names=None, max_tools=40):
    """Filter tools to the most relevant for the user's message.

    Strategy:
    1. Always include core discovery tools
    2. Always include tools used in recent turns (continuity)
    3. Score all other tools by keyword relevance
    4. Cap at max_tools (default 40 — enough for complex workflows)
    """
    if len(tools) <= max_tools:
        return tools  # No filtering needed

    recent_tool_names = set(recent_tool_names or [])

    # Normalize message for matching — split on spaces, hyphens, underscores
    import re

    msg_words = set(re.split(r"[\s\-_,./]+", user_message.lower()))
    msg_words = {w for w in msg_words if len(w) > 2}  # Drop tiny words

    # Core tools: always included regardless of message
    FILTER_CORE_TOOLS = {
        "whoami",
        "search",
        "save_memory",
        "list_memories",
        "list_datasets",
        "list_projects",
        "search_traces",
        "list_experiments",
        "list_prompt_templates",
        "list_eval_templates",
        "get_usage_overview",
        "list_dashboard_metrics",
        "search_docs",
        "ask_docs",
        "list_agents",
        "list_annotation_queues",
        "list_dashboards",
        "list_error_feed_alert_rules",
        "list_slack_alert_integrations",
        "list_knowledge_bases",
        # A question about a document seldom says "knowledge base".
        "search_knowledge_base",
    }

    must_include = []
    candidates = []

    for tool in tools:
        if tool.name in recent_tool_names or tool.name in FILTER_CORE_TOOLS:
            must_include.append(tool)
        else:
            candidates.append(tool)

    # Score candidates by relevance to user message
    def relevance_score(tool):
        score = 0
        # Split tool name into words
        name_words = set(tool.name.lower().replace("_", " ").split())
        desc_lower = (tool.description or "").lower()

        # Name word overlap (strong signal)
        overlap = name_words & msg_words
        score += len(overlap) * 5

        # Partial name match (e.g., "eval" matches "evaluation")
        for mw in msg_words:
            for nw in name_words:
                if mw in nw or nw in mw:
                    score += 2

        # Description keyword match
        for word in msg_words:
            if word in desc_lower:
                score += 1

        # Boost tools in the same category as detected mode keywords
        tool_category = getattr(tool, "category", "")
        if tool_category:
            cat_words = set(tool_category.lower().split("_"))
            if cat_words & msg_words:
                score += 3

        return score

    scored = [(relevance_score(t), t) for t in candidates]
    scored.sort(key=lambda x: -x[0])

    # Take scored candidates to fill remaining slots
    remaining_slots = max(0, max_tools - len(must_include))
    top_candidates = [t for s, t in scored[:remaining_slots]]

    return must_include + top_candidates


def load_tools_for_mode(mode, active_skill=None, focus=None):
    """Load tools for the detected mode. Returns deduplicated list.

    ``focus`` adds the tools of a second mode (see ``chosen_focus``).
    """
    tools = []
    seen = set()

    # Core tools (always loaded)
    for name in CORE_TOOLS:
        tool = tool_registry.get(name)
        if tool and name not in seen:
            tools.append(tool)
            seen.add(name)

    # Common tools (always loaded in every mode)
    for name in COMMON_TOOLS:
        tool = tool_registry.get(name)
        if tool and name not in seen:
            tools.append(tool)
            seen.add(name)

    # Mode-specific tools (by category)
    mode_configs = [MODES.get(mode, MODES["general"])]
    if focus:
        mode_configs.append(MODES[focus])
    for category in [c for config in mode_configs for c in config["categories"]]:
        for tool in tool_registry.list_by_category(category):
            if tool.name not in seen:
                tools.append(tool)
                seen.add(tool.name)

    # Extra tools for this mode (explicit tool names, not categories)
    for name in [n for config in mode_configs for n in config.get("extra_tools", [])]:
        tool = tool_registry.get(name)
        if tool and name not in seen:
            tools.append(tool)
            seen.add(name)

    # Skill-specific tools
    if active_skill and hasattr(active_skill, "tool_names"):
        skill_tool_names = active_skill.tool_names or []
        for name in skill_tool_names:
            # The widget canvas is only offered in Imagine mode.
            if name == "render_widget" and mode != "imagine":
                continue
            tool = tool_registry.get(name)
            if tool and name not in seen:
                tools.append(tool)
                seen.add(name)

    # Not capped: a call by name is resolved from this list, and
    # filter_tools_for_message picks the few the model gets with each message.
    return tools


def drop_unentitled_tools(tools, organization):
    """Drop catalog tools whose plan feature or runtime flag is unavailable.

    The same check the MCP listing and the tool's REST view make, so a tool the
    plan lacks is not offered. A denial, including an entitlement service that
    cannot answer, hides the tool. Without an organization it is hidden too.
    A tool whose catalog entry names a server setting (``requires_settings``) is
    hidden while that setting is off, because its view then answers 404.
    """
    entitled = {}

    def has_entitlement(feature):
        if feature not in entitled:
            entitled[feature] = organization is not None
            if entitled[feature]:
                try:
                    check_ee_feature(feature, org_id=str(organization.id))
                except FeatureUnavailable:
                    entitled[feature] = False
                except Exception as exc:  # noqa: BLE001 - fail closed on service outage
                    logger.warning(
                        "drop_unentitled_tools_entitlement_check_failed",
                        feature=feature,
                        error_type=type(exc).__name__,
                    )
                    entitled[feature] = False
        return entitled[feature]

    kept = []
    for tool in tools:
        generated = getattr(tool, "generated", None)
        if generated is not None and not generated.is_switched_on():
            continue
        feature = getattr(generated, "entitlement", None)
        if (
            feature is None
            or (
                organization is not None
                and allows_unlicensed_run_tool(tool.name, feature)
            )
            or has_entitlement(feature)
        ):
            kept.append(tool)
    return kept
