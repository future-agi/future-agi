from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import wraps
from typing import TYPE_CHECKING, Any, ClassVar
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
    # Set when the session's credential is bound to one organization. A plain
    # id copied from the transport, never the credential itself.
    scoped_organization_id: UUID | None = field(default=None, kw_only=True)
    # The session is one support started for the user, not the user's own sign-in.
    # None means not known: the member and key tools refuse unless it is False.
    support_session: bool | None = field(default=None, kw_only=True)
    # Explicit organization-wide scope granted by a transport (such as Falcon
    # when an org Admin/Owner connects with no active workspace). Only applies
    # when ``workspace`` is None; False keeps no-workspace contexts narrowed to
    # the organization's default workspace.
    organization_wide: bool = field(default=False, kw_only=True)
    # True only when dispatched from a live interactive Falcon AI WebSocket turn.
    interactive_falcon_socket: bool = field(default=False, kw_only=True)
    # Server-controlled per-run map {(project_id, trace_id): analysis_id} so
    # parallel submit_trace_finding calls in one turn share one analysis while
    # deliberate reruns in a new run still create separate records.
    trace_analysis_ids: dict[tuple[str, str], UUID] = field(
        default_factory=dict, kw_only=True, repr=False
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

    @property
    def is_authenticated(self) -> bool:
        """True when both user and organization are bound on this context."""
        return self.user is not None and self.organization is not None

    @classmethod
    def unauthenticated(cls) -> ToolContext:
        """Sentinel context for callers without an authenticated user/org/workspace."""
        return cls(user=None, organization=None, workspace=None)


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
    data: dict | None = None
    is_error: bool = False
    error_code: str | None = None
    one_time_display: str | None = field(default=None, repr=False)

    @classmethod
    def error(
        cls,
        message: str,
        data: dict | None = None,
        error_code: str | None = None,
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
    # Wall-clock seconds an agent gives this tool; None uses the caller default.
    timeout_seconds: ClassVar[float | None] = None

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
            from ai_tools.error_codes import public_tool_error

            logger.exception(f"Tool {self.name} failed: {e}")
            safe_msg, error_code = public_tool_error(e)
            return ToolResult.error(
                safe_msg,
                error_code=error_code,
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
