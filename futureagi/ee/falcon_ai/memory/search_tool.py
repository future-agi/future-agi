"""The read-only tool that finds workspace memories by their words, for v2 runs."""

from __future__ import annotations

import json
from typing import Any, ClassVar

import structlog
from pydantic import BaseModel, Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ee.falcon_ai.memory.store import MemoryAccessDenied, search_memories

logger = structlog.get_logger(__name__)

_SEARCH_SECONDS = 5.0


class SearchMemoryInput(BaseModel):
    query: str = Field(
        min_length=1,
        max_length=4_000,
        description="A few words the memory may hold, the telling ones, in any order",
    )
    limit: int = Field(
        default=20, ge=1, le=100, description="Maximum memories to return"
    )


class SearchMemoryTool(BaseTool):
    """Not in the global registry: the host hands it to the toolkit of a v2 run."""

    name = "search_memory"
    description = (
        "Search the saved memories of this workspace by words, in full length. "
        "The ones that hold most of the words come first."
    )
    category = "context"
    input_model = SearchMemoryInput
    annotations: ClassVar[dict[str, Any]] = {"readOnlyHint": True}

    def execute(self, params: BaseModel, context: ToolContext) -> ToolResult:
        assert isinstance(params, SearchMemoryInput)
        try:
            total, rows = search_memories(
                context, params.query, params.limit, _SEARCH_SECONDS
            )
        except MemoryAccessDenied:
            return ToolResult.permission_denied(
                "You cannot read the memories of this workspace."
            )
        except Exception as exc:  # noqa: BLE001 - must not read as "nothing is saved"
            logger.warning("falcon_memory_search_failed", error=type(exc).__name__)
            return ToolResult.error(
                "Memory search is not available right now. This does not say whether "
                "anything is saved."
            )
        memories = [
            {"id": str(row["id"]), "key": row["key"], "value": row["value"]}
            for row in rows
        ]
        data = {"count": len(memories), "total": total, "memories": memories}
        if not memories:
            return ToolResult(
                content=(
                    "No matching workspace memories. A memory is found by its own "
                    "words: try other words, or another language."
                ),
                data=data,
            )
        found: dict[str, Any] = {"total": total}
        if total > len(memories):
            found["note"] = (
                f"The best {len(memories)} of {total}. Rarer words find fewer."
            )
        # JSON, because the store of a run's results shows a long one by whole records.
        found["results"] = [
            {"key": memory["key"], "value": memory["value"]} for memory in memories
        ]
        return ToolResult(content=json.dumps(found, ensure_ascii=False), data=data)
