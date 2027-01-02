"""
Knowledge Base Search tool for AI agents.

Searches a knowledge base using vector similarity (RAG) to find
relevant content chunks. Uses the EmbeddingManager + ClickHouse
vector database internally.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog
from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.registry import register_tool

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager
    from model_hub.models.develop_dataset import KnowledgeBaseFile

logger = structlog.get_logger(__name__)

# How many knowledge bases an answer names, and how much of a long name.
MAX_NAMED = 10
MAX_NAME_CHARS = 80

# No distance tells an answer from other text, so the closest pieces are always
# shown and the reader decides. Measured on ten documents (manuals, price lists,
# tables, contracts, short rows; English and German): the piece with the answer to
# 56 questions lies at 0.27 to 1.03, the closest piece for 20 questions without an
# answer at 0.56 to 1.09. A limit of 0.25 hid nearly every answer. The store wants
# a limit; a cosine distance is never larger than this one.
ANY_DISTANCE = 2.0

CLOSEST_PIECES = (
    "These are the closest pieces of this knowledge base, the nearest first. Close does "
    "not mean that they hold the answer: read them, and name this knowledge base as a "
    "source only for what they say. If they do not answer the question, search once more "
    "with other words, in the language of the documents, and with a larger top_k. After "
    "that say that you did not find it there."
)
NOTHING_TO_READ = (
    "Nothing was read from this knowledge base: it holds no text that can be searched. "
    "Its files may still be in work, or none of them could be read. Say so, and do not "
    "name it as a source."
)
NOT_SEARCHED = (
    "This knowledge base could not be searched just now, so nothing was read from it. "
    "Say so, and do not name it as a source."
)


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


def _search_scope(context: ToolContext) -> dict[str, Any] | None:
    """The scope the caller may search in, or None when it may search nowhere.

    The arguments of ``model_hub.services.knowledge_base_scope``, the same for
    a knowledge base named by its ID and by its name. With a workspace, only
    live knowledge bases usable from that active workspace of the organization
    are visible. Without a workspace, a context sees what the organization's
    active default workspace sees when its user may use that workspace, unless
    ``context.organization_wide`` explicitly grants organization-wide scope to
    an authorized caller.
    """
    organization = getattr(context, "organization", None)
    if organization is None:
        return None
    organization_id = getattr(organization, "pk", getattr(organization, "id", None))
    if organization_id is None:
        return None

    workspace = getattr(context, "workspace", None)
    if workspace is not None:
        workspace_id = getattr(workspace, "pk", getattr(workspace, "id", None))
        if workspace_id is None:
            return None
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
        return None
    return {
        "organization_id": organization_id,
        "workspace_id": workspace_id,
        "organization_wide": organization_wide,
    }


def kb_visible_to_context(kb_id: str, context: ToolContext) -> bool:
    """Return whether the caller's organization and workspace can see the KB."""
    from model_hub.services.knowledge_base_scope import (
        KnowledgeBaseUnavailable,
        resolve_scoped_knowledge_base,
    )

    scope = _search_scope(context)
    if scope is None:
        return False
    try:
        resolve_scoped_knowledge_base(kb_id, **scope)
    except KnowledgeBaseUnavailable:
        return False
    return True


def _visible(context: ToolContext, **named: str) -> QuerySet[KnowledgeBaseFile] | None:
    """The knowledge bases in the caller's scope that fit ``named``, newest first."""
    from model_hub.services.knowledge_base_scope import knowledge_base_files_for_scope

    scope = _search_scope(context)
    if scope is None:
        return None
    visible: QuerySet[KnowledgeBaseFile] = knowledge_base_files_for_scope(
        **scope
    ).filter(**named)
    return visible.order_by("-created_at")


def knowledge_bases_named(
    name: str, context: ToolContext
) -> tuple[list[KnowledgeBaseFile], int]:
    """The newest knowledge bases called ``name`` among those the caller can see,
    and how many there are.

    One that is written exactly like ``name`` goes before one that differs in
    upper and lower case only.
    """
    name = name.strip()
    for match in ({"name": name}, {"name__iexact": name}) if name else ():
        found = _visible(context, **match)
        if found is not None and (total := found.count()):
            return list(found[:MAX_NAMED]), total
    return [], 0


def _shown(name: str) -> str:
    name = " ".join(name.split()).replace("`", "'")
    return name if len(name) <= MAX_NAME_CHARS else name[:MAX_NAME_CHARS] + "..."


