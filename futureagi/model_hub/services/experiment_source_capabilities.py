"""Which experiment run sources this server can create and run, for the
authenticated workspace (GET /api/capabilities/ `experiment_run_sources`).

This describes installed create/execute paths and server-side availability
gates enforced at experiment creation and worker admission, not destination
reachability, worker health, or permission to use a particular dataset, prompt
or graph. Nothing here dispatches work.

`agent` follows the `DSX_CONSOLE_AGENT_EXPERIMENTS_ENABLED` server switch
enforced by `experiment_target_admission`. `voice` requires a worker schedule
that places calls (`voice_experiment_source.calls_are_placed()`), matching
experiment creation.
"""

from typing import cast

from rest_framework import serializers

AGENTS_TURNED_OFF = "Agent experiments are turned off on this server."

_SOURCE_LABELS = {
    "prompt": "Prompt",
    "agent": "Agent graph",
    "http": "HTTP endpoint",
    "a2a": "A2A",
    "mcp_tool": "MCP tool",
    "traces": "Traces already sent",
    "voice": "Voice agent",
}

# These are execution dependencies, not a second set of availability booleans.
# Resolve them against the same registries used to construct Temporal workers.
# A new source needs both a creation serializer and a wired execution path;
# adding its label or a protocol client alone must never advertise support.
_EXECUTION_PATHS = {
    "prompt": (
        "ProcessPromptV2Workflow",
        {"setup_prompt_v2_activity", "process_row_activity"},
    ),
    "agent": (
        "ProcessAgentWorkflow",
        {
            "setup_agent_activity",
            "prepare_agent_row_activity",
            "execute_native_graph_activity",
        },
    ),
    "http": (
        "ProcessHttpSourceWorkflow",
        {
            "setup_http_source_activity",
            "process_http_row_activity",
            "settle_http_row_activity",
            "finish_http_source_activity",
        },
    ),
}
# An A2A agent is saved as an HTTP source variant (http.protocol = "a2a") and
# runs on the same workflow and activities; only the reply reader differs.
_EXECUTION_PATHS["a2a"] = _EXECUTION_PATHS["http"]
# An MCP tool is saved as an HTTP source variant (http.protocol = "mcp_tool")
# and runs on the same workflow and activities with Streamable HTTP tools/call.
_EXECUTION_PATHS["mcp_tool"] = _EXECUTION_PATHS["http"]
# A voice agent is an HTTP source variant (http.protocol = "voice") whose rows
# are settled on a timer, so it also needs the settle activity.
_EXECUTION_PATHS["voice"] = (
    _EXECUTION_PATHS["http"][0],
    _EXECUTION_PATHS["http"][1] | {"settle_voice_row_activity"},
)


def _executable_kinds():
    try:
        from tfc.temporal import experiments

        workflows = {
            runner.__name__
            for runner in experiments.get_workflows()
            if callable(getattr(runner, "run", None))
        }
        activities = {
            runner.__name__
            for runner in experiments.get_activities()
            if callable(runner)
        }
    except ImportError:
        # A missing worker dependency is not permission to enable a source.
        return set()

    if (
        "RunExperimentV2Workflow" not in workflows
        or "setup_experiment_activity" not in activities
    ):
        return set()
    return {
        kind
        for kind, (workflow, required_activities) in _EXECUTION_PATHS.items()
        if workflow in workflows and required_activities <= activities
    }


def _http_path_installed():
    try:
        from model_hub.services import http_experiment_source
    except ImportError:
        return False

    return all(
        callable(getattr(http_experiment_source, name, None))
        for name in (
            "persist_http_source",
            "run_http_snapshot_row",
            "execute_http_row",
        )
    ) and callable(
        getattr(
            getattr(http_experiment_source, "outbound_destination", None),
            "request",
            None,
        )
    )


def _a2a_path_installed():
    if not _http_path_installed():
        return False
    from model_hub.services import http_experiment_source

    return callable(getattr(http_experiment_source, "a2a_reply_text", None))


