from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.registry import register_tool


class SaveMemoryInput(PydanticBaseModel):
    key: str = Field(
        description="Descriptive key for the memory (e.g., 'primary_model', 'main_dataset')"
    )
    value: str = Field(description="The information to remember")


@register_tool
class SaveMemoryTool(BaseTool):
    name = "save_memory"
    description = (
        "Save important context about this workspace to memory. "
        "Use when the user says 'remember that...' or when you discover "
        "crucial setup information. This is an internal tool — the user "
        "interacts via natural language."
    )
    category = "context"
    # Saved memories reach every later conversation in the workspace.
    is_read_only = False
    input_model = SaveMemoryInput

    def execute(self, params: SaveMemoryInput, context: ToolContext) -> ToolResult:
        from ee.falcon_ai.memory_access import (
            SHARED_MEMORY_WRITE_DENIED,
            can_change_shared_memory,
            save_memory_text,
        )
        from ee.falcon_ai.workspace_scope import scoped_workspace

        workspace = scoped_workspace(context)
        if not can_change_shared_memory(context.user, workspace):
            return ToolResult.permission_denied(SHARED_MEMORY_WRITE_DENIED)

        # The text comes from the assistant. It counts as clean only when the
        # Falcon turn held nothing and had no untrusted input
        # (ToolContext.assistant_input_trusted, set by the agent loop).
        _memory, created = save_memory_text(
            workspace=workspace,
            organization=context.organization,
            user=context.user,
            key=params.key,
            value=params.value,
            source="agent",
            clean_input=context.assistant_input_trusted,
        )
        action = "Saved" if created else "Updated"
        return ToolResult(
            content=f"{action} memory: **{params.key}** = {params.value}",
            data={"key": params.key, "value": params.value, "action": action.lower()},
        )
