import structlog
from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.registry import register_tool
from ai_tools.tools.docs._proxy import call_docs_agent
from ai_tools.tools.docs._public_docs import DOCS_HOST, find_public_pages

logger = structlog.get_logger(__name__)


class AskDocsInput(PydanticBaseModel):
    question: str = Field(
        description="Question about Future AGI platform features, setup, or usage"
    )


@register_tool
class AskDocsTool(BaseTool):
    uses_database = False
    name = "ask_docs"
    description = (
        "Ask a question about the Future AGI platform. Returns an answer from "
        "the documentation with its sources or, on an install without a "
        "documentation service, the pages that fit best: read them with "
        "get_docs_page before you answer."
    )
    category = "docs"
    input_model = AskDocsInput

    def execute(self, params: AskDocsInput, context: ToolContext) -> ToolResult:
        try:
            result = call_docs_agent(
                "ask_docs",
                {"question": params.question},
            )
            if result is None:
                return find_public_pages(params.question, limit=10)
            return ToolResult(content=result, data={"source": "docs-agent"})
        except Exception as e:
            logger.error("ask_docs_error", error=str(e))
            return ToolResult(
                content=(
                    f"Documentation query failed: {e}. Visit {DOCS_HOST} for help."
                ),
                is_error=True,
            )
