import json

import structlog
from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.registry import register_tool
from ai_tools.tools.docs._proxy import call_docs_agent

logger = structlog.get_logger(__name__)

DOCS_BASE = "https://docs.futureagi.com"


class SearchDocsInput(PydanticBaseModel):
    query: str = Field(description="Search query for the Future AGI documentation")
    limit: int = Field(default=5, description="Maximum number of results to return")


def _doc_url(path: str) -> str:
    """Build a page's canonical URL, which has exactly one ``/docs/`` prefix.

    Accepts source paths (``docs/cookbook/ai-sdr.mdx``) and relative paths
    (``cookbook/ai-sdr``). ``.mdx`` is removed only as a file suffix.
    """
    page = path.strip().strip("/")
    if page.endswith(".mdx"):
        page = page[: -len(".mdx")].rstrip("/")
    if page == "docs":
        page = ""
    elif page.startswith("docs/"):
        page = page[len("docs/") :]
    return f"{DOCS_BASE}/docs/{page}" if page else f"{DOCS_BASE}/docs"


def _format_results(raw: str) -> str | None:
    """Convert raw JSON results into clean markdown for the LLM.

    Returns None for JSON that has no ``results`` list, so the caller can
    report it as a failure instead of as a search with no matches.
    """
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        # Already markdown or plain text
        return raw

    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return None
    results = data["results"]
    if not results:
        return "No documentation pages found for this query."

    lines = [f"## Documentation Results ({len(results)} pages)\n"]
    for i, r in enumerate(results, 1):
        title = r.get("title", "Untitled")
        path = r.get("path", "")
        heading = r.get("heading", "")
        snippet = r.get("snippet", "")
        url = _doc_url(path) if path else ""

        lines.append(f"### {i}. {title}")
        if heading and heading != title:
            lines.append(f"**Section:** {heading}")
        if url:
            lines.append(f"**Link:** {url}")
        if snippet:
            # Clean up snippet — remove excess newlines
            clean = snippet.replace("\\n", "\n").strip()
            # Take first ~300 chars
            if len(clean) > 300:
                clean = clean[:297] + "..."
            lines.append(f"\n{clean}\n")

    return "\n".join(lines)


@register_tool
class SearchDocsTool(BaseTool):
    uses_database = False
    name = "search_docs"
    description = (
        "Search the Future AGI documentation for answers about platform "
        "features, setup guides, API references, and best practices. "
        "Use this when users ask 'how do I...', 'what is...', or any "
        "product question."
    )
    category = "docs"
    input_model = SearchDocsInput

    def execute(self, params: SearchDocsInput, context: ToolContext) -> ToolResult:
        try:
            result = call_docs_agent(
                "search_docs",
                {"query": params.query, "limit": params.limit},
            )
            if result is None:
                return ToolResult(
                    content=(
                        "Documentation search is currently unavailable. "
                        "Please try again later or visit https://docs.futureagi.com"
                    ),
                    is_error=True,
                    error_code="SERVICE_UNAVAILABLE",
                )
            formatted = _format_results(result)
            if formatted is None:
                return ToolResult(
                    content=(
                        "Documentation search returned an unexpected reply. "
                        "Visit https://docs.futureagi.com for help."
                    ),
                    is_error=True,
                    error_code="UPSTREAM_ERROR",
                )
            return ToolResult(content=formatted, data={"source": "docs-agent"})
        except Exception as e:
            logger.error("search_docs_error", error=str(e))
            return ToolResult(
                content=(
                    f"Documentation search failed: {e}. "
                    "Visit https://docs.futureagi.com for help."
                ),
                is_error=True,
            )
