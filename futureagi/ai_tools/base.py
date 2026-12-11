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
    # Set by the Falcon agent loop for one tool call: True only when the turn
    # held no changes and had no untrusted input, so text the assistant
    # writes (workspace memory) can be trusted. Any other caller leaves it
    # False.
    assistant_input_trusted: bool = field(default=False, kw_only=True)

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
    one_time_display: Optional text shown once to the requesting user only. It
        is never sent to the model or saved with the conversation.
    """

    content: str
    data: Optional[dict] = None
    is_error: bool = False
    error_code: Optional[str] = None
    one_time_display: str | None = field(default=None, repr=False)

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

    # How the Falcon agent loop treats this tool.
    #
    # is_read_only: the tool changes nothing. Tools that do not say so are
    #   treated as changing data, so a tool that forgets the flag is held back
    #   rather than let through.
    # returns_stored_content: the result may carry text from stored records
    #   (span and trace input/output, dataset rows, documents, knowledge-base
    #   chunks, web pages, names and notes written by members). Content from
    #   stored records is treated as data: the loop wraps it in a delimited
    #   block, and once such a result has entered a turn, tools that change
    #   data are refused for the rest of that turn. Every tool counts as
    #   returning it unless its name is on ``ai_tools.content_free.
    #   CONTENT_FREE_TOOLS``; only tools on that list set this to False.
    # allowed_after_stored_content: a tool that is not read-only but may still
    #   run after stored content was read, because it only creates or updates
    #   data inside the caller's own workspace (datasets, experiments, trace
    #   findings) or its only side effect is part of reading (opening a
    #   draft). Never set it on a tool that touches users, members, roles,
    #   keys, memory, alerts, integrations or anything outside the workspace.
    # held_when_set: for a tool in that tier, the argument names that make a
    #   call do more than that (configure_dataset_evaluation's run starts an
    #   evaluation run). A call that sets any of them to a value other than
    #   None or False is held like any other change after stored content was
    #   read (ee.falcon_ai.tool_guard.changes_data).
    # held_when_url: for a tool in that tier, the argument names under which
    #   the server fetches http and https URLs it is given (add_dataset_rows'
    #   media cells). A call with any string there that is, as a whole, such a
    #   URL is held the same way.
    is_read_only: bool = False
    returns_stored_content: bool = True
    allowed_after_stored_content: bool = False
    held_when_set: tuple[str, ...] = ()
    held_when_url: tuple[str, ...] = ()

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
