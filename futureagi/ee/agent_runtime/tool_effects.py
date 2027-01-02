"""What each tool does to the world. v2 runs only; an unknown tool counts as a write."""

from __future__ import annotations

from typing import Any

from ee.agent_runtime.contracts import Effect


def _names(effect: Effect, names: str) -> dict[str, Effect]:
    return dict.fromkeys(names.split(), effect)


# Hand-written tools carry no mark of their own. Generated and connector tools do.
NATIVE_EFFECTS: dict[str, Effect] = {
    **_names(
        "read",
        "read_schema read_taxonomy search ask_docs get_docs_page search_docs "
        "analyze_error_cluster analyze_project_traces list_error_feed_alert_rules "
        "get_error_feed_alert_rule list_slack_alert_integrations "
        "list_slack_alert_channels explore_trace explore_trace_legacy "
        "read_trace_span render_widget get_organization get_user "
        "get_user_permissions list_api_keys list_org_members list_organizations "
        "list_users list_workspace_members web_search search_knowledge_base "
        "list_memories tool_search read_result search_memory",
    ),
    **_names(
        "write",
        "create_workspace update_workspace create_error_feed_alert_rule "
        "update_error_feed_alert_rule test_error_feed_alert_rule "
        "start_slack_alert_install submit_trace_finding submit_trace_scores "
        "save_memory delete_memory",
    ),
    **_names("delete", "delete_error_feed_alert_rule"),
    **_names(
        "access",
        "add_workspace_member invite_users update_user_role remove_user "
        "deactivate_user revoke_api_key",
    ),
    **_names("spend", "evaluate_with_agent"),
}


def effect_of(tool: Any) -> Effect:
    annotations = getattr(tool, "annotations", None)
    marks = annotations if isinstance(annotations, dict) else {}
    if getattr(tool, "category", "") == "mcp_external":
        if marks.get("destructiveHint") is True:
            return "delete"
        return "read" if marks.get("readOnlyHint") is True else "write"
    request = getattr(getattr(tool, "generated", None), "request", None)
    if isinstance(request, dict):
        if marks.get("destructiveHint") is True:
            return "delete"
        if request.get("method") == "GET" or marks.get("readOnlyHint") is True:
            return "read"
        return "write"
    return NATIVE_EFFECTS.get(getattr(tool, "name", ""), "write")


def reaches_out(tool: Any, args: dict[str, Any] | None = None) -> bool:
    """Whether the catalogue says that a call reaches a model or another system.

    ``configure_dataset_evaluation`` has the mark for its ``run``, and only with
    ``run=true`` it does.
    """
    marks = getattr(tool, "annotations", None)
    if not isinstance(marks, dict) or marks.get("openWorldHint") is not True:
        return False
    schema = getattr(tool, "input_schema", None)
    fields = schema.get("properties") if isinstance(schema, dict) else None
    return "run" not in (fields or {}) or (args or {}).get("run") is True
