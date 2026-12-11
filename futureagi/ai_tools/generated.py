"""Expose the OpenAPI-generated MCP tool catalog to in-process AI callers.

Falcon and the tool discovery endpoint read tools from ``ai_tools.registry``.
Each catalog entry in ``mcp_server`` is wrapped as a ``BaseTool`` here so those
callers get exactly the same tools, schemas, and Django API execution path as
external MCP clients, without an HTTP round-trip.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from pydantic import BaseModel as PydanticBaseModel

from ai_tools import error_codes
from ai_tools.base import BaseTool, EmptyInput, ToolContext, ToolResult
from ai_tools.content_free import CONTENT_FREE_TOOLS
from ai_tools.registry import registry as tool_registry
from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
    load_urlconf_outside_workspace,
)
from mcp_server.generated_registry import GeneratedTool, GeneratedToolRegistry
from mcp_server.generated_registry import registry as generated_registry

logger = logging.getLogger(__name__)

# Catalog groups are named after product areas; Falcon's mode routing uses the
# older category vocabulary for the areas that predate the catalog.
GROUP_TO_CATEGORY = {"observability": "tracing"}

_STATUS_TO_ERROR_CODE = {
    400: error_codes.VALIDATION_ERROR,
    401: error_codes.PERMISSION_DENIED,
    403: error_codes.PERMISSION_DENIED,
    404: error_codes.NOT_FOUND,
    413: error_codes.VALIDATION_ERROR,
    422: error_codes.VALIDATION_ERROR,
    429: error_codes.RATE_LIMITED,
    504: error_codes.TIMEOUT_ERROR,
}


def category_for_group(group: str) -> str:
    return GROUP_TO_CATEGORY.get(group, group)


# Which catalog results carry content from stored records (span and trace
# input/output, sessions, error-cluster evidence, annotation previews, gateway
# request logs, call transcripts, dataset rows, SQL results, dashboard values,
# and the names and notes members write). The Falcon loop treats that content
# as data (see ai_tools.base).
#
# Fail closed: every catalog tool, read or write, counts as returning stored
# content unless it is on ai_tools.content_free.CONTENT_FREE_TOOLS, the one
# list shared with native tools. A new catalog tool therefore arms the hold
# until someone reviews its output and adds it there.
def catalog_returns_stored_content(name: str) -> bool:
    """Whether a catalog tool's result counts as content from stored records."""
    return name not in CONTENT_FREE_TOOLS


# Catalog tools hinted as writes whose only side effect is part of reading:
# get_prompt_template opens the workbench draft, and get_annotation_item_detail
# can hold an editing reservation. They may still run after stored content was
# read in a turn.
READS_WITH_SIDE_EFFECTS = frozenset(
    {
        "get_prompt_template",
        "get_annotation_item_detail",
    }
)

# Catalog writes that only create or update data inside the caller's own
# workspace: datasets, dataset evaluation setup, annotations and dashboards.
# Skill flows read stored records and then write these in the same turn, so
# they may still run after stored content was read. Nothing here touches
# users, members, roles, keys, memory, alerts, integrations or anything
# outside the workspace, nothing changes a prompt that an application may be
# serving, and nothing is marked openWorldHint (calls models or services
# outside the platform): run_dataset_evals, create_experiment and
# create_optimization_run are held like other writes. GeneratedAPITool also
# refuses the tier to any openWorldHint tool, whatever this list says. A call
# that sets one of the tool's HELD_WHEN_SET arguments, or carries an http or
# https URL under one of its HELD_WHEN_URL arguments, is held all the same.
IN_WORKSPACE_WRITES = frozenset(
    {
        # build-dataset
        "create_dataset",
        "create_dataset_column",
        "add_dataset_rows",
        # run-evaluations: setup may still run; setup with run set is held
        # like running them (HELD_WHEN_SET)
        "configure_dataset_evaluation",
        # annotations
        "submit_annotation",
        "complete_annotation_item",
        # dashboards: the documented flow queries metrics (stored content,
        # since breakdowns carry attribute values) and then saves the dashboard
        "create_dashboard",
        "create_dashboard_widget",
        "update_dashboard",
        "update_dashboard_widget",
    }
)

# Tools in IN_WORKSPACE_WRITES that do more than in-workspace setup when one
# of these arguments is set. configure_dataset_evaluation with run set also
# starts the evaluation run, which calls models, so after stored content was
# read that call is held like run_dataset_evals. The tool keeps the tier for
# calls that leave every listed argument out, None or False; any other value,
# "false", 0 and "" included, holds the call (ee.falcon_ai.tool_guard.
# changes_data).
HELD_WHEN_SET: dict[str, tuple[str, ...]] = {
    "configure_dataset_evaluation": ("run",),
}

