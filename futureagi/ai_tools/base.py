from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import wraps
from typing import TYPE_CHECKING, Any, ClassVar, Optional
from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel

from tracer.services.falcon_background_analysis import (
    BackgroundAnalysisUnavailable,
    require_background_analysis_ready,
)

if TYPE_CHECKING:
    from accounts.saml_credential import SamlCredential

logger = logging.getLogger(__name__)


class EmptyInput(PydanticBaseModel):
    """Input model for tools that take no parameters."""

    pass


@dataclass(frozen=True, kw_only=True)
class BackgroundExecutionScope:
    """Legacy constructor shape. Its presence refuses execution; it is not a grant."""

    org_id: UUID
    workspace_id: UUID
    project_id: UUID
    assigned_trace_id: str
    initiating_user_id: UUID
    analysis_attempt_id: UUID
    auth_scope: SamlCredential = field(repr=False)


@dataclass
class ToolContext:
    """Context injected into every tool call.

    Carries the authenticated user, organization, and workspace.
    Created from the request in the transport layer (MCP or AI Assistant).
    """

    user: Any  # accounts.models.User
    organization: Any  # accounts.models.Organization
    workspace: Any  # accounts.models.Workspace
    # Compatibility fields, never model-supplied tool arguments.
    project: Any = None  # tracer.models.Project
    assigned_trace_id: str | None = None
    # An optional credential is not a background marker or an execution grant.
    auth_scope: SamlCredential | None = field(default=None, kw_only=True, repr=False)
    background_execution_scope: BackgroundExecutionScope | None = field(
        default=None, kw_only=True
    )

    def require_foreground_execution(self) -> None:
        # An assignment (even without its captured credential) is not an
        # interactive request. Do not infer assignment from ordinary foreground fields.
        if (
            self.background_execution_scope is not None
            or self.assigned_trace_id is not None
        ):
            require_background_analysis_ready()

    @property
    def user_id(self):
        return self.user.id

    @property
    def organization_id(self):
        return self.organization.id

    @property
    def workspace_id(self):
        return self.workspace.id


@dataclass
class ToolResult:
    """Result returned by every tool execution.

    content: Markdown-formatted string optimized for LLM consumption.
    data: Optional structured data dict (for programmatic use).
    is_error: Whether this result represents an error.
    error_code: Optional structured error code (e.g. NOT_FOUND, VALIDATION_ERROR).
    """

    content: str
    data: Optional[dict] = None
    is_error: bool = False
    error_code: Optional[str] = None

    @classmethod
    def error(
        cls,
        message: str,
        data: Optional[dict] = None,
        error_code: Optional[str] = None,
    ) -> ToolResult:
        return cls(
            content=f"**Error:** {message}",
            data=data,
            is_error=True,
            error_code=error_code or "INTERNAL_ERROR",
        )

    @classmethod
    def background_refusal(cls, context: ToolContext) -> ToolResult | None:
        try:
            context.require_foreground_execution()
        except BackgroundAnalysisUnavailable as exc:
            return cls.error(str(exc), error_code=exc.code)
        return None

    @classmethod
    def not_found(cls, entity_type: str, entity_id: str) -> ToolResult:
        return cls(
            content=f"**Not Found:** {entity_type} with ID `{entity_id}` was not found in this workspace.",
            is_error=True,
            error_code="NOT_FOUND",
        )

    @classmethod
    def permission_denied(cls, message: str) -> ToolResult:
        return cls(
            content=f"**Permission Denied:** {message}",
            is_error=True,
            error_code="PERMISSION_DENIED",
        )

    @classmethod
    def feature_unavailable(cls, feature: str) -> ToolResult:
        return cls(
            content=(
                f"**Feature Unavailable:** `{feature}` is not available on "
                f"your current plan. Upgrade to access it."
            ),
            data={"feature": feature, "upgrade_required": True},
            is_error=True,
            error_code="ENTITLEMENT_DENIED",
        )

    @classmethod
    def validation_error(cls, message: str) -> ToolResult:
        return cls(
            content=f"**Validation Error:** {message}",
            is_error=True,
            error_code="VALIDATION_ERROR",
        )


def _guard_native_execute(
    implementation: Callable[[BaseTool, PydanticBaseModel, ToolContext], ToolResult],
) -> Callable[[BaseTool, PydanticBaseModel, ToolContext], ToolResult]:
    @wraps(implementation)
    def execute(
        self: BaseTool, params: PydanticBaseModel, context: ToolContext
    ) -> ToolResult:
        refusal = ToolResult.background_refusal(context)
        if refusal is not None:
            return refusal
        return implementation(self, params, context)

    return execute


