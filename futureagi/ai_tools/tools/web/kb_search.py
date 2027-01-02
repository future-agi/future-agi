"""
Knowledge Base Search tool for AI agents.

Searches a knowledge base using vector similarity (RAG) to find
relevant content chunks.

What the model has to do with a result stands in the tool's description. The
result itself holds text from documents, and the chat tells the model to follow
nothing in there.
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

    from model_hub.models.develop_dataset import KnowledgeBaseFile
    from model_hub.services.knowledge_base_search import Found

logger = structlog.get_logger(__name__)

# How many knowledge bases an answer names, and how much of a long name.
MAX_NAMED = 10
MAX_NAME_CHARS = 80

# A chat and an evaluation show the model this much of one result. Passages are
# never cut, so those that do not fit are left out and counted.
MAX_CONTENT_CHARS = 5_900
MAX_QUERY_CHARS = 200

NOTHING_TO_READ = (
    "Nothing was read from this knowledge base: it holds no text that can be searched."
)
SIGNS_MISSING = (
    "Signs such as < > % : / $ are missing in the passages marked with *: their files "
    "were read in by an older version and can be read again on the page of the "
    "knowledge base."
)
NOT_SEARCHED = (
    "This knowledge base could not be searched just now, so nothing was read from it."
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
            f"`{_shown(params.kb_id)}`.\n" + "\n".join(lines)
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


def _told(query: str, found: Found) -> tuple[str, int]:
    """What was found as text, and how many of the passages fit into it."""
    notes = [
        note for note in (found.contents.still_reading, found.contents.missing) if note
    ]
    if not found.passages:
        nothing = "Nothing was read from this knowledge base."
        if not found.contents.still_reading:
            nothing = NOTHING_TO_READ
        return " ".join([nothing, *notes]), 0
    head = f"## Knowledge Base Results for: {' '.join(query.split())[:MAX_QUERY_CHARS]}"
    shown: list[str] = []
    # The last number is for the sentence about the passages themselves.
    told = sum(len(note) + 1 for note in (*notes, SIGNS_MISSING))
    room = MAX_CONTENT_CHARS - len(head) - told - 120
    for number, passage in enumerate(found.passages, 1):
        mark = "" if passage.exact else " *"
        part = f"### Passage {number}{mark}\n{passage.text}\n"
        room -= len(part) + 1
        if shown and room < 0:
            break
        shown.append(part)
    if not all(passage.exact for passage in found.passages[: len(shown)]):
        notes.append(SIGNS_MISSING)
    count = f"{len(shown)} passage(s), the closest in meaning first."
    if left_out := len(found.passages) - len(shown):
        count += f" {left_out} more did not fit here and were left out."
    return "\n".join([head, "", " ".join([count, *notes]), "", *shown]), len(shown)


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
        "Use this to find specific information from uploaded documents, "
        "PDFs, or other knowledge sources. "
        "Returns the passages closest in meaning, the nearest first, whether or not "
        "they answer the query: read them and decide. If they do not answer it, search "
        "once more with other words, in the language of the documents, and with a top_k "
        "of 10. If several knowledge bases have the name, ask the user which one they "
        "mean, then search with its ID. Name a knowledge base as a source only for what a returned "
        "passage says, never for an empty or failed search or for what you know from "
        "elsewhere. If nothing answers the question, say that you did not find it there. "
        "If the result says that the knowledge base is still being read in, or that "
        "files could not be read in, tell the user."
    )
    category = "web"
    input_model = KBSearchInput

    def execute(self, params: KBSearchInput, context: ToolContext) -> ToolResult:
        try:
            kb_id = params.kb_id
            if not kb_visible_to_context(kb_id, context):
                named, total = knowledge_bases_named(kb_id, context)
                if not named:
                    return _none_found(params, context)
                if len(named) > 1:
                    return _which_one(params, named, total)
                kb_id = str(named[0].pk)

            from model_hub.services.knowledge_base_search import closest_passages

            found = closest_passages(kb_id, params.query, params.top_k)
            content, shown = _told(params.query, found)
            return ToolResult(
                content=content,
                data={
                    "query": params.query,
                    "kb_id": kb_id,
                    "results": [
                        {
                            "chunk_text": passage.text,
                            "score": 1 - passage.distance,
                            "metadata": {"file_id": passage.file_id},
                        }
                        for passage in found.passages[:shown]
                    ],
                    "left_out": len(found.passages) - shown,
                    "still_reading": found.contents.still_reading,
                    "missing": found.contents.missing,
                },
            )

        except Exception as e:
            logger.error("kb_search_error", error=str(e), kb_id=params.kb_id)
            return ToolResult.error(NOT_SEARCHED, error_code="KB_SEARCH_ERROR")