# Tools in IN_WORKSPACE_WRITES whose server fetches http and https URLs it is
# given: add_dataset_rows downloads an image, audio or document cell value
# that is such a URL into storage, from whichever host it names. The argument
# names under which any string that is, as a whole, an http or https URL (at
# any depth of lists and object values) makes the call hold after stored
# content was read. Text that only mentions a URL, data: URIs and other
# values keep the tier (ee.falcon_ai.tool_guard.changes_data).
HELD_WHEN_URL: dict[str, tuple[str, ...]] = {
    "add_dataset_rows": ("rows",),
}


class GeneratedAPITool(BaseTool):
    """A catalog tool executed through ``DjangoAPIExecutor``.

    Validation uses the generated JSON schema directly rather than a Pydantic
    model, so the LLM sees the same contract as MCP clients.
    """

    input_model = EmptyInput

    def __init__(self, generated: GeneratedTool, executor: DjangoAPIExecutor):
        self.generated = generated
        self._executor = executor
        self.name = generated.name
        self.description = generated.description
        self.category = category_for_group(generated.group)
        annotations = getattr(generated, "annotations", None) or {}
        self.is_read_only = bool(annotations.get("readOnlyHint"))
        self.returns_stored_content = catalog_returns_stored_content(generated.name)
        # A tool that reaches models or services outside the platform never
        # runs after stored content was read, whichever list names it.
        open_world = annotations.get("openWorldHint") is True
        self.allowed_after_stored_content = not open_world and (
            generated.name in READS_WITH_SIDE_EFFECTS
            or generated.name in IN_WORKSPACE_WRITES
        )
        # Arguments that make one call of a tool in that tier hold anyway.
        self.held_when_set = HELD_WHEN_SET.get(generated.name, ())
        self.held_when_url = HELD_WHEN_URL.get(generated.name, ())

    @property
    def input_schema(self) -> dict:
        return self.generated.input_schema

    @property
    def annotations(self) -> dict:
        return self.generated.annotations

    def run(self, raw_params: dict | None, context: ToolContext) -> ToolResult:
        refusal = ToolResult.background_refusal(context)
        if refusal is not None:
            return refusal
        return self._invoke(self._coerce_params(raw_params or {}), context)

    def execute(
        self, params: PydanticBaseModel | dict, context: ToolContext
    ) -> ToolResult:
        if isinstance(params, PydanticBaseModel):
            params = params.model_dump(exclude_none=True)
        return self._invoke(dict(params or {}), context)

    def _invoke(self, arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        _ensure_urlconf_loaded_once()
        request_context = MCPRequestContext(
            user=context.user,
            organization=context.organization,
            workspace=context.workspace,
        )
        try:
            result = self._executor.execute_sync(
                self.generated, arguments, request_context
            )
        except APIExecutionError as exc:
            data = exc.data if isinstance(exc.data, dict) else None
            return ToolResult.error(
                str(exc),
                data=data,
                error_code=_STATUS_TO_ERROR_CODE.get(
                    exc.status_code, error_codes.INTERNAL_ERROR
                ),
            )
        except Exception as exc:
            from ai_tools.error_codes import code_from_exception

            logger.exception("Generated tool %s failed: %s", self.name, exc)
            return ToolResult.error(
                f"Tool execution failed: {exc}",
                error_code=code_from_exception(exc),
            )
        return ToolResult(
            content=render_result(result),
            data=result if isinstance(result, dict) else {"result": result},
        )

    def _coerce_params(self, raw_params: dict[str, Any]) -> dict[str, Any]:
        """Parse stringified JSON only where the schema expects a structure.

        LLMs often send ``"[1, 2]"`` for array fields. Free-text string fields
        that happen to start with a bracket must be left alone.
        """
        properties = self.generated.input_schema.get("properties", {})
        cleaned: dict[str, Any] = {}
        for key, value in raw_params.items():
            if isinstance(value, str) and _expects_structure(properties.get(key)):
                stripped = value.strip()
                if stripped.startswith(("[", "{")):
                    try:
                        cleaned[key] = json.loads(stripped)
                        continue
                    except ValueError:
                        pass
            cleaned[key] = value
        return cleaned

    def to_dict(self) -> dict:
        payload = super().to_dict()
        payload["annotations"] = self.generated.annotations
        return payload


_urlconf_loaded = False


def _ensure_urlconf_loaded_once() -> None:
    """Import view modules with no tenant bound before the first API call.

    Falcon binds the caller's workspace around every tool call. If that were
    the first URLconf import in the process, class-level querysets would be
    pinned to that tenant (see ``mcp_server.api_executor.ensure_urlconf_loaded``).
    """
    global _urlconf_loaded
    if _urlconf_loaded:
        return
    load_urlconf_outside_workspace()
    _urlconf_loaded = True


def _expects_structure(schema: dict | None) -> bool:
    if not isinstance(schema, dict):
        return False
    types = schema.get("type")
    if isinstance(types, str):
        types = [types]
    if types and any(t in ("object", "array") for t in types):
        return True
    for variant in schema.get("anyOf", []) or schema.get("oneOf", []) or []:
        if _expects_structure(variant):
            return True
    return False


# Falcon trims any single tool result to ContextManager.MAX_RESULT_CHARS by
# slicing the string (head + tail). On a raw API page that slice lands
# mid-record, so the model silently receives a partial list and has no way to
# tell. Stay just inside that cap instead, dropping whole items and saying how
# many were dropped, so what arrives is both complete and self-describing.
# Falcon wraps these results as content from stored records; if a page plus
# the wrapper still exceeds the cap, ee.falcon_ai.tool_guard.wrap_stored_content
# cuts it at a record boundary and says so inside the block.
RENDER_BUDGET_CHARS = 5500


def _compact(payload: Any) -> str:
    # Separators matter: json.dumps defaults to ", "/": ", which is dead weight
    # against a character budget the model never sees.
    return json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":"))


