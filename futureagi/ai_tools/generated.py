"""Expose the OpenAPI-generated MCP tool catalog to in-process AI callers.

Falcon and the tool discovery endpoint read tools from ``ai_tools.registry``.
Each catalog entry in ``mcp_server`` is wrapped as a ``BaseTool`` here so those
callers get exactly the same tools, schemas, and Django API execution path as
external MCP clients, without an HTTP round-trip.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any
from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel

from ai_tools import error_codes
from ai_tools.base import BaseTool, EmptyInput, ToolContext, ToolResult
from ai_tools.formatting import format_role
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


def _known_role(role: Any) -> Any:
    """A role as whoami's content shows it: a known role value or ``custom``."""
    return None if role is None else format_role(role)


# The account lookups Falcon treats as account reads (see
# ``BaseTool.first_party_output``), and the only fields of their API results
# that reach the model: ids, emails, roles, levels, statuses, timestamps,
# booleans and counts, the organization's names and the workspace's ``name``
# (only organization admins set these; Falcon's own tools that write a
# workspace name, create_workspace and update_workspace, are withheld once a
# turn carries outside content: ``BaseTool.replays_into_assistant``), and in
# whoami the person's own name. A role is shown only if it is a known role
# value, as anywhere in a member tool's content (``format_role``). Text other
# members write is left out: the workspace's display name and description (a
# workspace admin can change them), its creator's display name, and the
# person's own free-text job role and goals. A field added to these APIs
# later, such as admins' display names, is left out until it is listed here.
# ``True`` keeps a plain value (text, number, boolean, null, id or timestamp);
# a function keeps what it returns for the value; a nested dict keeps those
# fields of an object, or of each object in a list. ToolResult.data keeps the
# whole result.
_WHOAMI_FIELDS: dict[str, Any] = {
    "id": True,
    "email": True,
    "name": True,
    "organization_role": _known_role,
    "status": True,
    "created_at": True,
    "organization": {
        "id": True,
        "name": True,
        "display_name": True,
        "ws_enabled": True,
    },
    "ws_enabled": True,
    "requires_org_setup": True,
    "restrict_simulate_to_environments": True,
    "default_workspace_id": True,
    "default_workspace_name": True,
    "org_level": True,
    "ws_level": True,
    "effective_level": True,
    "has_2fa_enabled": True,
    "two_factor_methods": {"totp": True, "passkey": True},
    "org_2fa_required": True,
    "org_2fa_grace_ends_at": True,
    "get_started_completed": True,
    "onboarding_completed": True,
}
# list_workspaces and get_workspace share one view (accounts/views/workspace.py),
# where ``organization`` is the organization's name.
_WORKSPACES_FIELDS: dict[str, Any] = {
    "organization": True,
    "total": True,
    "workspaces": {
        "id": True,
        "name": True,
        "is_default": True,
        "member_count": True,
        "created_at": True,
    },
}
FIRST_PARTY_CONTENT_FIELDS: dict[str, dict[str, Any]] = {
    "whoami": _WHOAMI_FIELDS,
    "list_workspaces": _WORKSPACES_FIELDS,
    "get_workspace": _WORKSPACES_FIELDS,
}
# Every other catalog tool's result counts as outside content in Falcon.
FIRST_PARTY_OUTPUT_TOOLS = frozenset(FIRST_PARTY_CONTENT_FIELDS)
# Catalog tools that store text a model reads again later
# (see ``BaseTool.persists_text``).
PERSISTS_TEXT_TOOLS = frozenset(
    {
        "create_prompt_template",
        "update_prompt_template",
        # Saves a replaced prompt_config into the version it runs.
        "run_prompt",
        "create_eval_template",
        "update_eval_template",
        "add_dataset_prompt",
        "update_dataset_prompt",
        # Saves the prompt messages an experiment runs.
        "create_experiment",
        "create_agent",
        "update_agent",
        "change_agent_version",
        "create_environment_build",
        "create_environment_actor",
        "update_environment_actor",
        "amend_environment_scenarios",
        "create_environment_agent_version",
        # Save an agent's code and settings, a coding agent's changed files
        # (a candidate version that can be shipped), and imported transcripts
        # with the scenarios drafted from them.
        "connect_agent",
        "submit_epoch_attempt",
        "create_evidence_import",
        "add_evidence_import_cases",
        "update_skill_tags",
        "publish_skill",
        "set_skill_label",
    }
)
# Those of them whose saved text Falcon puts back into its own prompts
# (see ``BaseTool.replays_into_assistant``): a skill, and the label that picks
# which version of a skill is loaded.
REPLAYS_INTO_ASSISTANT_TOOLS = frozenset({"publish_skill", "set_skill_label"})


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
        self.first_party_output = generated.name in FIRST_PARTY_OUTPUT_TOOLS
        self.persists_text = generated.name in PERSISTS_TEXT_TOOLS
        self.replays_into_assistant = generated.name in REPLAYS_INTO_ASSISTANT_TOOLS

    @property
    def input_schema(self) -> dict:
        return self.generated.input_schema

    @property
    def annotations(self) -> dict:
        return self.generated.annotations

    @property
    def is_read_only(self) -> bool:
        return bool(self.generated.annotations.get("readOnlyHint"))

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
        fields = FIRST_PARTY_CONTENT_FIELDS.get(self.name)
        shown = result if fields is None else keep_fields(result, fields)
        return ToolResult(
            content=render_result(shown),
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


# The values ``keep_fields`` keeps for a field listed as ``True``. Which text
# reaches the model is decided by the field lists above, not by these types.
_PLAIN_VALUES = (str, int, float, bool, type(None), UUID, date)


def keep_fields(value: Any, fields: dict[str, Any]) -> Any:
    """``value`` with only ``fields`` kept, in each object of a list too.

    Anything else is left out: keys not listed, an object or list where a
    plain value is listed, and a plain value where an object is listed. A
    field listed with a function keeps what the function returns for it.
    """
    if isinstance(value, list):
        return [keep_fields(item, fields) for item in value]
    if not isinstance(value, dict):
        return {}
    kept: dict[str, Any] = {}
    for key, rule in fields.items():
        if key not in value:
            continue
        item = value[key]
        if callable(rule):
            kept[key] = rule(item)
        elif isinstance(rule, dict):
            if isinstance(item, dict | list):
                kept[key] = keep_fields(item, rule)
            elif item is None:
                kept[key] = None
        elif isinstance(item, _PLAIN_VALUES):
            kept[key] = item
    return kept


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
        if not _route_is_mounted(generated.request.get("path", "")):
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
