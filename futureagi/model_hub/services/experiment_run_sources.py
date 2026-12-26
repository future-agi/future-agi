"""What New experiment can run on this server, for GET /api/capabilities/.

Each entry follows the check that a create of that source meets, so the app never
offers a source whose runs would be refused or never start.
"""

from model_hub.services import voice_experiment_source
from tfc.utils.default_on import on_unless_turned_off

NO_WORKSPACE = "Open a workspace to run an experiment."
AGENTS_TURNED_OFF = "Agent experiments are turned off on this server."

#: Sources that Future AGI's own workers call or read: one HTTP request, one A2A
#: message or one MCP tools/call per row, or root spans already in Observe.
ALWAYS_RUN = ("prompt", "http", "a2a", "mcp_tool", "traces")


def _entry(reason=None):
    return {"available": reason is None, "reason": reason}


def experiment_run_sources(workspace_id):
    """{"workspace_id": ..., "sources": {kind: {"available", "reason"}}}."""
    refused = None if workspace_id else NO_WORKSPACE
    agents_on = on_unless_turned_off("DSX_CONSOLE_AGENT_EXPERIMENTS_ENABLED")
    return {
        "workspace_id": str(workspace_id) if workspace_id else None,
        "sources": {
            **{kind: _entry(refused) for kind in ALWAYS_RUN},
            "agent": _entry(refused or (None if agents_on else AGENTS_TURNED_OFF)),
            "voice": _entry(
                refused
                or (
                    None
                    if voice_experiment_source.calls_are_placed()
                    else voice_experiment_source.CALLS_NOT_PLACED
                )
            ),
        },
    }