def _fit_to_budget(result: Any, budget: int) -> tuple[Any, int, int] | None:
    """Keep as many whole items of the largest list as fit.

    Returns (payload, shown, total), or None when there is no list to trim.
    """
    if isinstance(result, list):
        items: list = result

        def rebuild(kept: list) -> Any:
            return kept

    elif isinstance(result, dict):
        key = max(
            (k for k, v in result.items() if isinstance(v, list)),
            key=lambda k: len(result[k]),
            default=None,
        )
        if key is None:
            return None
        items = result[key]

        def rebuild(kept: list) -> Any:
            return {**result, key: kept}

    else:
        return None

    if not items:
        return None

    low, high, best = 0, len(items), None
    while low <= high:
        mid = (low + high) // 2
        if mid == 0:
            low = 1
            continue
        if len(_compact(rebuild(items[:mid]))) <= budget:
            best = mid
            low = mid + 1
        else:
            high = mid - 1

    # Always return at least one item: a single oversized record is still more
    # useful than an empty page, and the caller's own cap will bound it.
    shown = best or 1
    return rebuild(items[:shown]), shown, len(items)


def render_result(result: Any) -> str:
    """Serialize an API result for the model. JSON keeps field names exact."""
    if result is None:
        return "Done."

    text = _compact(result)
    if len(text) <= RENDER_BUDGET_CHARS:
        return text

    fitted = _fit_to_budget(result, RENDER_BUDGET_CHARS)
    if fitted is None:
        # Nothing list-shaped to trim; let the caller's cap handle it.
        return text

    payload, shown, total = fitted
    text = _compact(payload)
    if shown < total:
        text += (
            f"\n[showing {shown} of {total} items — narrow the filters "
            f"or fetch a specific id to see the rest]"
        )
    return text


# Route prefixes that only exist when an optional EE app is installed. The
# catalog is a static file, so a tool pointing at one of these resolves to
# nothing on an install without that app — offering it just means the model
# picks it and gets a 404 it cannot act on. `/usage/` is mounted by
# `tfc/openapi_urls.py` only under `if has_ee("ee.cloud")`.
_EE_ROUTE_PREFIXES = {"/usage/": "ee.cloud"}


def _route_is_mounted(path: str) -> bool:
    from tfc.ee_loader import has_ee

    for prefix, module in _EE_ROUTE_PREFIXES.items():
        if path.startswith(prefix):
            return has_ee(module)
    return True


def register_generated_tools(
    target=tool_registry,
    source: GeneratedToolRegistry = generated_registry,
    executor: DjangoAPIExecutor | None = None,
) -> list[GeneratedAPITool]:
    """Register every catalog tool in ``target``. Safe to call more than once."""
    executor = executor or DjangoAPIExecutor()
    registered: list[GeneratedAPITool] = []
    skipped: list[str] = []
    for generated in source.list_all():
        if generated.requires_api_key or not _route_is_mounted(
            generated.request.get("path", "")
        ):
            skipped.append(generated.name)
            continue
        tool = GeneratedAPITool(generated, executor)
        target.register(tool)
        registered.append(tool)
    if skipped:
        logger.info(
            "Skipped %d generated API tools whose routes are not mounted: %s",
            len(skipped),
            ", ".join(sorted(skipped)),
        )
    logger.debug("Registered %d generated API tools", len(registered))
    return registered
