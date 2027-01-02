from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field
from rest_framework.exceptions import ValidationError

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.registry import register_tool
from ee.falcon_ai.prompt_builder import MAX_MEMORY_VALUE_CHARS
from ee.falcon_ai.tools.context.memory_access import memory_write_denial


class SaveMemoryInput(PydanticBaseModel):
    key: str = Field(
        max_length=200,
        description="Descriptive key for the memory (e.g., 'primary_model', 'main_dataset')",
    )
    value: str = Field(
        max_length=MAX_MEMORY_VALUE_CHARS,
        description=f"The information to remember (max {MAX_MEMORY_VALUE_CHARS} characters)",
    )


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
    input_model = SaveMemoryInput

    def execute(self, params: SaveMemoryInput, context: ToolContext) -> ToolResult:
        denied = memory_write_denial(context)
        if denied is not None:
            return denied

        if len(params.value) > MAX_MEMORY_VALUE_CHARS:
            return ToolResult.error(
                f"Memory value exceeds the {MAX_MEMORY_VALUE_CHARS}-character limit "
                f"({len(params.value)} characters). Save a shorter summary instead."
            )

        from ee.falcon_ai.memory_access import (
            SHARED_MEMORY_WRITE_DENIED,
            can_change_shared_memory,
        )
        from ee.falcon_ai.models import FalconMemory
        from ee.falcon_ai.workspace_scope import scoped_workspace

        workspace = scoped_workspace(context)
        if not can_change_shared_memory(context.user, workspace):
            return ToolResult.permission_denied(SHARED_MEMORY_WRITE_DENIED)

        try:
            _, created = FalconMemory.save_value(
                organization=context.organization,
                workspace=workspace,
                key=params.key,
                value=params.value,
                source="agent",
                user=context.user,
            )
        except ValidationError:
            return ToolResult.validation_error(
                "This memory key cannot be saved in this workspace."
            )
        action = "Saved" if created else "Updated"
        return ToolResult(
            content=f"{action} memory: **{params.key}** = {params.value}",
            data={"key": params.key, "value": params.value, "action": action.lower()},
        )
