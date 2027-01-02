import asyncio
import json
import re
import traceback
import uuid
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing
from typing import Any

import structlog
from channels.db import database_sync_to_async
from pydantic import ValidationError

from ai_tools.base import ToolContext, ToolResult
from ai_tools.registry import registry as tool_registry
from ee.agenthub.untrusted_content import data_block, neutralize
from ee.falcon_ai._compat import acts_in_organization
from ee.falcon_ai.access_change_gate import (
    MEMBER_REMOVAL_TOOLS,
    PENDING_REFUSED_ACCESS_KEY,
    build_access_change_effects,
    confirms_member_removals,
    describe_member_removal,
    effects_match,
    format_access_change_refusal,
    is_access_change_tool,
    merge_effect_lists,
    user_message_authorizes_effect,
)
from ee.falcon_ai.change_confirmation import (
    EDIT_PREFIXES,
    FOLLOW_THROUGH_NOTE,
    LABEL_CHANGES,
    ONE_ANSWER_CATEGORIES,
    ONE_TARGET_PREFIXES,
    args_digest,
    confirmation_question,
    held_call_keys,
    held_follow_ups,
    is_question,
    is_yes,
    open_request,
    workflow_tool_names,
)
from ee.falcon_ai.context_manager import (
    REPLAYED_ASSISTANT_BLOCK_LABEL,
    ContextManager,
    PromptBudgetExceededError,
    frame_tool_result,
    is_whole_read,
    summary_has_stored_content,
)
from ee.falcon_ai.llm_client import FalconLLMClient, operator_provider
from ee.falcon_ai.modes import (
    IMAGINE_TOOLS,
    chosen_focus,
    detect_mode,
    drop_unentitled_tools,
    filter_tools_for_message,
    load_tools_for_mode,
)
from ee.falcon_ai.prompt_builder import (
    REPLAYED_BLOCK_NOTICE,
    PromptBuilder,
    _is_outside_skill,
    _is_platform_builtin_skill,
)
from ee.falcon_ai.tool_scope import authenticated_tool_scope, workspace_access_allowed
from ee.falcon_ai.user_content import join_user_content
from ee.licensing.activation_client import ManagedServiceError
from mcp_server.usage_helpers import REDACTED, holds_redacted_value, redact_params

logger = structlog.get_logger(__name__)

SELF_CORRECTION_THRESHOLD = 3  # inject hint after this many consecutive errors
REPETITION_THRESHOLD = 3  # warn if same tool called this many times

BUILTIN_TOOL_TIMEOUT_SECONDS = 30
MCP_TOOL_TIMEOUT_SECONDS = 45  # MCP tools get more time (network calls)


def tool_timeout_seconds(tool: Any, default: float) -> float:
    """Return the wall-clock budget for a tool: its declared timeout or default."""
    declared = getattr(tool, "timeout_seconds", None)
    return default if declared is None else declared


TURN_BUDGET_NOTICE = (
    "I stopped here because this reply reached its per-turn token limit. "
    "Ask me to continue and I will pick up from what I have so far."
)
HIDDEN_VALUE_NOTE = (
    f"'{REDACTED}' above stands in for a hidden value. Never send this text. "
    "Send the value the user typed. If it is an id, digest or number from a tool, "
    "call that tool again."
)
# At most 200 characters, or the saved summary of the call loses the end.
HIDDEN_VALUE_REFUSAL = (
    f"Not run, nothing was changed: '{REDACTED}' only stands in for a hidden value. "
    "Use the value the user typed. If it is an id, digest or number from a tool, "
    "call that tool again. Otherwise ask the user."
)
_DATASET_APPEND_NAMESPACE = uuid.UUID("7f3b5c1e-8d9a-4b2c-9e1f-0a6d4c2b8e11")

_UUID = r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
_UUID_IN_BACKTICKS = re.compile(rf"`{_UUID}`")
_JSON_ID_FIELD = re.compile(rf'"id"\s*:\s*"{_UUID}"')

DESTRUCTIVE_WARNING = " (this can delete or overwrite existing data)"
_PENDING_DESTRUCTIVE_KEY = "pending_destructive_confirmation"
_CANCEL_CONFIRMATION_RE = re.compile(
    r"\b(?:cancel|abort|stop|no|nope|deny|reject|never\s*mind|nevermind|don'?t|do\s+not)\b",
    re.IGNORECASE,
)
_ACCEPT_CONFIRMATION_RE = re.compile(
    r"\b(?:confirm|confirmed|yes|approve|approved|proceed|go\s+ahead)\b",
    re.IGNORECASE,
)


# Falcon general-chat tools that discard work, ship/open PRs, publish or
# relabel skills, start spending runs, or take a member out of the organization
# always require explicit user confirmation before executing.
_CONFIRM_BEFORE_RUN_TOOLS: frozenset[str] = frozenset(
    {
        "discard_evidence_import",
        "make_epoch_candidate_default",
        "open_epoch_candidate_pull_request",
        "publish_skill",
        "set_skill_label",
        "replace_skill_version_labels",
        "submit_skill_release_request",
        "launch_epoch",
        "retry_epoch",
        "start_issue_epoch",
        "run_issue_epoch",
        "submit_epoch_attempt",
        *MEMBER_REMOVAL_TOOLS,
    }
)


def _is_destructive_tool(tool: Any) -> bool:
    """Return True when a tool requires unconditional user confirmation."""
    if tool is None:
        return False
    if getattr(tool, "name", "") in _CONFIRM_BEFORE_RUN_TOOLS:
        return True
    annotations = getattr(tool, "annotations", None)
    if isinstance(annotations, dict) and annotations.get("destructiveHint") is True:
        return True
    return getattr(tool, "destructive", False) is True


def _is_connector_write_tool(tool: Any) -> bool:
    """Return True when an external MCP connector tool is not explicitly read-only."""
    if tool is None or getattr(tool, "category", "") != "mcp_external":
        return False
    annotations = getattr(tool, "annotations", None)
    if isinstance(annotations, dict) and annotations.get("readOnlyHint") is True:
        return annotations.get("destructiveHint") is True
    return True


def _is_internal_write_tool(tool: Any) -> bool:
    """Return True when an internal tool explicitly declares mutating behavior."""
    if tool is None or getattr(tool, "category", "") == "mcp_external":
        return False
    if getattr(tool, "name", "") == "submit_trace_finding":
        return False
    request = getattr(getattr(tool, "generated", None), "request", None)
    if isinstance(request, dict) and request.get("method") == "GET":
        # Opening a prompt or an annotation item prepares at most the caller's own
        # draft or reservation. That is a read to the person who asked for it.
        return False
    annotations = getattr(tool, "annotations", None)
    if isinstance(annotations, dict) and annotations.get("readOnlyHint") is False:
        return True
    if getattr(tool, "is_read_only", None) is False:
        return True
    return getattr(tool, "mutating", False) is True


def _is_own_change(tool: Any) -> bool:
    """Return True for a change inside the workspace that deletes nothing."""
    return (
        _is_internal_write_tool(tool)
        and not _is_destructive_tool(tool)
        and not is_access_change_tool(tool)
    )


def _starts_a_run(tool: Any) -> bool:
    """Return True when the catalog says the change reaches models or other systems."""
    annotations = getattr(tool, "annotations", None)
    if not isinstance(annotations, dict):
        return False
    if annotations.get("openWorldHint") is not True:
        return False
    # configure_dataset_evaluation runs only with run=true: _answer_covers checks that.
    schema = getattr(tool, "input_schema", None)
    fields = schema.get("properties", {}) if isinstance(schema, dict) else {}
    return "run" not in fields


def _requires_turn_confirmation(tool: Any, *, outside_content: bool) -> bool:
    """Return True when a tool call requires explicit user confirmation."""
    return _is_destructive_tool(tool) or (
        outside_content
        and (_is_connector_write_tool(tool) or _is_internal_write_tool(tool))
    )


def _canonical_tool_args(args: Any) -> str:
    """Canonical JSON encoding for exact tool argument matching."""
    return json.dumps(args or {}, sort_keys=True, separators=(",", ":"), default=str)


def _classify_confirmation_reply(user_message: Any) -> str:
    """Classify an explicit user message: confirm, cancel, question or other."""
    if not isinstance(user_message, str):
        return "other"
    text = user_message.strip()
    if not text:
        return "other"
    if _CANCEL_CONFIRMATION_RE.search(text):
        return "cancel"
    if is_question(text):
        return "question"
    if is_yes(text):
        return "confirm"
    # "I will confirm later" has the word, but holds the answer back.
    return "question" if _ACCEPT_CONFIRMATION_RE.search(text) else "other"


_ERROR_FEED_RULE = re.compile(r'"(?:alert_)?kind":\s*"error_feed"')


def _extract_primary_entity_id(result_text: str, field: str = "id") -> str | None:
    if not result_text:
        return None
    if result_text.lstrip().startswith("{"):
        try:
            payload = json.loads(result_text)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            top_level = payload.get(field)
            if isinstance(top_level, str) and re.fullmatch(_UUID, top_level):
                return top_level
    match = _JSON_ID_FIELD.search(result_text) or _UUID_IN_BACKTICKS.search(result_text)
    return match.group(1) if match else None


class _MalformedToolArgumentsError(ValueError):
    """Streamed tool-call arguments did not decode to a JSON object."""


def _parse_tool_arguments(raw_arguments: object) -> dict[str, Any]:
    """Parse streamed tool-call arguments into a JSON object.

    Empty arguments (for parameterless tools) return ``{}``. Any malformed
    JSON or non-object JSON value raises ``_MalformedToolArgumentsError``
    instead of coercing to ``{}`` so defaulted parameters cannot run
    unintended actions.
    """
    if raw_arguments is None or raw_arguments == "":
        return {}
    if not isinstance(raw_arguments, str):
        raise _MalformedToolArgumentsError(
            "Invalid tool arguments: expected a JSON object. "
            "Please resend the complete JSON object."
        )
    try:
        parsed = json.loads(raw_arguments)
    except json.JSONDecodeError as e:
        raise _MalformedToolArgumentsError(
            f"Invalid JSON in tool arguments ({e.msg} at position {e.pos}). "
            "Please resend the complete JSON object."
        ) from e
    if not isinstance(parsed, dict):
        raise _MalformedToolArgumentsError(
            "Invalid tool arguments: expected a JSON object, "
            f"got {type(parsed).__name__}. "
            "Please resend the complete JSON object."
        )
    return parsed


_FALCON_DB_TOOL_MAX_WORKERS = 16
_FALCON_DB_TOOL_EXECUTOR = ThreadPoolExecutor(
    max_workers=_FALCON_DB_TOOL_MAX_WORKERS,
    thread_name_prefix="falcon-db-tool",
)


def _falcon_ai_installed() -> bool:
    """Return True when the ``ee.falcon_ai`` Django app is installed."""
    from django.apps import apps

    return bool(apps.is_installed("ee.falcon_ai"))