def _which_one(
    params: KBSearchInput, found: list[KnowledgeBaseFile], total: int
) -> ToolResult:
    """Several knowledge bases have the name: name them, the user decides."""
    matches = [
        {
            "id": str(kb.pk),
            "name": _shown(kb.name),
            "created_at": kb.created_at.strftime("%Y-%m-%d %H:%M UTC"),
            "files": kb.files.filter(deleted=False).count(),
        }
        for kb in found
    ]
    lines = [
        f"- {kb['name']}: ID `{kb['id']}`, created {kb['created_at']}, "
        f"{kb['files']} file(s)"
        for kb in matches
    ]
    if total > len(found):
        lines.append(f"- and {total - len(found)} older one(s) with this name")
    return ToolResult(
        content=(
            f"Nothing was searched: {total} knowledge bases are called "
            f"`{_shown(params.kb_id)}`.\n"
            + "\n".join(lines)
            + "\n\nAsk the user which one they mean, then search again with its ID."
        ),
        data={
            "query": params.query,
            "kb_id": None,
            "results": [],
            "matches": matches,
            "total_matches": total,
        },
    )


def _none_found(params: KBSearchInput, context: ToolContext) -> ToolResult:
    """No such ID or name here: say which knowledge bases there are instead."""
    visible = _visible(context)
    newest = visible[:MAX_NAMED] if visible is not None else ()
    others = [f"`{_shown(kb.name)}`" for kb in newest]
    content = (
        f"**Not Found:** No knowledge base with the ID or the name "
        f"`{_shown(params.kb_id)}` was found in this workspace."
    )
    if others:
        content += f" The newest ones here are: {', '.join(others)}."
    return ToolResult(content=content, is_error=True, error_code="NOT_FOUND")


def _holds_text(manager: EmbeddingManager, kb_id: str) -> bool:
    """Whether the knowledge base has pieces that a search can show."""
    [[pieces]] = manager.db_client.execute_read(
        "SELECT count() FROM syn WHERE eval_id = %(kb_id)s AND deleted = 0",
        {"kb_id": kb_id},
    )
    return bool(pieces)


class KBSearchInput(PydanticBaseModel):
    query: str = Field(
        description="Search query to find relevant content in the knowledge base"
    )
    kb_id: str = Field(
        description="Knowledge base to search in: its ID, or its name if you have no ID"
    )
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
        "Returns the text chunks that are closest in meaning, whether or not they "
        "answer the query. "
        "Use this to find specific information from uploaded documents, "
        "PDFs, or other knowledge sources."
    )
    category = "web"
    input_model = KBSearchInput

    def execute(self, params: KBSearchInput, context: ToolContext) -> ToolResult:
        try:
            kb_id = params.kb_id
            if not kb_visible_to_context(kb_id, context):
                found, total = knowledge_bases_named(kb_id, context)
                if not found:
                    return _none_found(params, context)
                if len(found) > 1:
                    return _which_one(params, found, total)
                kb_id = str(found[0].pk)

            from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager

            manager = EmbeddingManager()

            results = manager.retrieve_rag_based_examples(
                query=params.query,
                table_name="syn",
                eval_id=kb_id,
                meta_data_col="chunk_text",
                input_type="text",
                top_k=params.top_k,
                threshold=ANY_DISTANCE,
                filter_by={"organization_id": str(context.organization_id)},
            )

            if not results and _holds_text(manager, kb_id):
                # Every piece is near enough, so this search failed: the retrieval
                # logs its errors and then returns as if it had found nothing.
                raise RuntimeError("No piece came back from a base that has some")
            if not results:
                return ToolResult(
                    content=NOTHING_TO_READ,
                    data={"query": params.query, "kb_id": kb_id, "results": []},
                )

            # Format results for LLM consumption
            lines = [
                f"## Knowledge Base Results for: {params.query}\n\n{CLOSEST_PIECES}\n"
            ]
            result_data = []

            for i, result in enumerate(results, 1):
                # Extract chunk text and metadata from result
                if isinstance(result, dict):
                    chunk_text = result.get("chunk_text", result.get("text", ""))
                    metadata = result.get("metadata", {})
                    # The store calls the distance "similarity": 0 is the best.
                    score = result.get("score", 1 - result.get("similarity", 1))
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

                lines.append(f"### Piece {i}")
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
                    content=NOTHING_TO_READ,
                    data={"query": params.query, "kb_id": kb_id, "results": []},
                )

            return ToolResult(
                content="\n".join(lines),
                data={
                    "query": params.query,
                    "kb_id": kb_id,
                    "results": result_data,
                },
            )

        except Exception as e:
            logger.error("kb_search_error", error=str(e), kb_id=params.kb_id)
            return ToolResult.error(NOT_SEARCHED, error_code="KB_SEARCH_ERROR")