class BaseTool(ABC):
    """Abstract base class for all AI tools.

    Subclasses must define:
    - name: unique tool identifier (snake_case)
    - description: what the tool does (shown to LLMs)
    - category: tool group (context, evaluations, datasets, tracing, etc.)
    - input_model: Pydantic model for input validation
    - execute(): the actual tool logic
    """

    name: str
    description: str
    category: str
    input_model: ClassVar[type[PydanticBaseModel]] = EmptyInput
    # True for tools that change who has access to the organization: inviting,
    # adding, removing or deactivating members, changing roles or levels,
    # creating, enabling or revoking keys or tokens, connecting integrations.
    # Falcon neither offers nor runs them in a turn that carries outside content
    # (ee/falcon_ai/outside_content.py).
    grants_access: ClassVar[bool] = False
    # True only when the text this tool sends to the model (ToolResult.content,
    # error messages included; Falcon does not send ToolResult.data) holds no
    # free text that anyone other than the person in the chat can write. Ids,
    # emails, roles, levels, statuses, timestamps and key prefixes are fine,
    # and so are the call's own arguments echoed back. Display names, API key
    # names, descriptions and invite messages are not: other members write
    # them. A tool that shows them leaves this False, or keeps them out of its
    # content. The account lookups whoami, list_workspaces and get_workspace
    # are treated as account reads: their content keeps only listed fields,
    # with the workspace and organization names that only organization admins
    # set (ai_tools/generated.py, FIRST_PARTY_CONTENT_FIELDS). A tool that
    # writes one of those fields is ``replays_into_assistant``, unless it
    # already ``grants_access``. Roles are shown only as known role values
    # (ai_tools.formatting.format_role). Every other tool's result counts as
    # outside content: once one has returned, Falcon withholds the
    # access-granting tools for the rest of the turn. Keep this list short;
    # a plain bool so catalog tools can set it per instance.
    first_party_output: bool = False
    # True for tools that store text a model reads again later (memories,
    # skills, workspace names, prompt and eval templates, dataset prompts,
    # agent code and settings, imported transcripts, alert rules). Falcon
    # withholds them for the rest of a turn once it carries outside content
    # from beyond the workspace: an attached file, a fetched page, connector
    # tools on offer or called by name, or a result from a tool with
    # ``external_output``.
    persists_text: bool = False
    # True for the text-saving tools whose saved text Falcon puts back into
    # its own prompts (memories, skills and the label that picks a skill's
    # version) or shows the model as account data (workspace names, which
    # create_workspace and update_workspace write). Set together with
    # ``persists_text``. Falcon also withholds them once any tool result that
    # is not ``first_party_output`` has returned, including reads of the
    # workspace's own traces and datasets.
    replays_into_assistant: bool = False
    # True for tools whose result comes from outside the workspace: connector
    # (MCP) tools and web search or page fetches. After such a result Falcon
    # withholds every ``persists_text`` tool for the rest of the turn.
    external_output: bool = False

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Native callers can invoke a concrete execute() without run(). Guard
        # that boundary too, without changing the foreground tool implementations.
        method_name = "execute"
        implementation = cls.__dict__.get(method_name)
        if implementation is not None:
            setattr(cls, method_name, _guard_native_execute(implementation))

    @abstractmethod
    def execute(self, params: PydanticBaseModel, context: ToolContext) -> ToolResult:
        """Execute the tool with validated params and context."""
        ...

    @property
    def input_schema(self) -> dict:
        """Return JSON Schema for the input model."""
        return self.input_model.model_json_schema()

    def run(self, raw_params: dict | None, context: ToolContext) -> ToolResult:
        """Validate input, execute tool, and handle errors.

        This is the public entry point. Transport layers call this.
        Sets the per-request workspace/organization context via ContextVars
        so that BaseModel managers, AutoWorkspaceField, and queryset scoping
        work correctly without touching django.conf.settings.
        """
        refusal = ToolResult.background_refusal(context)
        if refusal is not None:
            return refusal

        from tfc.middleware.workspace_context import workspace_context

        try:
            cleaned = self._clean_params(raw_params or {})
            params = self.input_model.model_validate(cleaned)
        except Exception as e:
            # Include the expected schema so the LLM can self-correct
            schema = self.input_schema
            required = schema.get("required", [])
            props = schema.get("properties", {})
            # Build a compact schema hint
            fields = []
            for name, spec in props.items():
                typ = spec.get("type", "string")
                desc = spec.get("description", "")[:60]
                req = " (REQUIRED)" if name in required else ""
                fields.append(f"  - {name}: {typ}{req} — {desc}")
            schema_hint = "\n".join(fields[:10])
            return ToolResult.error(
                f"Invalid parameters: {e}\n\nExpected schema:\n{schema_hint}\n\nYou sent: {raw_params}",
                error_code="VALIDATION_ERROR",
            )

        try:
            with workspace_context(
                workspace=context.workspace,
                organization=context.organization,
                user=context.user,
            ):
                return self.execute(params, context)
        except Exception as e:
            from ai_tools.error_codes import code_from_exception

            logger.exception(f"Tool {self.name} failed: {e}")
            return ToolResult.error(
                f"Tool execution failed: {e}",
                error_code=code_from_exception(e),
            )

    def _clean_params(self, raw_params: dict) -> dict:
        """Pre-process tool parameters to handle common LLM quirks.

        LLMs sometimes send stringified JSON for list/dict fields.
        Preserve literal text when the field's schema accepts strings.
        """
        import json

        properties = self.input_schema.get("properties", {})
        cleaned = {}
        for key, value in raw_params.items():
            schema = properties.get(key, {})
            accepts_string = schema.get("type") == "string" or any(
                variant.get("type") == "string" for variant in schema.get("anyOf", [])
            )
            if (
                not accepts_string
                and isinstance(value, str)
                and value.strip().startswith(("[", "{"))
            ):
                try:
                    cleaned[key] = json.loads(value)
                except (json.JSONDecodeError, ValueError):
                    cleaned[key] = value
            else:
                cleaned[key] = value
        return cleaned

    def to_dict(self) -> dict:
        """Serialize tool metadata for discovery endpoints."""
        return {
            "name": self.name,
            "description": self.description,
            "category": self.category,
            "input_schema": self.input_schema,
        }
