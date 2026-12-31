"""
Knowledge Base Search tool for AI agents.

Searches a knowledge base using vector similarity (RAG) to find
relevant content chunks. Uses the EmbeddingManager + TrajectDB
vector database internally.
"""

from typing import Any

import structlog
from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.registry import register_tool

logger = structlog.get_logger(__name__)


def _caller_has_organization_wide_access(
    context: ToolContext, organization: Any
) -> bool:
    """Return whether ``context.user`` holds organization-wide workspace access."""
    user = getattr(context, "user", None)
    check = getattr(user, "has_global_workspace_access", None)
    if not callable(check):
        return False
    return bool(check(organization))


def _caller_holds_default_workspace_seat(
    context: ToolContext, organization_id: Any
) -> bool:
    """Whether ``context.user`` may use the organization's default workspace."""
    from model_hub.services.knowledge_base_scope import scope_workspace

    user = getattr(context, "user", None)
    if user is None or getattr(user, "is_authenticated", False) is not True:
        return False
    default = scope_workspace(organization_id, None)
    if default is None:
        return False
    return bool(user.can_access_workspace(default))


def kb_visible_to_context(kb_id: str, context: ToolContext) -> bool:
    """Return whether the caller's organization and workspace can see the KB.

    Uses ``model_hub.services.knowledge_base_scope``. With a workspace, only
    live knowledge bases usable from that active workspace of the organization
    are visible. Without a workspace, a context sees what the organization's
    active default workspace sees when its user may use that workspace, unless
    ``context.organization_wide`` explicitly grants organization-wide scope to
    an authorized caller.
    """
    from model_hub.services.knowledge_base_scope import (
        KnowledgeBaseUnavailable,
        resolve_scoped_knowledge_base,
    )

    organization = getattr(context, "organization", None)
    if organization is None:
        return False
    organization_id = getattr(organization, "pk", getattr(organization, "id", None))
    if organization_id is None:
        return False

    workspace = getattr(context, "workspace", None)
    if workspace is not None:
        workspace_id = getattr(workspace, "pk", getattr(workspace, "id", None))
        if workspace_id is None:
            return False
    else:
        workspace_id = None
    organization_wide = (
        workspace is None
        and bool(getattr(context, "organization_wide", False))
        and _caller_has_organization_wide_access(context, organization)
    )
    if (
        workspace is None
        and not organization_wide
        and not _caller_holds_default_workspace_seat(context, organization_id)
    ):
        return False
    try:
        resolve_scoped_knowledge_base(
            kb_id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            organization_wide=organization_wide,
        )
    except KnowledgeBaseUnavailable:
        return False
    return True


class KBSearchInput(PydanticBaseModel):
    query: str = Field(
        description="Search query to find relevant content in the knowledge base"
    )
    kb_id: str = Field(description="Knowledge base ID to search in")
    top_k: int = Field(
        default=5,
        ge=1,
        le=20,
        description="Number of most relevant chunks to return (default 5)",
    )


@register_tool
class KBSearchTool(BaseTool):
    name = "search_knowledge_base"
    description = (
        "Search a knowledge base (RAG) for relevant content. "
        "Returns the most relevant text chunks based on semantic similarity. "
        "Use this to find specific information from uploaded documents, "
        "PDFs, or other knowledge sources."
    )
    category = "web"
    input_model = KBSearchInput

    def execute(self, params: KBSearchInput, context: ToolContext) -> ToolResult:
        try:
            if not kb_visible_to_context(params.kb_id, context):
                return ToolResult.not_found("Knowledge base", params.kb_id)

            from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager

            manager = EmbeddingManager()

            results = manager.retrieve_rag_based_examples(
                query=params.query,
                table_name="syn",
                eval_id=params.kb_id,
                meta_data_col="chunk_text",
                input_type="text",
                top_k=params.top_k,
                threshold=0.25,
                filter_by={"organization_id": str(context.organization_id)},
            )

            if not results:
                return ToolResult(
                    content=f"No relevant content found in knowledge base for: **{params.query}**",
                    data={"query": params.query, "kb_id": params.kb_id, "results": []},
                )

            # Format results for LLM consumption
            lines = [f"## Knowledge Base Results for: {params.query}\n"]
            result_data = []

            for i, result in enumerate(results, 1):
                # Extract chunk text and metadata from result
                if isinstance(result, dict):
                    chunk_text = result.get("chunk_text", result.get("text", ""))
                    metadata = result.get("metadata", {})
                    score = result.get("score", result.get("similarity", 0))
                elif isinstance(result, (list, tuple)) and len(result) >= 4:
                    # TrajectDBVectorDB returns (id, vector, metadata, distance).
                    metadata = result[2] if isinstance(result[2], dict) else {}
                    chunk_text = metadata.get("chunk_text", metadata.get("text", ""))
                    score = result[3] if isinstance(result[3], (int, float)) else 0
                elif isinstance(result, (list, tuple)) and len(result) >= 2:
                    chunk_text = (
                        result[0] if isinstance(result[0], str) else str(result[0])
                    )
                    score = result[1] if isinstance(result[1], (int, float)) else 0
                    metadata = result[2] if len(result) > 2 else {}
                else:
                    chunk_text = str(result)
                    score = 0
                    metadata = {}

                # Handle case where chunk_text is in metadata
                if not chunk_text and isinstance(metadata, dict):
                    chunk_text = metadata.get("chunk_text", "")

                if not chunk_text:
                    continue

                # Truncate very long chunks
                display_text = (
                    chunk_text[:800] + "..." if len(chunk_text) > 800 else chunk_text
                )

                lines.append(f"### Chunk {i} (relevance: {score:.2f})")
                lines.append(f"{display_text}\n")

                result_data.append(
                    {
                        "chunk_text": chunk_text,
                        "score": score,
                        "metadata": metadata if isinstance(metadata, dict) else {},
                    }
                )

            if not result_data:
                return ToolResult(
                    content=f"No relevant content found in knowledge base for: **{params.query}**",
                    data={"query": params.query, "kb_id": params.kb_id, "results": []},
                )

            return ToolResult(
                content="\n".join(lines),
                data={
                    "query": params.query,
                    "kb_id": params.kb_id,
                    "results": result_data,
                },
            )

        except Exception as e:
            logger.error("kb_search_error", error=str(e), kb_id=params.kb_id)
            return ToolResult.error(
                f"Knowledge base search failed: {str(e)}",
                error_code="KB_SEARCH_ERROR",
            )