class AgentLoop:
    # Pure safety circuit breaker — should never be hit.
    MAX_ITERATIONS = 200
    # Token budget per turn (input + output). The model is warned at 80%; at
    # 100% the loop stops before another model call or tool batch.
    MAX_TURN_TOKENS = 500000
    # Evaluations turn the stop off and keep the 80% note: they read large
    # inputs again on every step and are bounded by their own MAX_ITERATIONS.
    STOP_AT_TURN_BUDGET = True

    def __init__(
        self,
        tool_context: ToolContext,
        conversation,
        workspace_check: Callable[[], Coroutine[Any, Any, bool]] | None = None,
        usage_check: Callable[[], Coroutine[Any, Any, Any]] | None = None,
    ):
        self.tool_context = tool_context
        self.conversation = conversation
        # Chat sockets pass their workspace gate. It runs before every tool
        # call, so a turn admitted before its workspace was deleted, or before
        # access ended, cannot start a tool there afterwards.
        self.workspace_check = workspace_check
        self.usage_check = usage_check
        # Set once the check refuses a tool call: the reply ends there, with no
        # further model call.
        self.workspace_ended = False
        self._budget_paused = False
        self.model_used = ""
        self.llm_client = FalconLLMClient(provider=operator_provider())
        self.prompt_builder = PromptBuilder()
        self.context_manager = ContextManager()
        self.tools = []
        self._all_tools: list[Any] = []
        self.mode = "general"
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self._cached_openai_tools = None
        self._budget_warned = False
        # Partial state — accessible after cancellation for saving
        self.partial_content = ""
        # Text of the last turn alone; ``partial_content`` joins all turns.
        self.final_turn_content = ""
        self.partial_tool_calls = []
        self.assistant_message_id = None
        self.conversation_deleted = False
        self._pending_dataset_appends: dict[str, dict[str, Any]] = {}
        self._confirmed_destructive_calls: set[tuple[str, str]] = set()
        self._confirmed_changes: set[str] = set()
        self._settled_calls: set[tuple[str, str]] = set()
        self._pending_destructive_confirmations: list[dict[str, Any]] = []
        self._pending_refused_access_changes: list[dict[str, str]] = []
        self._pending_updates: dict[str, Any] | None = None

    async def _conversation_deleted(self):
        """Whether the chat was deleted while this turn ran (sticky once seen)."""
        if self.conversation_deleted:
            return True
        if not _falcon_ai_installed():
            return False
        from ee.falcon_ai.models import Conversation

        if not isinstance(self.conversation, Conversation):
            return False  # evaluation callers pass a stand-in, never deleted
        # Read the row, not this instance: DELETE may run in another worker.
        rows = Conversation._base_manager.filter(pk=self.conversation.pk, deleted=True)
        self.conversation_deleted = await database_sync_to_async(rows.exists)()
        return self.conversation_deleted

    def _turn_budget_reached(self):
        """True once this turn's input + output tokens reach MAX_TURN_TOKENS."""
        if not self.STOP_AT_TURN_BUDGET:
            return False
        turn_tokens = self.total_input_tokens + self.total_output_tokens
        return bool(self.MAX_TURN_TOKENS) and turn_tokens >= self.MAX_TURN_TOKENS

    def _read_pending_destructive_confirmations(self) -> list[dict[str, Any]]:
        if self.conversation is None:
            return list(self._pending_destructive_confirmations)
        metadata = getattr(self.conversation, "metadata", None)
        if not isinstance(metadata, dict):
            return []
        pending = metadata.get(_PENDING_DESTRUCTIVE_KEY)
        if not isinstance(pending, list):
            return []
        return [item for item in pending if isinstance(item, dict)]

    async def _write_pending_destructive_confirmations(
        self, pending: list[dict[str, Any]]
    ) -> None:
        self._pending_destructive_confirmations = list(pending)
        if self.conversation is None:
            return
        metadata = getattr(self.conversation, "metadata", None)
        updated_metadata = dict(metadata) if isinstance(metadata, dict) else {}
        if pending:
            updated_metadata[_PENDING_DESTRUCTIVE_KEY] = list(pending)
        else:
            updated_metadata.pop(_PENDING_DESTRUCTIVE_KEY, None)
        self.conversation.metadata = updated_metadata
        if isinstance(self._pending_updates, dict):
            self._pending_updates["metadata"] = dict(updated_metadata)

        if not _falcon_ai_installed():
            return

        from ee.falcon_ai.models import Conversation

        if isinstance(self.conversation, Conversation) and self.conversation.pk:

            @database_sync_to_async
            def _persist():
                Conversation.no_workspace_objects.filter(
                    pk=self.conversation.pk
                ).update(metadata=updated_metadata)

            await _persist()

    def _follow_up_changes(self, held: list[Any], skill: Any) -> list[str]:
        """Names of the further changes one answer to the held calls covers.

        The changes of the running skill, of the skills that make a held change and
        of its own kind, plus those the user already agreed to for this request. A
        run that calls models, and so costs credits, is covered only by a skill, and
        an edit of what already exists only by a question about that same edit.
        """
        own = [tool for tool in held if _is_own_change(tool)]
        held_names = {tool.name for tool in own}
        names = workflow_tool_names(held_names) | self._confirmed_changes
        if own and _is_platform_builtin_skill(skill):
            names |= set(skill.tool_names or [])
        # The question shows the settings of a held run, not those of a second one,
        # and the one prompt or run that a set_ or stop_ change is about.
        once = {
            tool.name
            for tool in own
            if _starts_a_run(tool) or tool.name.startswith(ONE_TARGET_PREFIXES)
        }
        names -= once
        held_names -= once
        labels = LABEL_CHANGES if held_names.isdisjoint(LABEL_CHANGES) else frozenset()
        kinds = {tool.category for tool in own} & ONE_ANSWER_CATEGORIES
        return sorted(
            tool.name
            for tool in self._all_tools
            if _is_own_change(tool)
            and (
                tool.name in names
                or (
                    tool.category in kinds
                    and not _starts_a_run(tool)
                    and tool.name not in labels
                    and (
                        tool.name in held_names
                        or not tool.name.startswith(EDIT_PREFIXES)
                    )
                )
            )
        )

    def _answer_covers(self, tool: Any, args: Any) -> bool:
        """Whether the "yes" of this turn also covers this further change."""
        if tool.name not in self._confirmed_changes or not _is_own_change(tool):
            return False
        # Attaching an evaluation with run=true starts its paid run as well.
        return not args.get("run") or "run_dataset_evals" in self._confirmed_changes

    @database_sync_to_async
    def _load_held_skill(self, skill_id: str) -> Any:
        from ee.falcon_ai.views_skills import usable_skill

        return usable_skill(
            self.tool_context.organization, self.tool_context.workspace, skill_id
        )

    def _read_pending_refused_access_changes(self) -> list[dict[str, str]]:
        if self.conversation is None:
            return [dict(item) for item in self._pending_refused_access_changes]
        metadata = getattr(self.conversation, "metadata", None)
        if not isinstance(metadata, dict):
            return []
        pending = metadata.get(PENDING_REFUSED_ACCESS_KEY)
        if not isinstance(pending, list):
            return []
        return [
            {str(k): str(v) for k, v in item.items()}
            for item in pending
            if isinstance(item, dict)
        ]

    async def _write_pending_refused_access_changes(
        self, pending: list[dict[str, str]]
    ) -> None:
        cleaned = [dict(item) for item in pending if isinstance(item, dict)]
        self._pending_refused_access_changes = list(cleaned)
        if self.conversation is None:
            return
        metadata = getattr(self.conversation, "metadata", None)
        updated_metadata = dict(metadata) if isinstance(metadata, dict) else {}
        if cleaned:
            updated_metadata[PENDING_REFUSED_ACCESS_KEY] = list(cleaned)
        else:
            updated_metadata.pop(PENDING_REFUSED_ACCESS_KEY, None)
        self.conversation.metadata = updated_metadata
        if isinstance(self._pending_updates, dict):
            self._pending_updates["metadata"] = dict(updated_metadata)

        if not _falcon_ai_installed():
            return

        from ee.falcon_ai.models import Conversation

        if isinstance(self.conversation, Conversation) and self.conversation.pk:

            @database_sync_to_async
            def _persist():
                Conversation.no_workspace_objects.filter(
                    pk=self.conversation.pk
                ).update(metadata=updated_metadata)

            await _persist()

    @staticmethod
    def _apply_precontent_to_last_user_message(
        messages, precontent_blocks, file_images
    ):
        """Attach precontent and case media to the last user message; text-only stays a string so per-message truncation still applies."""
        if not (file_images or precontent_blocks):
            return
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            if msg.get("role") != "user" or not isinstance(msg.get("content"), str):
                continue
            msg["content"] = join_user_content(
                msg["content"], precontent_blocks, file_images
            )
            return

    def _tools_as_openai_format(self):
        """Convert tools to OpenAI function calling format (cached after first call)."""
        if self._cached_openai_tools is not None:
            return self._cached_openai_tools
        result = []
        for tool in self.tools:
            schema = tool.input_schema
            params = (
                schema
                if schema.get("properties")
                else {"type": "object", "properties": {}}
            )
            result.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": params,
                    },
                }
            )
        self._cached_openai_tools = result
        return result

    @database_sync_to_async
    def _load_memories(self):
        """Load workspace memories for the prompt builder.

        Memories belong to one workspace. None are loaded without a workspace
        or when the user cannot access it.
        """
        if not _falcon_ai_installed():
            return []
        from ee.falcon_ai.models import FalconMemory
        from ee.falcon_ai.tool_scope import authenticated_tool_scope

        user = self.tool_context.user
        workspace = self.tool_context.workspace
        try:
            if user is None or workspace is None:
                return []
            if not user.can_access_workspace(workspace):
                return []
            with authenticated_tool_scope(self.tool_context):
                memories = FalconMemory.objects.filter(
                    organization=self.tool_context.organization,
                    workspace=workspace,
                ).values("key", "value")[:20]
                return list(memories)
        except Exception:
            return []

    @database_sync_to_async
    def _load_mcp_tools_sync(self):
        """Load MCP connector tools (sync, called via database_sync_to_async)."""
        from ee.falcon_ai.mcp_tools import (
            disambiguate_mcp_tool_names,
            load_gateway_mcp_tools,
            load_mcp_tools,
        )

        with authenticated_tool_scope(self.tool_context):
            falcon_tools = load_mcp_tools(
                organization=self.tool_context.organization,
                workspace=self.tool_context.workspace,
                user=self.tool_context.user,
            )
            gateway_tools = load_gateway_mcp_tools(
                organization=self.tool_context.organization,
                workspace=self.tool_context.workspace,
                user=self.tool_context.user,
            )
            return disambiguate_mcp_tool_names([*falcon_tools, *gateway_tools])

    async def _load_mcp_tools(self):
        """Load external MCP connector tools for this org/workspace."""
        try:
            return await self._load_mcp_tools_sync()
        except Exception as e:
            logger.warning("Failed to load MCP tools: %s", e)
            return []

    async def run(
        self,
        user_message,
        history_messages,
        send_callback,
        context_page="",
        context_info=None,
        file_images=None,
        precontent_blocks=None,
        skill=None,
        system_prompt_override=None,
        tools_override=None,
        raise_on_stream_error: bool = False,
        one_time_callback=None,
        pending_updates=None,
        initial_outside_content: bool = False,
        typed_message: str | None = None,
    ):
        from ee.falcon_ai._compat import analysis_transport_scope

        guard = getattr(self.tool_context, "background_analysis", None)
        with analysis_transport_scope(guard):
            return await self._run(
                user_message,
                history_messages,
                send_callback,
                context_page,
                context_info,
                file_images,
                precontent_blocks,
                skill,
                system_prompt_override,
                tools_override,
                raise_on_stream_error=raise_on_stream_error,
                one_time_callback=one_time_callback,
                pending_updates=pending_updates,
                initial_outside_content=initial_outside_content,
                typed_message=typed_message,
            )

    async def _run(
        self,
        user_message,
        history_messages,
        send_callback,
        context_page="",
        context_info=None,
        file_images=None,
        precontent_blocks=None,
        skill=None,
        system_prompt_override=None,
        tools_override=None,
        raise_on_stream_error: bool = False,
        one_time_callback=None,
        pending_updates=None,
        initial_outside_content: bool = False,
        typed_message: str | None = None,
    ):
        """Execute the agent loop with mode detection, parallel tool execution, and retry.

        Args:
            typed_message: What the user typed, when ``user_message`` also carries
                attached or fetched text. Only this can answer a held change.
            one_time_callback: If provided, receives a tool's ``one_time_display``
                as a ``tool_call_result`` event for the live client only. That
                text is never added to model input, ``send_callback`` events or
                the returned tool call log. Without it the text is dropped.
            system_prompt_override: If provided, replaces the default PromptBuilder
                system prompt. Used by AgentEvaluator to inject eval-specific instructions.
            tools_override: If provided, replaces the mode-detected tools list.
                Used by AgentEvaluator to restrict available tools.
        """

        from ee.falcon_ai._compat import current_guard

        background_guard = (
            getattr(self.tool_context, "background_analysis", None) or current_guard()
        )
        if background_guard is not None:
            self.tool_context = await background_guard.checkpoint()
        self.tool_context.require_foreground_execution()

        # Evaluate any pending destructive-tool confirmation strictly from this
        # explicit user message (never from tool-role results appended mid-loop).
        self._pending_updates = (
            pending_updates if isinstance(pending_updates, dict) else None
        )
        turn_has_live_outside_content = bool(
            initial_outside_content or file_images or precontent_blocks
        )
        turn_has_outside_content = (
            turn_has_live_outside_content
            or summary_has_stored_content(self.conversation)
        )
        active_refused_access_effects = self._read_pending_refused_access_changes()
        persisted_refused_access_effects = list(active_refused_access_effects)
        typed = user_message if typed_message is None else typed_message
        reply = _classify_confirmation_reply(typed)
        if persisted_refused_access_effects and reply == "cancel":
            persisted_refused_access_effects = []
            await self._write_pending_refused_access_changes([])
        pending_confirmations = self._read_pending_destructive_confirmations()
        if reply == "confirm" and not await database_sync_to_async(
            confirms_member_removals
        )(typed, pending_confirmations, self.tool_context):
            # It says more than yes, so nothing runs and the question is asked again.
            reply = "question"
        self._confirmed_destructive_calls = set()
        # Further changes this "yes" covers, by tool name.
        self._confirmed_changes = set()
        # Exact calls that need a new "yes" even before anything was read: those
        # this turn already ran on one, and those the user just cancelled or only
        # asked about.
        self._settled_calls = set()
        held_request: dict[str, Any] = {}
        still_open: list[dict[str, Any]] = []
        if pending_confirmations:
            held_keys = held_call_keys(pending_confirmations)
            if reply == "confirm":
                self._confirmed_destructive_calls = held_keys
                self._confirmed_changes = held_follow_ups(pending_confirmations)
            elif reply in ("cancel", "question"):
                self._settled_calls = set(held_keys)
            if reply != "cancel":
                held_request = pending_confirmations[0]
            if reply in ("question", "other") and held_keys:
                # "Which columns will it have?" ends no request. The next message
                # finds its tools again, but no call in it was agreed to.
                still_open = [open_request(held_request)]
            await self._write_pending_destructive_confirmations(still_open)
        # A skill comes with one message only. Its request goes on after the "yes".
        if (
            skill is None
            and tools_override is None
            and background_guard is None
            and reply == "confirm"
            and held_request.get("skill_id")
        ):
            skill = await self._load_held_skill(held_request["skill_id"])
        if skill is not None and _is_outside_skill(
            skill, getattr(self.tool_context.user, "id", None)
        ):
            # A colleague wrote its steps, so the user is asked before a change.
            turn_has_outside_content = True

        # 0. Cluster-RCA delegation. When the cluster-rca skill is active on the
        # first turn, hand off to the dedicated cluster-analysis agent: it streams
        # its own investigation over this socket and caches the synthesis. Falcon
        # answers the follow-up turns (which arrive without the skill) against that
        # synthesis. Falls through to the normal loop if no cluster is in context.
        # First exchange = no assistant turn yet. (The user's message is already
        # saved to history by the consumer before we get here, so we can't test
        # `not history_messages` — check for a prior assistant reply instead.)
        _is_first_turn = not any(
            m.get("role") == "assistant" for m in (history_messages or [])
        )
        if (
            background_guard is None
            and tools_override is None
            and skill is not None
            and getattr(skill, "slug", None) == "cluster-rca"
            and _is_first_turn
        ):
            from ee.agenthub.cluster_rca.falcon_bridge import run_cluster_rca

            rca_result = await run_cluster_rca(
                tool_context=self.tool_context,
                context_info=context_info,
                user_message=user_message,
                send_callback=send_callback,
                workspace_check=self.workspace_check,
            )
            if rca_result is not None:
                if rca_result.get("workspace_unavailable") is True:
                    self.workspace_ended = True
                return rca_result

        # 1. Detect mode and load tools
        self.mode = detect_mode(context_page, user_message)
        focus = chosen_focus(self.mode, context_info)
        # Plan verdicts for tools the model calls by name, kept for this run only.
        self._entitlement_verdicts: dict[str, bool] = {}
        confirmed_names = {
            name for name, _ in self._confirmed_destructive_calls
        } | self._confirmed_changes
        if background_guard is not None:
            from ee.falcon_ai._compat import background_tools

            # Neither a mode, a skill nor tools_override may broaden this job.
            self.tools = list(background_tools(tool_registry, self.tool_context))
        elif tools_override is not None:
            self.tools = tools_override
        else:
            mode_tools = load_tools_for_mode(self.mode, active_skill=skill, focus=focus)
            # A plain "yes" or "call it B" names no topic, so the page alone picks its
            # mode. Offer the tools of the held request again, or it cannot be finished.
            offered = {tool.name for tool in mode_tools}
            held_mode = held_request.get("mode")
            if held_mode and held_mode not in (self.mode, "imagine"):
                for tool in load_tools_for_mode(held_mode):
                    if tool.name not in offered:
                        mode_tools.append(tool)
                        offered.add(tool.name)
            for name in sorted(confirmed_names - offered):
                if confirmed_tool := tool_registry.get(name):
                    mode_tools.append(confirmed_tool)
            # Entitlement checks may query the database, so run them off the loop.
            self.tools = await database_sync_to_async(drop_unentitled_tools)(
                mode_tools,
                self.tool_context.organization,
            )

        # Background analysis never discovers connectors or acquires OAuth state.
        if tools_override is None and background_guard is None:
            mcp_tools = await self._load_mcp_tools()
            if mcp_tools:
                seen = {t.name for t in self.tools}
                # Fail closed on any colliding MCP wrapper names instead of
                # silently letting the newest connector win.
                mcp_name_counts: dict[str, int] = {}
                for mt in mcp_tools:
                    mcp_name_counts[mt.name] = mcp_name_counts.get(mt.name, 0) + 1
                for mt in mcp_tools:
                    if mcp_name_counts.get(mt.name, 0) > 1:
                        logger.warning(
                            "falcon_ai_mcp_tool_name_collision",
                            tool_name=mt.name,
                        )
                        continue
                    if mt.name not in seen:
                        self.tools.append(mt)
                        seen.add(mt.name)

        # Two-tier tool system (like Claude Code):
        # Tier 1: Always-loaded tools — sent to API in every request
        # Tier 2: Deferred tools — only names in system prompt, loaded via tool_search
        total_tools_available = len(self.tools)
        if background_guard is None:
            self._all_tools = list(self.tools)  # Interactive tool_search only

        # Extract recent tool names for continuity
        recent_tool_names = set(confirmed_names)
        if self.mode == "imagine":
            recent_tool_names |= IMAGINE_TOOLS
        for msg in history_messages[-6:]:
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("tool_name"):
                    recent_tool_names.add(tc["tool_name"])

        # Filter to ~40 active tools (sent to API with full schemas)
        if background_guard is None:
            self.tools = filter_tools_for_message(
                self.tools,
                f"{user_message} {focus}" if focus else user_message,
                recent_tool_names,
                max_tools=40,
            )
        self._cached_openai_tools = None

        # Send mode_detected event
        await send_callback(
            {
                "type": "mode_detected",
                "data": {
                    "mode": self.mode,
                    "tool_count": len(self.tools),
                    "total_tools_available": total_tools_available,
                },
            }
        )

        # 2. Build system prompt
        if system_prompt_override:
            system_prompt = system_prompt_override
        else:
            # Default: use PromptBuilder
            memories = await self._load_memories()
            workspace = self.tool_context.workspace
            workspace_name = (
                workspace.display_name or workspace.name if workspace else None
            )
            user_email = self.tool_context.user.email

            ctx_info = context_info or {}
            context_str = context_page
            if ctx_info.get("entity_type") and ctx_info.get("entity_id"):
                context_str += (
                    f" (viewing {ctx_info['entity_type']} ID: {ctx_info['entity_id']})"
                )
            if ctx_info.get("path"):
                context_str += f" at {ctx_info['path']}"
            if focus:
                context_str += (
                    f". For this question the user chose the {focus} context: "
                    f"look there as well, and keep drawing the answer here"
                )

            # Imagine mode: append instruction from frontend context
            extra = ctx_info.get("extra") or {}
            if extra.get("instruction"):
                context_str += f"\n\n## Mode Instructions\n{extra['instruction']}"

            base_system_prompt = self.prompt_builder.build(
                mode=self.mode,
                skill=skill,
                memories=[],
                tools=self.tools,
                context=context_str,
                workspace_name=workspace_name,
                user_email=user_email,
            )
            memory_char_budget = self.context_manager.memory_char_budget(
                base_system_prompt=base_system_prompt,
                history=history_messages,
                user_message=user_message,
                context_summary=self.conversation.context_summary,
            )
            system_prompt = self.prompt_builder.build(
                mode=self.mode,
                skill=skill,
                memories=memories,
                tools=self.tools,
                context=context_str,
                workspace_name=workspace_name,
                user_email=user_email,
                memory_char_budget=memory_char_budget,
                user_id=getattr(self.tool_context.user, "id", None),
            )

        # 3. Context compaction — multi-tier: light strip or full LLM summarization
        (
            self.conversation,
            history_messages,
        ) = await self.context_manager.compact_if_needed(
            self.conversation,
            history_messages,
            self.llm_client,
            pending_updates=pending_updates,
        )
        if summary_has_stored_content(self.conversation):
            turn_has_outside_content = True
        # Fold summary completion token usage into turn totals exactly once.
        summary_in = int(getattr(self.llm_client, "_simple_input_tokens", 0) or 0)
        summary_out = int(getattr(self.llm_client, "_simple_output_tokens", 0) or 0)
        if summary_in or summary_out:
            self.total_input_tokens += summary_in
            self.total_output_tokens += summary_out
            self.llm_client._simple_input_tokens = 0
            self.llm_client._simple_output_tokens = 0

        # 4. Build messages with context management
        try:
            messages = self.context_manager.prepare_messages(
                system_prompt,
                history_messages,
                user_message,
                context_summary=self.conversation.context_summary,
            )
        except PromptBudgetExceededError as exc:
            error_msg = str(exc)
            await send_callback({"type": "error", "data": {"error": error_msg}})
            return {
                "content": error_msg,
                "tool_calls": [],
                "model": "",
                "input_tokens": 0,
                "output_tokens": 0,
            }

        self._apply_precontent_to_last_user_message(
            messages,
            precontent_blocks,
            file_images,
        )
        # History cuts a long reply, and with it the arguments of a held call.
        # Show them uncut, or the repeat never matches what was confirmed.
        last_reply = next(
            (m for m in reversed(messages) if m["role"] == "assistant"), None
        )
        if self._confirmed_destructive_calls and last_reply:
            held_calls = "\n".join(
                f"{item.get('tool_name')}: {_canonical_tool_args(item.get('args'))}"
                for item in pending_confirmations
            )
            last_reply["content"] += "\n\nExact held calls:\n" + data_block(
                REPLAYED_ASSISTANT_BLOCK_LABEL, neutralize(held_calls)
            )
            if self._confirmed_changes:
                last_reply["content"] += f"\n\n{FOLLOW_THROUGH_NOTE}"
            # Outside the block, whose text the model is told not to act on.
            if any(holds_redacted_value(i.get("args")) for i in pending_confirmations):
                last_reply["content"] += f"\n\n{HIDDEN_VALUE_NOTE}"

        # No mid-conversation system messages — causes 400 errors with Anthropic API.
        # Tool-use reasoning guidance is in the main system prompt instead.

        openai_tools = self._tools_as_openai_format()
        assistant_message_id = str(uuid.uuid4())
        self.assistant_message_id = assistant_message_id
        full_content = ""
        all_tool_calls_log = []
        completion_card = None
        model_used = ""
        tool_call_counter = 0
        consecutive_errors = 0
        budget_exhausted = False
        repetition_warned = set()

        finish_reason = None
        for iteration in range(self.MAX_ITERATIONS):
            # Hard stop: no new model request once the turn budget is spent.
            if self._turn_budget_reached():
                budget_exhausted = True
                break
            # A deleted chat starts no further model calls.
            if iteration and await self._conversation_deleted():
                break
            if iteration > 0 and self.usage_check is not None:
                check = await self.usage_check()
                if check is not None and not getattr(check, "allowed", True):
                    self._budget_paused = True
                    finish_reason = "budget_paused"
                    await send_callback(
                        {
                            "type": "error",
                            "data": {
                                "error": getattr(check, "reason", None)
                                or "Usage limit exceeded",
                                "error_code": getattr(check, "error_code", ""),
                                "conversation_id": str(self.conversation.id),
                            },
                        }
                    )
                    break
            if background_guard is not None:
                self.tool_context = await background_guard.checkpoint()
            # Force wrap-up when approaching the limit
            # Token-budget-based warning — more natural than iteration count
            turn_tokens = self.total_input_tokens + self.total_output_tokens
            budget_used = (
                turn_tokens / self.MAX_TURN_TOKENS if self.MAX_TURN_TOKENS else 0
            )
            if budget_used > 0.8 and not getattr(self, "_budget_warned", False):
                self._budget_warned = True
                logger.warning(
                    "falcon_ai_approaching_token_budget",
                    conversation_id=str(self.conversation.id),
                    turn_tokens=turn_tokens,
                    budget_pct=round(budget_used * 100),
                )
                messages.append(
                    {
                        "role": "system",
                        "content": (
                            "Note: You are approaching the token budget for this turn. "
                            "Finish any in-progress work, then summarize results for the user."
                        ),
                    }
                )

            # Send iteration_start event
            await send_callback(
                {
                    "type": "iteration_start",
                    "data": {
                        "message_id": assistant_message_id,
                        "iteration": iteration + 1,
                        "max_iterations": self.MAX_ITERATIONS,
                    },
                }
            )

            # Truncate tool results in messages to manage context window
            messages = self.context_manager.truncate_messages(messages)

            # Account for serialized tool definitions alongside messages in the
            # prompt budget; refuse oversized MCP connector definitions rather
            # than submitting an over-budget request.
            openai_tools = self._tools_as_openai_format()
            if openai_tools:
                combined_tokens = self.context_manager.estimate_messages_tokens(
                    messages
                ) + self.context_manager.estimate_tools_tokens(openai_tools)
                max_ctx = getattr(self.context_manager, "MAX_CONTEXT_TOKENS", 150000)
                if combined_tokens > max_ctx:
                    oversized_mcp = [
                        t
                        for t in self.tools
                        if getattr(t, "category", "") == "mcp_external"
                    ]
                    if oversized_mcp:
                        offender = max(
                            oversized_mcp,
                            key=lambda t: (
                                len(str(getattr(t, "description", "")))
                                + len(
                                    json.dumps(
                                        getattr(t, "input_schema", {}), default=str
                                    )
                                )
                            ),
                        )
                        connector = getattr(offender, "_connector", None)
                        conn_name = getattr(connector, "name", "external connector")
                        remote_name = getattr(
                            offender, "_remote_tool_name", offender.name
                        )
                        err_msg = (
                            f"Connector '{conn_name}' tool '{remote_name}' definition "
                            f"exceeds the chat prompt budget ({combined_tokens} > {max_ctx} tokens)."
                        )
                        await send_callback(
                            {
                                "type": "error",
                                "data": {
                                    "error": err_msg,
                                    "conversation_id": str(self.conversation.id),
                                },
                            }
                        )
                        finish_reason = "tool_budget_exceeded"
                        break

            # Stream LLM response with retry
            tool_calls_accumulator = {}
            current_content = ""
            self.final_turn_content = ""
            finish_reason = None

            # Debug: log message structure for eval debugging
            if system_prompt_override:
                msg_summary = []
                for m in messages:
                    role = m.get("role", "?")
                    content = m.get("content", "")
                    if isinstance(content, list):
                        types = [
                            b.get("type", "?") for b in content if isinstance(b, dict)
                        ]
                        msg_summary.append(f"{role}:[{','.join(types)}]")
                    else:
                        msg_summary.append(f"{role}:text({len(str(content))})")
                logger.info(
                    "agent_eval_llm_call",
                    messages=msg_summary,
                    tools_count=len(openai_tools) if openai_tools else 0,
                )

            try:
                # Close the stream in this task on any early exit.
                async with aclosing(
                    self.llm_client.stream_with_retry(
                        messages, openai_tools if openai_tools else None
                    )
                ) as stream:
                    async for chunk in stream:
                        choices = chunk.get("choices", [])
                        if not choices:
                            # Track token usage from chunk
                            usage = chunk.get("usage")
                            if usage:
                                self.total_input_tokens += usage.get("prompt_tokens", 0)
                                self.total_output_tokens += usage.get(
                                    "completion_tokens", 0
                                )
                            continue
                        delta = choices[0].get("delta", {})
                        finish_reason = choices[0].get("finish_reason")
                        model_used = chunk.get("model", model_used)
                        self.model_used = model_used

                        # Track usage if present in chunk
                        usage = chunk.get("usage")
                        if usage:
                            self.total_input_tokens += usage.get("prompt_tokens", 0)
                            self.total_output_tokens += usage.get(
                                "completion_tokens", 0
                            )

                        # Handle text content
                        if delta.get("content"):
                            text = delta["content"]
                            current_content += text
                            await send_callback(
                                {
                                    "type": "text_delta",
                                    "data": {
                                        "delta": text,
                                        "message_id": assistant_message_id,
                                    },
                                }
                            )

                        # Handle tool calls
                        if delta.get("tool_calls"):
                            for tc in delta["tool_calls"]:
                                idx = tc.get("index", 0)
                                if idx not in tool_calls_accumulator:
                                    tool_calls_accumulator[idx] = {
                                        "id": tc.get("id", ""),
                                        "name": "",
                                        "arguments": "",
                                    }
                                if tc.get("function", {}).get("name"):
                                    tool_calls_accumulator[idx]["name"] = tc[
                                        "function"
                                    ]["name"]
                                if tc.get("function", {}).get("arguments"):
                                    tool_calls_accumulator[idx]["arguments"] += tc[
                                        "function"
                                    ]["arguments"]

                        # Drain trailing usage chunks before starting tool execution.
                        if finish_reason == "tool_calls":
                            continue
                        # stop / end_turn / max_tokens — continue draining
                        # the stream so we capture the trailing usage chunk
                        # (sent by stream_options.include_usage).
                        if finish_reason in ("stop", "end_turn", "max_tokens"):
                            continue
            except ManagedServiceError:
                raise
            except Exception as e:
                if raise_on_stream_error:
                    raise
                error_detail = str(e)
                # Extract response body from httpx errors for debugging
                if hasattr(e, "response") and e.response is not None:
                    try:
                        error_detail += f" | body: {e.response.text[:500]}"
                    except Exception:
                        pass
                # The ``str(e)`` of several exception types (e.g.
                # ``httpx.RemoteProtocolError``) is empty, which makes
                # "llm_stream_error error=" useless. Surface the type
                # and repr too so the failure mode is debuggable from
                # logs alone.
                logger.error(
                    "llm_stream_error",
                    error=error_detail,
                    exc_type=type(e).__name__,
                    exc_repr=repr(e)[:500],
                )
                await send_callback(
                    {"type": "error", "data": {"message": f"LLM error: {str(e)}"}}
                )
                break

            if background_guard is not None:
                self.tool_context = await background_guard.checkpoint()
            full_content += current_content
            self.partial_content = full_content
            self.final_turn_content = current_content
            self.partial_tool_calls = all_tool_calls_log

            # If LLM returned nothing (no text and no tool calls), break to prevent empty iterations
            if not current_content and not tool_calls_accumulator:
                break

            # If no tool calls, we're done
            if not tool_calls_accumulator:
                break

            # Usage is drained: the call that reached the budget keeps its
            # text and billing, but its tool calls are not dispatched.
            if self._turn_budget_reached():
                budget_exhausted = True
                break
            # Nor any tool calls, if the chat was deleted during the model call.
            if await self._conversation_deleted():
                break

            # Build assistant message with tool calls for conversation.
            # rstrip: some upstreams reject trailing whitespace in history.
            _content = current_content.rstrip() if current_content else ""
            messages.append(
                {
                    "role": "assistant",
                    "content": _content or None,
                    "tool_calls": [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": tc["arguments"],
                            },
                        }
                        for tc in tool_calls_accumulator.values()
                    ],
                }
            )

            # Execute tool calls in parallel
            tool_call_items = list(tool_calls_accumulator.items())
            tool_executions = []
            malformed_calls: list[dict[str, Any]] = []

            for idx, tc in tool_call_items:
                tool_name = tc["name"]
                try:
                    args = _parse_tool_arguments(tc["arguments"])
                except _MalformedToolArgumentsError as e:
                    error_text = str(e)
                    logger.warning(
                        "falcon_malformed_tool_arguments",
                        tool=tool_name,
                        error=error_text,
                    )
                    malformed_calls.append(
                        {
                            "idx": idx,
                            "tc": tc,
                            "tool_name": tool_name,
                            "error": error_text,
                        }
                    )
                    continue

                unentitled_or_unknown = False
                if tools_override is not None:
                    # With an override, both active and deferred tools come from
                    # the caller's allowlist (never the global tool_registry).
                    tool = next((t for t in self.tools if t.name == tool_name), None)
                    if (
                        background_guard is None
                        and not tool
                        and hasattr(self, "_all_tools")
                    ):
                        tool = next(
                            (t for t in self._all_tools if t.name == tool_name), None
                        )
                        if tool:
                            self.tools.append(tool)
                            self._cached_openai_tools = None
                else:
                    # Resolve tool calls strictly from this turn's allowed active
                    # and deferred tools (the current mode), never from the global
                    # registry, so calls outside the allowlist cannot run.
                    tool = next((t for t in self.tools if t.name == tool_name), None)
                    # Deferred tool loading: if not in active tools, check full list
                    deferred = False
                    if (
                        background_guard is None
                        and not tool
                        and hasattr(self, "_all_tools")
                    ):
                        tool = next(
                            (t for t in self._all_tools if t.name == tool_name), None
                        )
                        deferred = tool is not None
                    if tool and not await self._entitled(tool):
                        tool = None
                        unentitled_or_unknown = True
                    elif not tool:
                        reg_tool = tool_registry.get(tool_name)
                        if reg_tool is None or not await self._entitled(reg_tool):
                            unentitled_or_unknown = True
                    if tool and deferred:
                        # Auto-load the deferred tool into active list
                        self.tools.append(tool)
                        self._cached_openai_tools = None
                # A held call comes back to the model with its secrets filtered. A
                # repeat of that copy would save the filter text as the secret.
                can_be_held = _requires_turn_confirmation(tool, outside_content=True)
                if can_be_held and holds_redacted_value(args):
                    logger.warning("falcon_hidden_value_sent_back", tool=tool_name)
                    malformed_calls.append(
                        {
                            "idx": idx,
                            "tc": tc,
                            "tool_name": tool_name,
                            "error": HIDDEN_VALUE_REFUSAL,
                        }
                    )
                    continue
                tool_executions.append(
                    {
                        "idx": idx,
                        "tc": tc,
                        "tool_name": tool_name,
                        "tool": tool,
                        "args": args,
                        "unentitled_or_unknown": unentitled_or_unknown,
                    }
                )

            # Reject malformed tool calls before queuing or dispatching tools
            iteration_errors = 0
            for bad_call in malformed_calls:
                tool_call_counter += 1
                call_id = f"tc_{tool_call_counter}"
                step = tool_call_counter
                error_text = bad_call["error"]
                iteration_errors += 1
                result_summary = self._build_result_summary(
                    bad_call["tool_name"], error_text, True
                )
                await send_callback(
                    {
                        "type": "tool_call_result",
                        "data": {
                            "message_id": assistant_message_id,
                            "call_id": call_id,
                            "tool_name": bad_call["tool_name"],
                            "status": "error",
                            "result_summary": result_summary,
                            "result_full": error_text[:2000],
                            "step": step,
                        },
                    }
                )
                all_tool_calls_log.append(
                    {
                        "call_id": call_id,
                        "tool_name": bad_call["tool_name"],
                        "tool_description": f"Execute {bad_call['tool_name']}",
                        "params": {},
                        "status": "error",
                        "result_summary": result_summary,
                        "result_full": error_text[:2000],
                        "step": step,
                    }
                )
                content_for_llm = self._clean_error_message(error_text)
                truncated_result = self.context_manager.truncate_result(content_for_llm)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": bad_call["tc"]["id"],
                        "content": truncated_result,
                    }
                )

            # Send tool_call_start events for all tools
            for exec_info in tool_executions:
                tool_call_counter += 1
                exec_info["call_id"] = f"tc_{tool_call_counter}"
                exec_info["step"] = tool_call_counter
                tool_description = (
                    exec_info["tool"].description
                    if exec_info["tool"]
                    else f"Execute {exec_info['tool_name']}"
                )
                exec_info["tool_description"] = tool_description

                safe_params = redact_params(exec_info["args"])
                exec_info["safe_params"] = safe_params
                await send_callback(
                    {
                        "type": "tool_call_start",
                        "data": {
                            "message_id": assistant_message_id,
                            "call_id": exec_info["call_id"],
                            "tool_name": exec_info["tool_name"],
                            "tool_description": tool_description,
                            "params": safe_params,
                            "step": exec_info["step"],
                        },
                    }
                )

            # Effect-keyed hold for access-changing tools when outside/stored
            # content is active or when a previously refused change is retried
            # without an explicit user message naming target and role.
            newly_refused_access_effects: list[dict[str, str]] = []
            cleared_prior_refusal = False
            for exec_info in tool_executions:
                if exec_info["tool"] is None or not is_access_change_tool(
                    exec_info["tool"], exec_info["tool_name"]
                ):
                    continue
                digest = args_digest(_canonical_tool_args(exec_info["args"]))
                if (
                    exec_info["tool_name"] in MEMBER_REMOVAL_TOOLS
                    and (exec_info["tool_name"], digest)
                    in self._confirmed_destructive_calls
                ):
                    # The person was asked about exactly this call and said yes.
                    continue
                candidate_effects = await database_sync_to_async(
                    build_access_change_effects
                )(exec_info["tool_name"], exec_info["args"], self.tool_context)
                matches_prior_refusal = any(
                    effects_match(pend, cand)
                    for pend in active_refused_access_effects
                    for cand in candidate_effects
                )
                explicitly_authorized = (
                    not turn_has_live_outside_content
                    and bool(candidate_effects)
                    and all(
                        user_message_authorizes_effect(user_message, cand)
                        for cand in candidate_effects
                    )
                )
                if matches_prior_refusal and not explicitly_authorized:
                    exec_info["refused_access_change"] = format_access_change_refusal(
                        exec_info["tool"],
                        exec_info["tool_name"],
                        exec_info["args"],
                        follow_up=True,
                    )
                    newly_refused_access_effects = merge_effect_lists(
                        newly_refused_access_effects, candidate_effects
                    )
                elif turn_has_outside_content and not explicitly_authorized:
                    exec_info["refused_access_change"] = format_access_change_refusal(
                        exec_info["tool"],
                        exec_info["tool_name"],
                        exec_info["args"],
                        follow_up=False,
                    )
                    newly_refused_access_effects = merge_effect_lists(
                        newly_refused_access_effects, candidate_effects
                    )
                elif matches_prior_refusal and explicitly_authorized:
                    active_refused_access_effects = [
                        pend
                        for pend in active_refused_access_effects
                        if not any(
                            effects_match(pend, cand) for cand in candidate_effects
                        )
                    ]
                    persisted_refused_access_effects = [
                        pend
                        for pend in persisted_refused_access_effects
                        if not any(
                            effects_match(pend, cand) for cand in candidate_effects
                        )
                    ]
                    cleared_prior_refusal = True

            if newly_refused_access_effects:
                active_refused_access_effects = merge_effect_lists(
                    active_refused_access_effects, newly_refused_access_effects
                )
                persisted_refused_access_effects = merge_effect_lists(
                    persisted_refused_access_effects, newly_refused_access_effects
                )
                await self._write_pending_refused_access_changes(
                    persisted_refused_access_effects
                )
            elif cleared_prior_refusal:
                await self._write_pending_refused_access_changes(
                    persisted_refused_access_effects
                )

            # Server-side confirmation gate for destructive tools and, once the turn
            # carries outside content, every other change: suspend execution and
            # persist the exact proposed call until a subsequent user turn
            # explicitly confirms it. That answer also covers the further changes
            # the question named, except those that delete or leave the workspace.
            suspended_destructive_calls: list[dict[str, Any]] = []
            held_tools: list[Any] = []
            proposals: list[str] = []
            step_calls: set[tuple[str, str]] = set()
            for exec_info in tool_executions:
                tool = exec_info["tool"]
                if exec_info.get(
                    "refused_access_change"
                ) or not _requires_turn_confirmation(tool, outside_content=True):
                    continue
                digest = args_digest(_canonical_tool_args(exec_info["args"]))
                call_key = (exec_info["tool_name"], digest)
                confirmed = call_key in self._confirmed_destructive_calls
                if confirmed or (
                    call_key not in self._settled_calls
                    and self._answer_covers(tool, exec_info["args"])
                ):
                    # Use up the answer even when this turn holds no outside
                    # content yet, so a repeat of the same call is held again.
                    self._confirmed_destructive_calls.discard(call_key)
                    self._settled_calls.add(call_key)
                    step_calls.add(call_key)
                    exec_info["settled_call"] = call_key
                    continue
                if call_key in step_calls:
                    # One answer, one run: the other copy runs in this very step.
                    exec_info["refused_repeat"] = True
                    continue
                if not _requires_turn_confirmation(
                    tool,
                    outside_content=turn_has_outside_content
                    or call_key in self._settled_calls,
                ):
                    continue
                exec_info["requires_confirmation"] = True
                held_tools.append(tool)
                safe_params = exec_info.get(
                    "safe_params", redact_params(exec_info["args"])
                )
                if any(
                    call_key == (held["tool_name"], held["args_digest"])
                    for held in suspended_destructive_calls
                ):
                    continue
                suspended_destructive_calls.append(
                    {
                        "tool_name": exec_info["tool_name"],
                        "args": safe_params,
                        "args_digest": digest,
                    }
                )
                proposal = (
                    f"`{exec_info['tool_name']}` with parameters "
                    f"`{_canonical_tool_args(safe_params)}`"
                )
                if exec_info["tool_name"] in MEMBER_REMOVAL_TOOLS:
                    removal = await database_sync_to_async(describe_member_removal)(
                        exec_info["tool_name"], exec_info["args"], self.tool_context
                    )
                    proposals.append(f"- {removal}.\n  {proposal}")
                    continue
                proposals.append(
                    f"- {proposal}"
                    + (DESTRUCTIVE_WARNING if _is_destructive_tool(tool) else "")
                )

            follow_ups: list[str] = []
            if suspended_destructive_calls:
                follow_ups = self._follow_up_changes(held_tools, skill)
                # What the turn after the "yes" needs to finish this request.
                same_request = reply == "confirm" or held_request.get("tool_name") in {
                    tool.name for tool in held_tools
                }
                earlier = held_request if same_request else {}
                held_context: dict[str, Any] = {
                    "mode": earlier.get("mode") or self.mode,
                    "follow_ups": follow_ups,
                }
                skill_id = getattr(skill, "id", None) or earlier.get("skill_id")
                if skill_id is not None:
                    held_context["skill_id"] = str(skill_id)
                await self._write_pending_destructive_confirmations(
                    [{**call, **held_context} for call in suspended_destructive_calls]
                )
                for exec_info in tool_executions:
                    if exec_info.get("requires_confirmation"):
                        await send_callback(
                            {
                                "type": "confirmation_required",
                                "data": {
                                    "message_id": assistant_message_id,
                                    "call_id": exec_info["call_id"],
                                    "tool_name": exec_info["tool_name"],
                                    "params": exec_info.get(
                                        "safe_params", redact_params(exec_info["args"])
                                    ),
                                    "step": exec_info["step"],
                                },
                            }
                        )

            # Execute all tool calls in parallel
            async def _run_tool(exec_info):
                if background_guard is not None:
                    self.tool_context = await background_guard.checkpoint()
                if exec_info.get("refused_access_change"):
                    return exec_info["refused_access_change"], True
                if exec_info.get("refused_repeat"):
                    return (
                        f"Not run a second time: this exact '{exec_info['tool_name']}' "
                        f"call already runs in this step. Change its parameters if you "
                        f"need another one.",
                        True,
                    )
                if exec_info.get("requires_confirmation"):
                    proposed_args = json.dumps(
                        exec_info.get("safe_params", redact_params(exec_info["args"]))
                        or {},
                        sort_keys=True,
                        default=str,
                    )
                    warning = (
                        DESTRUCTIVE_WARNING
                        if _is_destructive_tool(exec_info["tool"])
                        else ""
                    )
                    return (
                        f"Confirmation required before running "
                        f"'{exec_info['tool_name']}' with parameters {proposed_args}"
                        f"{warning}. No changes were made.",
                        True,
                    )
                if exec_info["tool"]:
                    refusal = await self._workspace_refusal()
                    if refusal is not None:
                        self.workspace_ended = True
                        return refusal.content, True
                    budget: float = self.BUILTIN_TOOL_TIMEOUT_SECONDS
                    try:
                        tool = exec_info["tool"]
                        from ee.falcon_ai._compat import background_tool_denial

                        denial = background_tool_denial(tool, self.tool_context)
                        if denial is not None:
                            return denial.content, denial.is_error
                        # MCP tools: use async path directly (no thread pool blocking)
                        if hasattr(tool, "async_execute"):
                            budget = tool_timeout_seconds(
                                tool, self.MCP_TOOL_TIMEOUT_SECONDS
                            )
                            (
                                content,
                                is_err,
                                one_time_display,
                            ) = await self._dispatch_mcp_tool(
                                tool,
                                exec_info["tool_name"],
                                exec_info["args"],
                            )
                            exec_info["one_time_display"] = one_time_display
                            return content, is_err
                        else:
                            # Built-in tools: run in thread pool with write reconciliation
                            budget = tool_timeout_seconds(
                                tool, self.BUILTIN_TOOL_TIMEOUT_SECONDS
                            )
                            (
                                content,
                                is_err,
                                one_time_display,
                            ) = await self._dispatch_builtin_tool(
                                tool,
                                exec_info["tool_name"],
                                exec_info["args"],
                            )
                            exec_info["one_time_display"] = one_time_display
                            return content, is_err
                    except TimeoutError:
                        return (
                            f"Tool '{exec_info['tool_name']}' timed out after "
                            f"{budget:g}s",
                            True,
                        )
                elif tools_override is not None:
                    name = exec_info["tool_name"]
                    refusal = ToolResult.permission_denied(
                        f"Tool '{name}' is not enabled for this run."
                    )
                    return refusal.content, refusal.is_error
                else:
                    # Suggest similar tools from the current mode to help the
                    # model self-correct.
                    suggestions = self._find_similar_tools(exec_info["tool_name"])
                    if exec_info.get("unentitled_or_unknown"):
                        hint = f"Tool '{exec_info['tool_name']}' not found."
                    else:
                        hint = (
                            f"Tool '{exec_info['tool_name']}' is not available in "
                            f"'{self.mode}' mode."
                        )
                    if suggestions:
                        hint += f" Did you mean: {', '.join(suggestions)}?"
                    return hint, True

            if background_guard is not None:
                # A revoked background job must not launch remaining siblings or
                # feed a terminal authorization outcome back to the model.
                results = []
                for ei in tool_executions:
                    results.append(await _run_tool(ei))
            else:
                results = await asyncio.gather(
                    *[_run_tool(ei) for ei in tool_executions],
                    return_exceptions=True,
                )

            # Process results and send tool_call_result events
            if any(
                not ei.get("requires_confirmation")
                and not ei.get("refused_access_change")
                and ei.get("tool") is not None
                for ei in tool_executions
            ):
                turn_has_outside_content = True
                turn_has_live_outside_content = True
            for exec_info, result in zip(tool_executions, results, strict=False):
                if isinstance(result, Exception):
                    logger.error(
                        "tool_execution_exception",
                        tool=exec_info["tool_name"],
                        error=str(result),
                        traceback=traceback.format_exception(
                            type(result), result, result.__traceback__
                        ),
                    )
                    result_text = self._sanitize_tool_exception(result).content
                    is_error = True
                else:
                    result_text, is_error = result
                    timed_out = f"Tool '{exec_info['tool_name']}' timed out after"
                    settled_call = exec_info.get("settled_call")
                    if (
                        is_error
                        and settled_call is not None
                        and not result_text.startswith(timed_out)
                    ):
                        # Refused, so nothing was changed: the same call may be
                        # tried again within the changes the user agreed to. After
                        # a timeout it may have been, so that repeat is held.
                        self._settled_calls.discard(settled_call)

                if is_error:
                    iteration_errors += 1

                result_summary = self._build_result_summary(
                    exec_info["tool_name"], result_text, is_error
                )

                # Re-verify workspace access before delivering any tool result
                # or one-time credential; access can end while a tool is running
                # or between credential issuance and delivery.
                can_deliver = await self._recheck_workspace_access()
                if can_deliver:
                    await send_callback(
                        {
                            "type": "tool_call_result",
                            "data": {
                                "message_id": assistant_message_id,
                                "call_id": exec_info["call_id"],
                                "tool_name": exec_info["tool_name"],
                                "status": "error" if is_error else "completed",
                                "result_summary": result_summary,
                                "result_full": result_text[:2000],
                                "step": exec_info["step"],
                            },
                        }
                    )

                # One-time text (e.g. a new credential) replaces the result
                # shown for this call on the live client only. It never joins
                # the model messages, the replayable events or the saved log.
                # Never sent once workspace access has ended.
                one_time_display = exec_info.get("one_time_display")
                if (
                    can_deliver
                    and one_time_display
                    and not is_error
                    and one_time_callback
                    and await self._recheck_workspace_access()
                ):
                    await one_time_callback(
                        {
                            "type": "tool_call_result",
                            "data": {
                                "message_id": assistant_message_id,
                                "call_id": exec_info["call_id"],
                                "tool_name": exec_info["tool_name"],
                                "status": "completed",
                                "result_summary": result_summary,
                                "result_full": one_time_display,
                                "step": exec_info["step"],
                            },
                        }
                    )

                all_tool_calls_log.append(
                    {
                        "call_id": exec_info["call_id"],
                        "tool_name": exec_info["tool_name"],
                        "tool_description": exec_info["tool_description"],
                        "params": exec_info.get(
                            "safe_params", redact_params(exec_info["args"])
                        ),
                        "status": "error" if is_error else "completed",
                        "result_summary": result_summary,
                        "result_full": result_text[:2000],
                        "step": exec_info["step"],
                    }
                )

                # Emit widget_render event for render_widget tool calls
                if (
                    can_deliver
                    and exec_info["tool_name"] == "render_widget"
                    and not is_error
                ):
                    try:
                        widget_data = json.loads(result_text)
                        widget_event = {
                            "type": "widget_render",
                            "data": {
                                "message_id": assistant_message_id,
                                "action": widget_data.get("action", "add"),
                            },
                        }
                        if "widget" in widget_data:
                            widget_event["data"]["widget"] = widget_data["widget"]
                        if "widgets" in widget_data:
                            widget_event["data"]["widgets"] = widget_data["widgets"]
                        await send_callback(widget_event)
                    except (json.JSONDecodeError, KeyError, TypeError):
                        pass

                # Clean error messages before sending to LLM, then truncate.
                # Exact span reads and whole prompts keep the wider exact-read budget.
                content_for_llm = result_text
                if is_error:
                    content_for_llm = self._clean_error_message(result_text)
                result_limit = (
                    self.context_manager.MAX_EXACT_RESULT_CHARS
                    if not is_error
                    and is_whole_read(exec_info["tool_name"], exec_info.get("args"))
                    else None
                )
                truncated_result = self.context_manager.truncate_result(
                    content_for_llm, max_chars=result_limit
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": exec_info["tc"]["id"],
                        "content": frame_tool_result(truncated_result),
                    }
                )
                if (
                    messages
                    and messages[0].get("role") == "system"
                    and REPLAYED_BLOCK_NOTICE not in messages[0].get("content", "")
                ):
                    base_sys = messages[0].get("content", "")
                    messages[0]["content"] = (
                        f"{base_sys}\n\n{REPLAYED_BLOCK_NOTICE}"
                        if base_sys
                        else REPLAYED_BLOCK_NOTICE
                    )

                # Check for completion card
                if not is_error and exec_info["tool_name"].startswith("create_"):
                    completion_card = self._build_completion_card(
                        exec_info["tool_name"], result_text
                    )

            # A refused tool call means the workspace can no longer be used:
            # the reply ends with the refusal, before any further model call.
            if self.workspace_ended:
                logger.info(
                    "falcon_reply_ended_workspace_unavailable",
                    conversation_id=str(self.conversation.id),
                    iteration=iteration + 1,
                )
                break

            if suspended_destructive_calls:
                confirmation_prompt = confirmation_question(proposals, follow_ups)
                # Stream the question as reply text: chat clients show only that,
                # and what they show must equal the saved message.
                question = ("\n\n" if full_content else "") + confirmation_prompt
                full_content += question
                self.partial_content = full_content
                self.final_turn_content = confirmation_prompt
                await send_callback(
                    {
                        "type": "text_delta",
                        "data": {
                            "delta": question,
                            "message_id": assistant_message_id,
                        },
                    }
                )
                finish_reason = "confirmation_required"
                break

            # Self-correction: track consecutive errors
            if iteration_errors == len(tool_call_items):
                consecutive_errors += 1
            else:
                consecutive_errors = 0

            if consecutive_errors >= SELF_CORRECTION_THRESHOLD:
                # Deduplicate: skip if the last system message already has a hint
                _last_sys = next(
                    (m for m in reversed(messages) if m.get("role") == "system"),
                    None,
                )
                if _last_sys and "consecutive tool call failures" in _last_sys.get(
                    "content", ""
                ):
                    consecutive_errors = 0
                else:
                    # Build a helpful hint with available tool names
                    available_tools = ", ".join(t.name for t in self.tools[:30])
                    messages.append(
                        {
                            "role": "system",
                            "content": (
                                "STOP: You have had multiple consecutive tool call failures. "
                                "You MUST try a DIFFERENT tool or DIFFERENT parameters. "
                                "Do NOT call the same tool with the same approach again.\n\n"
                                f"Available tools you can use: {available_tools}\n\n"
                                "Common tools: list_datasets, list_eval_templates, whoami, "
                                "list_projects, search_traces, get_usage_overview, "
                                "list_experiments, list_prompt_templates.\n\n"
                                "If you cannot complete the task, explain what went wrong "
                                "and ask the user for help."
                            ),
                        }
                    )
                    consecutive_errors = 0  # reset after hint

            # Repetition detection: warn if same tool called too many times
            tool_name_counts = {}
            for log_entry in all_tool_calls_log:
                tn = log_entry["tool_name"]
                tool_name_counts[tn] = tool_name_counts.get(tn, 0) + 1
            for tn, count in tool_name_counts.items():
                # Once per tool, the first time its count reaches the threshold
                # (a parallel batch can jump past it).
                if count >= REPETITION_THRESHOLD and tn not in repetition_warned:
                    repetition_warned.add(tn)
                    messages.append(
                        {
                            "role": "system",
                            "content": (
                                f"NOTE: You have called '{tn}' {count} times. "
                                "Avoid calling the same tool repeatedly — summarize "
                                "the data you already have and move on. If you need "
                                "more details, explain what you found so far and ask "
                                "the user if they want you to continue."
                            ),
                        }
                    )

            # max_tokens means the model's output was truncated — don't continue the loop
            if finish_reason == "max_tokens":
                logger.warning(
                    "falcon_ai_max_tokens_hit",
                    conversation_id=str(self.conversation.id),
                    iteration=iteration + 1,
                )
                break

        if budget_exhausted:
            logger.warning(
                "falcon_ai_turn_token_budget_reached",
                conversation_id=str(getattr(self.conversation, "id", "")),
                turn_tokens=self.total_input_tokens + self.total_output_tokens,
            )
            # Keep the completed work and tell the user why the reply ended.
            notice = ("\n\n" if full_content else "") + TURN_BUDGET_NOTICE
            full_content += notice
            self.partial_content = full_content
            await send_callback(
                {
                    "type": "text_delta",
                    "data": {"delta": notice, "message_id": assistant_message_id},
                }
            )

        # Send completion card if we have one
        if (
            completion_card
            and not self.workspace_ended
            and not self.conversation_deleted
        ):
            await send_callback(
                {
                    "type": "completion",
                    "data": {
                        "message_id": assistant_message_id,
                        "completion_card": completion_card,
                    },
                }
            )

        # Auto-generate title for new conversations. A title is a model call,
        # so none once the workspace check, turn token budget, credit budget
        # pause, or chat deletion has ended the reply.
        title = None
        if (
            not self.workspace_ended
            and not self._budget_paused
            and not self._turn_budget_reached()
            and not self.conversation_deleted
        ):
            title_allowed = True
            if self.usage_check is not None:
                title_check = await self.usage_check()
                if title_check is not None and not getattr(
                    title_check, "allowed", True
                ):
                    title_allowed = False
            if title_allowed:
                title = await self._maybe_generate_title(
                    user_message,
                    full_content,
                    send_callback,
                    pending_updates=pending_updates,
                )

        # Return data for saving
        return {
            "id": assistant_message_id,
            "content": full_content,
            "tool_calls": all_tool_calls_log,
            "completion_card": completion_card,
            "model_used": model_used,
            "mode": self.mode,
            "input_tokens": self.total_input_tokens,
            "output_tokens": self.total_output_tokens,
            "title": title,
            "finish_reason": finish_reason,
        }

    async def _recheck_workspace_access(self) -> bool:
        """Re-verify live workspace access before delivering tool output or credentials."""
        if self.workspace_ended:
            return False
        if self.workspace_check is None:
            return True
        try:
            allowed = bool(await self.workspace_check())
        except Exception:  # noqa: BLE001 - fail closed on check failure
            allowed = False
        if not allowed:
            self.workspace_ended = True
        return allowed

    async def _maybe_generate_title(
        self, user_message, assistant_response, send_callback, *, pending_updates=None
    ):
        """Generate a short title for new conversations (title == 'New conversation')."""
        if self.conversation.title != "New conversation":
            return None
        if await self._conversation_deleted():
            return None

        try:
            title_messages = [
                {
                    "role": "system",
                    "content": (
                        "Generate a short title (max 6 words) for this conversation. "
                        "Return ONLY the title text, nothing else."
                    ),
                },
                {"role": "user", "content": user_message},
                {
                    "role": "assistant",
                    "content": assistant_response[:500] if assistant_response else "",
                },
            ]
            title_parts = []
            async with aclosing(
                self.llm_client.stream_with_retry(
                    title_messages, tools=None, max_retries=1
                )
            ) as stream:
                async for chunk in stream:
                    usage = chunk.get("usage")
                    if usage:
                        self.total_input_tokens += usage.get("prompt_tokens", 0)
                        self.total_output_tokens += usage.get("completion_tokens", 0)

                    choices = chunk.get("choices", [])
                    if choices:
                        delta = choices[0].get("delta", {})
                        if delta.get("content"):
                            title_parts.append(delta["content"])

            title = "".join(title_parts).strip().strip('"').strip("'")[:100]
            if title:
                if pending_updates is not None:
                    pending_updates["title"] = title
                    return title
                if not await self._save_conversation_title(title):
                    # The stored title was changed meanwhile; keep it.
                    return None
                await send_callback(
                    {
                        "type": "title_generated",
                        "data": {
                            "conversation_id": str(self.conversation.id),
                            "title": title,
                        },
                    }
                )
                return title
        except Exception as e:
            logger.warning("falcon_ai_title_generation_failed", error=str(e))
        return None

    @database_sync_to_async
    def _save_conversation_title(self, title):
        """Save the generated title unless the stored title is no longer the
        default. Returns whether it was saved."""
        if not _falcon_ai_installed():
            return False
        from django.utils import timezone

        from ee.falcon_ai.models import Conversation

        saved = Conversation.no_workspace_objects.filter(
            pk=self.conversation.pk, title="New conversation"
        ).update(title=title, updated_at=timezone.now())
        if saved:
            self.conversation.title = title
        return bool(saved)

    def _find_similar_tools(self, name, max_results=3):
        """Find tools with similar names to help LLM self-correct."""
        all_names = [t.name for t in self.tools]
        # Simple substring matching — find tools that share word parts
        name_parts = set(name.lower().replace("_", " ").split())
        scored = []
        for tool_name in all_names:
            tool_parts = set(tool_name.lower().replace("_", " ").split())
            overlap = len(name_parts & tool_parts)
            if overlap > 0:
                scored.append((overlap, tool_name))
        scored.sort(key=lambda x: -x[0])
        return [s[1] for s in scored[:max_results]]

    def _build_result_summary(self, tool_name, result_text, is_error):
        """Build a short summary from the tool result for display in the UI."""
        if is_error:
            first_line = result_text.split("\n")[0]
            return first_line[:200] if len(first_line) > 200 else first_line

        # Try to parse JSON and build a meaningful summary
        text = result_text.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                import json as _json

                data = _json.loads(text)
                # Handle docs search results
                if isinstance(data, dict) and "results" in data:
                    results = data["results"]
                    if isinstance(results, list) and results:
                        titles = [
                            r.get("title", "") for r in results[:3] if r.get("title")
                        ]
                        return f"Found {len(results)} docs: {', '.join(titles)}"
                # Handle other JSON
                if isinstance(data, dict):
                    keys = list(data.keys())[:3]
                    return f"Result with {len(data)} fields: {', '.join(keys)}"
                if isinstance(data, list):
                    return f"List with {len(data)} items"
            except Exception:
                pass

        # Find first non-empty, non-bracket line
        for line in text.split("\n"):
            line = line.strip()
            if line and line not in ("{", "}", "[", "]", ","):
                if len(line) <= 150:
                    return line
                return line[:147] + "..."

        return text[:150] if text else "Done"

    async def _workspace_refusal(self) -> ToolResult | None:
        """The refusal for a tool call when the workspace can no longer be used.

        A failed lookup refuses the tool without exposing the lookup error.
        """
        if self.workspace_check is None:
            return None
        workspace_id = (
            str(self.tool_context.workspace.id) if self.tool_context.workspace else None
        )
        try:
            allowed = await self.workspace_check()
        except Exception:
            logger.exception("falcon_workspace_check_failed", workspace_id=workspace_id)
            allowed = False
        if allowed:
            return None
        logger.info(
            "falcon_tool_refused_workspace_unavailable", workspace_id=workspace_id
        )
        return ToolResult.error(
            "Access denied to this workspace", error_code="PERMISSION_DENIED"
        )

    async def _entitled(self, tool) -> bool:
        """Whether the plan covers a tool the model called by name.

        The load step's check on this one tool, off the event loop as there.
        The verdict is kept by tool name for the rest of the run.
        """
        if tool.name not in self._entitlement_verdicts:
            kept = await database_sync_to_async(drop_unentitled_tools)(
                [tool], self.tool_context.organization
            )
            self._entitlement_verdicts[tool.name] = bool(kept)
        return self._entitlement_verdicts[tool.name]

    BUILTIN_TOOL_TIMEOUT_SECONDS = BUILTIN_TOOL_TIMEOUT_SECONDS
    MCP_TOOL_TIMEOUT_SECONDS = MCP_TOOL_TIMEOUT_SECONDS

    @staticmethod
    def _prepare_dataset_append_args(
        args: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        """Attach deterministic row IDs derived from a stable operation_id.

        Returns (operation_id, sanitized_args_without_operation_id). Two
        separate logical appends without an operation_id receive distinct
        operation_ids so identical cell values still create distinct rows.
        """
        raw = dict(args or {})
        op_id = str(raw.pop("operation_id", "") or "").strip() or str(uuid.uuid4())
        rows = raw.get("rows")
        if isinstance(rows, list):
            prepared_rows = []
            for idx, row in enumerate(rows):
                if isinstance(row, dict) and not row.get("id"):
                    row_copy = dict(row)
                    row_copy["id"] = str(
                        uuid.uuid5(_DATASET_APPEND_NAMESPACE, f"{op_id}:{idx}")
                    )
                    prepared_rows.append(row_copy)
                else:
                    prepared_rows.append(row)
            raw["rows"] = prepared_rows
        return op_id, raw

    async def _dispatch_mcp_tool(
        self, tool, tool_name: str, args: dict[str, Any]
    ) -> tuple[str, bool, Any]:
        """Run an async MCP tool using its declared timeout or the MCP default."""
        try:
            params = tool.input_model.model_validate(args or {})
        except (ValidationError, TypeError, ValueError) as exc:
            return f"Invalid parameters: {exc}", True, None
        timeout = tool_timeout_seconds(tool, self.MCP_TOOL_TIMEOUT_SECONDS)
        try:
            result = await asyncio.wait_for(
                tool.async_execute(params, self.tool_context),
                timeout=timeout,
            )
        except TimeoutError:
            return (
                f"Tool '{tool_name}' timed out after {timeout:g}s",
                True,
                None,
            )
        return (
            result.content if result else "No result",
            result.is_error if result else True,
            getattr(result, "one_time_display", None) if result else None,
        )

    async def _dispatch_builtin_tool(
        self, tool, tool_name: str, args: dict[str, Any]
    ) -> tuple[str, bool, Any]:
        """Run a built-in tool with deadline handling and write reconciliation."""
        timeout = tool_timeout_seconds(tool, self.BUILTIN_TOOL_TIMEOUT_SECONDS)
        if tool_name == "add_dataset_rows":
            op_id, prepared_args = self._prepare_dataset_append_args(args)
            pending = self._pending_dataset_appends.get(op_id)
            if pending is not None:
                task = pending["task"]
                if not task.done():
                    done, _ = await asyncio.wait({task}, timeout=timeout)
                    if task not in done:
                        return (
                            f"Tool '{tool_name}' is still running after {timeout:g}s; "
                            "its outcome is unknown. Retry with "
                            f"operation_id='{op_id}' to reconcile without "
                            "creating duplicate rows.",
                            True,
                            None,
                        )
                self._pending_dataset_appends.pop(op_id, None)
                try:
                    committed = task.result()
                    if committed and not committed.is_error:
                        return (
                            committed.content,
                            False,
                            getattr(committed, "one_time_display", None),
                        )
                except Exception as exc:  # noqa: BLE001 - fall through to idempotent retry
                    logger.warning(
                        "dataset_append_reconcile_fallback",
                        operation_id=op_id,
                        error=str(exc),
                    )

            task = asyncio.create_task(self._execute_tool(tool, prepared_args))
            done, _ = await asyncio.wait({task}, timeout=timeout)
            if task not in done:
                self._pending_dataset_appends[op_id] = {
                    "task": task,
                    "args": prepared_args,
                }
                return (
                    f"Tool '{tool_name}' timed out after {timeout:g}s while the write "
                    "was still running; its outcome is unknown. Retry with "
                    f"operation_id='{op_id}' to reconcile the committed result "
                    "without creating duplicate rows.",
                    True,
                    None,
                )
            result = task.result()
            return (
                result.content if result else "No result",
                result.is_error if result else True,
                getattr(result, "one_time_display", None) if result else None,
            )

        try:
            result = await asyncio.wait_for(
                self._execute_tool(tool, args),
                timeout=timeout,
            )
        except TimeoutError:
            return (
                f"Tool '{tool_name}' timed out after {timeout:g}s",
                True,
                None,
            )
        return (
            result.content if result else "No result",
            result.is_error if result else True,
            getattr(result, "one_time_display", None) if result else None,
        )

    async def _execute_tool(self, tool, params):
        """Execute a built-in tool, running pure network tools off the DB executor."""
        if not getattr(tool, "uses_database", True):
            dispatch_context, denial = await AgentLoop.__dict__[
                "_prepare_non_db_tool_context"
            ](self, tool)
            if denial is not None:
                return denial
            return await asyncio.to_thread(
                AgentLoop._run_non_db_tool, self, tool, params, dispatch_context
            )
        return await AgentLoop.__dict__["_execute_db_tool"](self, tool, params)

    @database_sync_to_async
    def _prepare_non_db_tool_context(self, tool):
        """Run lightweight DB access checks before dispatching a non-DB tool off-executor."""
        from accounts.models.user import User
        from ee.falcon_ai._compat import background_tool_denial
        from ee.falcon_ai.mcp_tools import MCPToolWrapper

        context = self.tool_context
        background_guard = getattr(context, "background_analysis", None)
        if background_guard is not None:
            context = background_guard.check()
        denial = background_tool_denial(tool, context)
        if denial is not None:
            return None, denial
        dispatch_context = context
        if (
            not getattr(context, "interactive_falcon_socket", False)
            and not isinstance(tool, MCPToolWrapper)
            and context.workspace is not None
            and not workspace_access_allowed(context, context.workspace)
        ):
            from dataclasses import replace

            dispatch_context = replace(context, workspace=None)
        if getattr(
            dispatch_context, "interactive_falcon_socket", False
        ) and not isinstance(tool, MCPToolWrapper):
            active_user = (
                dispatch_context.user is not None
                and User.objects.filter(
                    pk=dispatch_context.user.pk, is_active=True
                ).exists()
            )
            allowed = active_user and (
                workspace_access_allowed(dispatch_context, dispatch_context.workspace)
                if dispatch_context.workspace is not None
                else acts_in_organization(
                    dispatch_context.user, dispatch_context.organization
                )
            )
            if not allowed:
                return None, ToolResult.error(
                    "Access to this workspace has been revoked.",
                    error_code="workspace_access_revoked",
                )
        return dispatch_context, None

    def _run_non_db_tool(self, tool, params, dispatch_context):
        """Execute a non-DB tool outside Channels single-thread DB executor."""
        try:
            with authenticated_tool_scope(dispatch_context):
                return tool.run(params, dispatch_context)
        except Exception as e:
            logger.exception(
                "tool_execution_error",
                tool=tool.name,
                error=str(e),
                error_type=type(e).__name__,
            )
            # Same masking as a database tool: never return raw exception text.
            return AgentLoop._sanitize_tool_exception(e)

    def _run_db_tool_sync(self, tool, params):
        """Execute a tool synchronously (tools use Django ORM)."""
        from accounts.models.user import User
        from ee.falcon_ai.mcp_tools import MCPToolWrapper

        context = self.tool_context
        background_guard = getattr(context, "background_analysis", None)
        if background_guard is not None:
            # Check inside the executing thread, not before queueing it. Keep
            # terminal failures outside the tool-error catch/retry path below.
            context = background_guard.check()
        from ee.falcon_ai._compat import background_tool_denial

        denial = background_tool_denial(tool, context)
        if denial is not None:
            return denial
        try:
            dispatch_context = context
            if (
                not getattr(context, "interactive_falcon_socket", False)
                and not isinstance(tool, MCPToolWrapper)
                and context.workspace is not None
                and not workspace_access_allowed(context, context.workspace)
            ):
                from dataclasses import replace

                dispatch_context = replace(context, workspace=None)
            with authenticated_tool_scope(dispatch_context):
                # Cached socket contexts are not proof of current access. MCP
                # wrappers retain their own live connector gate and error shape.
                # Background jobs can carry a user without acting as that user.
                if getattr(
                    dispatch_context, "interactive_falcon_socket", False
                ) and not isinstance(tool, MCPToolWrapper):
                    # Recheck after turn admission: a tool can deactivate the
                    # cached user while leaving their memberships active.
                    active_user = (
                        dispatch_context.user is not None
                        and User.objects.filter(
                            pk=dispatch_context.user.pk, is_active=True
                        ).exists()
                    )
                    allowed = active_user and (
                        workspace_access_allowed(
                            dispatch_context, dispatch_context.workspace
                        )
                        if dispatch_context.workspace is not None
                        else acts_in_organization(
                            dispatch_context.user, dispatch_context.organization
                        )
                    )
                    if not allowed:
                        return ToolResult.error(
                            "Access to this workspace has been revoked.",
                            error_code="workspace_access_revoked",
                        )
                return tool.run(params, dispatch_context)
        except Exception as e:
            if background_guard is not None:
                background_guard.check()
            logger.error(
                "tool_execution_error",
                tool=tool.name,
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )
            return AgentLoop._sanitize_tool_exception(e)

    _execute_db_tool = database_sync_to_async(
        _run_db_tool_sync,
        thread_sensitive=False,
        executor=_FALCON_DB_TOOL_EXECUTOR,
    )

    # Preserve the synchronous `.func` accessor for callers that invoke the
    # underlying database-tool body directly inside a synchronous transaction.
    _execute_tool.func = _execute_db_tool.func  # type: ignore[attr-defined]

    @staticmethod
    def _sanitize_tool_exception(exc: Exception) -> ToolResult:
        """Return a safe, user-facing ToolResult for unhandled tool exceptions.

        Full exception details are logged server-side; raw DB/SQL errors,
        stack traces, and unexpected internal failures are never leaked into
        Falcon replies. Safe validation / schema-hint errors remain actionable.
        """
        from django.core.exceptions import ValidationError as DjangoValidationError
        from django.db import DatabaseError

        validation_types: list[type[BaseException]] = [DjangoValidationError]
        try:
            from pydantic import ValidationError as _PydanticValidationError

            validation_types.append(_PydanticValidationError)
        except ImportError:
            pass

        try:
            from rest_framework.exceptions import ValidationError as _DRFValidationError

            validation_types.append(_DRFValidationError)
        except ImportError:
            pass

        if isinstance(exc, DatabaseError):
            return ToolResult.error(
                "A database error occurred while executing this tool. Please try again.",
                error_code="DATABASE_ERROR",
            )

        raw_message = str(exc) or ""
        _internal_leak_pattern = re.compile(
            r"(Traceback \(most recent call last\)|"
            r"\b(?:SELECT|INSERT\s+INTO|UPDATE\s+\S+\s+SET|DELETE\s+FROM)\b|"
            r"\bpsycopg\d?\b|\bOperationalError\b|\bProgrammingError\b|"
            r"LINE\s+\d+:|DETAIL:\s|relation\s+\"[^\"]+\")",
            re.IGNORECASE,
        )

        is_validation = isinstance(
            exc,
            (ValueError, *validation_types),
        )
        has_schema_hint = "Expected schema:" in raw_message

        if (
            (is_validation or has_schema_hint)
            and raw_message
            and not _internal_leak_pattern.search(raw_message)
        ):
            return ToolResult.error(
                AgentLoop._clean_error_message(raw_message),
                error_code="VALIDATION_ERROR",
            )

        return ToolResult.error(
            "An internal error occurred while executing this tool. Please try again.",
            error_code="TOOL_EXECUTION_ERROR",
        )

    @staticmethod
    def _clean_error_message(error_text):
        """Simplify verbose error messages while keeping actionable info."""
        import re

        # If the error contains our schema hint ("Expected schema:"), keep it intact
        # — the LLM needs this to self-correct
        if "Expected schema:" in error_text:
            # Just truncate the raw Pydantic error but keep the schema + "You sent"
            parts = error_text.split("\n\nExpected schema:")
            if len(parts) == 2:
                # Shorten the Pydantic error itself
                pydantic_part = parts[0]
                fields = re.findall(r"(\w+)\s+Field required", pydantic_part)
                if fields:
                    pydantic_short = f"Missing required fields: {', '.join(fields)}"
                else:
                    pydantic_short = pydantic_part[:200]
                return f"{pydantic_short}\n\nExpected schema:{parts[1]}"

        # Remove stack traces — keep only the final error line
        if "Traceback" in error_text:
            lines = error_text.split("\n")
            for line in reversed(lines):
                if line.strip() and not line.startswith(" "):
                    return line.strip()

        # Remove URLs from error messages
        error_text = re.sub(r"https?://\S+", "", error_text).strip()

        # Truncate overly long errors
        if len(error_text) > 500:
            return error_text[:497] + "..."

        return error_text

    def _build_completion_card(self, tool_name, result_text):
        """Build a completion card for create actions.

        Catalog tools return API JSON, so the primary entity id is the first
        ``"id": "<uuid>"`` field; native tools render ids in backticks. Either
        is used to deep-link to the detail page. Otherwise we fall back to
        `path_prefix` (list page).
        """
        action_map = {
            "create_dataset": {
                "title": "Dataset created",
                "action_label": "Go to dataset",
                "path_prefix": "/dashboard/develop/",
                "detail_path": "/dashboard/develop/{id}",
            },
            "create_dataset_with_columns": {
                "id_field": "dataset_id",
                "title": "Dataset created",
                "action_label": "Go to dataset",
                "path_prefix": "/dashboard/develop/",
                "detail_path": "/dashboard/develop/{id}",
            },
            "create_annotation_queue": {
                "title": "Annotation queue created",
                "action_label": "Go to annotation queues",
                "path_prefix": "/dashboard/annotations/queues",
            },
            "create_dataset_column": {
                "title": "Column added",
                "action_label": "Go to datasets",
                "path_prefix": "/dashboard/develop/",
            },
            "create_eval_template": {
                "title": "Evaluation template created",
                "action_label": "Go to evaluation",
                "path_prefix": "/dashboard/evaluations/",
                "detail_path": "/dashboard/evaluations/{id}",
            },
            "create_eval_config": {
                "title": "Evaluation added to the project",
                "action_label": "Go to eval tasks",
                "path_prefix": "/dashboard/tasks/",
            },
            "create_eval_task": {
                "title": "Eval task created",
                "action_label": "Go to task",
                "path_prefix": "/dashboard/tasks/",
                "detail_path": "/dashboard/tasks/{id}",
            },
            "create_experiment": {
                "title": "Experiment created",
                "action_label": "Go to experiment",
                "path_prefix": "/dashboard/develop/",
                "detail_path": "/dashboard/develop/experiment/{id}/data",
            },
            "create_prompt_template": {
                "title": "Prompt template created",
                "action_label": "Go to prompt",
                "path_prefix": "/dashboard/workbench/",
                "detail_path": "/dashboard/workbench/create/{id}",
            },
            "create_prompt_with_text": {
                "title": "Prompt created",
                "action_label": "Go to prompt",
                "path_prefix": "/dashboard/workbench/",
                "detail_path": "/dashboard/workbench/create/{id}",
            },
            "create_optimization_run": {
                "title": "Optimization run created",
                "action_label": "Go to prompts",
                "path_prefix": "/dashboard/workbench/",
            },
            "create_agent": {
                "title": "Agent definition created",
                "action_label": "Go to agent definition",
                "path_prefix": "/dashboard/simulate/agent-definitions/",
                "detail_path": "/dashboard/simulate/agent-definitions/{id}",
            },
            "create_environment_build": {
                "title": "Environment build started",
                "action_label": "Go to environments",
                "path_prefix": "/dashboard/simulate/environments",
            },
            "create_environment_agent_version": {
                "title": "Agent version created",
                "action_label": "Go to environments",
                "path_prefix": "/dashboard/simulate/environments",
            },
            # Dashboards are routed at /dashboard/dashboards/:dashboardId, a
            # sibling of observe rather than a child of it (see
            # frontend/src/routes/sections/dashboard.jsx).
            "create_dashboard": {
                "title": "Dashboard created",
                "action_label": "Go to dashboard",
                "path_prefix": "/dashboard/dashboards/",
                "detail_path": "/dashboard/dashboards/{id}",
            },
            "create_dashboard_widget": {
                "title": "Widget added",
                "action_label": "Go to dashboards",
                "path_prefix": "/dashboard/observe/",
            },
            "create_alert_rule": {
                "title": "Alert rule created",
                "action_label": "Go to alerts",
                "path_prefix": "/dashboard/alerts",
            },
            "create_error_feed_alert_rule": {
                "title": "Error Feed alert created",
                "action_label": "Go to Error Feed alerts",
                "path_prefix": "/dashboard/error-feed/alerts",
            },
            "create_workspace": {
                "title": "Workspace created",
                "action_label": "Go to settings",
                "path_prefix": "/dashboard/settings/",
            },
        }
        if tool_name == "create_alert_rule" and _ERROR_FEED_RULE.search(
            result_text or ""
        ):
            # One tool makes both kinds of rule; each has its own page.
            tool_name = "create_error_feed_alert_rule"
        card_info = action_map.get(
            tool_name,
            {
                "title": f"{tool_name.replace('create_', '').replace('_', ' ').title()} created",
                "action_label": "View",
                "path_prefix": "/dashboard/get-started/",
            },
        )

        action_path = card_info["path_prefix"]
        detail_template = card_info.get("detail_path")
        if detail_template:
            entity_id = _extract_primary_entity_id(
                result_text, card_info.get("id_field", "id")
            )
            if entity_id:
                action_path = detail_template.format(id=entity_id)

        return {
            "title": card_info["title"],
            "status": "completed",
            "action_label": card_info["action_label"],
            "action_path": action_path,
        }