def _mcp_tool_path_installed():
    if not _http_path_installed():
        return False
    from model_hub.services import http_experiment_source

    return all(
        callable(getattr(http_experiment_source, name, None))
        for name in ("build_mcp_tool_request", "mcp_tool_reply_text")
    )


def _traces_path_installed():
    """Scoring traces already sent needs no worker: it reads the span store and
    records through the external-run writer, so its service must be importable."""
    try:
        from model_hub.services import trace_run_source
        from tracer.services.clickhouse.v2 import trace_run_reads
    except ImportError:
        return False

    return all(
        callable(getattr(trace_run_source, name, None))
        for name in ("read_and_match", "create_trace_run")
    ) and callable(getattr(trace_run_reads, "read_project_root_spans", None))


def _voice_creatable():
    from model_hub.serializers.experiments import HttpExperimentSettingsSerializer

    protocol = cast(
        serializers.ChoiceField,
        HttpExperimentSettingsSerializer().fields["protocol"],
    )
    return "voice" in protocol.choices


def _voice_path_installed():
    try:
        from model_hub.services import voice_experiment_source
    except ImportError:
        return False

    return all(
        callable(getattr(voice_experiment_source, name, None))
        for name in ("start_voice_row", "settle_voice_row", "start_call", "read_call")
    )


def get_experiment_run_sources(request):
    """Use only the workspace already admitted by the existing authentication."""
    organization = getattr(request, "organization", None)
    workspace = getattr(request, "workspace", None)
    organization_id = getattr(organization, "id", None)
    workspace_id = getattr(workspace, "id", None)
    if (
        organization_id is None
        or workspace_id is None
        or not getattr(workspace, "is_active", False)
        or str(getattr(workspace, "organization_id", None)) != str(organization_id)
    ):
        return {
            "workspace_id": None,
            "sources": {
                kind: {
                    "available": False,
                    "reason": "Select a workspace to create an experiment.",
                }
                for kind in _SOURCE_LABELS
            },
        }

    from model_hub.serializers.experiments import PromptConfigEntrySerializer
    from model_hub.services import voice_experiment_source
    from tfc.utils.default_on import on_unless_turned_off

    target_type = cast(
        serializers.ChoiceField,
        PromptConfigEntrySerializer().fields["target_type"],
    )
    creatable = set(target_type.choices)
    if _voice_creatable():
        creatable.add("voice")
    executable = _executable_kinds()
    if "http" in executable and not _http_path_installed():
        executable.remove("http")
    if "a2a" in executable and not _a2a_path_installed():
        executable.remove("a2a")
    if "mcp_tool" in executable and not _mcp_tool_path_installed():
        executable.remove("mcp_tool")
    if "voice" in executable and not (
        _http_path_installed() and _voice_path_installed()
    ):
        executable.remove("voice")

    agents_on = on_unless_turned_off("DSX_CONSOLE_AGENT_EXPERIMENTS_ENABLED")
    voice_calls_placed = voice_experiment_source.calls_are_placed()

    sources = {}
    for kind, label in _SOURCE_LABELS.items():
        if kind == "traces":
            reason = (
                None
                if _traces_path_installed()
                else f"{label} experiments are unavailable on this server. "
                "Contact your administrator."
            )
        elif kind not in creatable or kind not in _EXECUTION_PATHS:
            reason = f"{label} experiments are not built in this release."
        elif kind not in executable:
            reason = (
                f"{label} experiments are unavailable on this server. "
                "Contact your administrator."
            )
        elif kind == "agent" and not agents_on:
            reason = AGENTS_TURNED_OFF
        elif kind == "voice" and not voice_calls_placed:
            reason = voice_experiment_source.CALLS_NOT_PLACED
        else:
            reason = None
        sources[kind] = {"available": reason is None, "reason": reason}
    return {"workspace_id": str(workspace_id), "sources": sources}
