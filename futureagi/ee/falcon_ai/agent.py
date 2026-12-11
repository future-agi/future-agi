import asyncio
import dataclasses
import json
import re
import traceback
import uuid
from collections.abc import Callable, Coroutine
from typing import Any

import structlog
from channels.db import database_sync_to_async

from ai_tools.base import ToolContext, ToolResult
from ee.falcon_ai.context_manager import ContextManager
from ee.falcon_ai.llm_client import FalconLLMClient
from ee.falcon_ai.memory_access import review_gate_on
from ee.falcon_ai.modes import (
    detect_mode,
    filter_tools_for_message,
    load_tools_for_mode,
)
from ee.falcon_ai.prompt_builder import PromptBuilder
from ee.falcon_ai.tool_guard import (
    changes_data,
    held_back_message,
    history_has_stored_content,
    not_offered_message,
    offers_stored_content,
    reads_stored_content,
    skill_is_platform_authored,
    summary_is_clean,
    summary_read_stored_content,
    wrap_stored_content,
)
from ee.falcon_ai.user_content import join_user_content
from ee.licensing.activation_client import ManagedServiceError
from tfc.middleware.workspace_context import workspace_context

logger = structlog.get_logger(__name__)

SELF_CORRECTION_THRESHOLD = 3  # inject hint after this many consecutive errors
REPETITION_THRESHOLD = 3  # warn if same tool called this many times

_UUID = r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
_UUID_IN_BACKTICKS = re.compile(rf"`{_UUID}`")
_JSON_ID_FIELD = re.compile(rf'"id"\s*:\s*"{_UUID}"')


def _extract_primary_entity_id(result_text: str) -> str | None:
    if not result_text:
        return None
    if result_text.lstrip().startswith("{"):
        try:
            payload = json.loads(result_text)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            top_level = payload.get("id")
            if isinstance(top_level, str) and re.fullmatch(_UUID, top_level):
                return top_level
    match = _JSON_ID_FIELD.search(result_text) or _UUID_IN_BACKTICKS.search(result_text)
    return match.group(1) if match else None


class AgentLoop:
    # Pure safety circuit breaker — should never be hit.
    # The token budget warning (at 80% of MAX_TURN_TOKENS) is the real stopping mechanism.
    MAX_ITERATIONS = 200
    # Token budget per turn — warn model when approaching this
    MAX_TURN_TOKENS = 500000

    def __init__(
        self,
        tool_context: ToolContext,
        conversation,
        workspace_check: Callable[[], Coroutine[Any, Any, bool]] | None = None,
    ):
        self.tool_context = tool_context
        self.conversation = conversation
        # Chat sockets pass their workspace gate. It runs before every tool
        # call, so a turn admitted before its workspace was deleted, or before
        # access ended, cannot start a tool there afterwards.
        self.workspace_check = workspace_check
        # Set once the check refuses a tool call: the reply ends there, with no
        # further model call.
        self.workspace_ended = False
        self.llm_client = FalconLLMClient()
        self.prompt_builder = PromptBuilder()
        self.context_manager = ContextManager()
        self.tools = []
        self.mode = "general"
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self._cached_openai_tools = None
        self._budget_warned = False
        # Partial state — accessible after cancellation for saving
        self.partial_content = ""
        self.model_used = ""
        # Text of the last turn alone; ``partial_content`` joins all turns.
        self.final_turn_content = ""
        self.partial_tool_calls = []
        self.assistant_message_id = None
        # Set once a tool result carrying stored records entered this turn;
        # from then on tools that change data are not run (see tool_guard).
        self.stored_content_read = False
        # The hold comes from something present in every turn of this chat (a
        # skill members can edit, an unapproved connector or unapproved memory
        # with the review gate on, a summary built from stored content), so
        # the held message does not tell the user to send the request again.
        self.hold_is_persistent = False
        # Set by _load_memories when a loaded memory is not trusted. It makes
        # what the assistant writes unclean whatever the review gate says.
        self.untrusted_memory_loaded = False
        # A tool of a connector no current approval covers is offered, which
        # happens only with the review gate on (off, such tools are left out
        # of the turn): its names and descriptions are in front of the model,
        # so what the assistant writes is unclean and the turn is held.
        self.untrusted_connector_offered = False
        # A summary recorded as built from stored content holds this turn
        # (review gate on): the held message then names it.
        self.hold_from_summary = False
        # The conversation's compacted summary is not recorded as clean (built
        # from turns that read stored content, or of unknown origin). Text the
        # assistant writes then is not clean input
        # (ToolContext.assistant_input_trusted).
        self.summary_untrusted = False
        # A message replayed in this turn carries stored content: its turn
        # read some, or it shows a saved summary of a stored-content tool's
        # result (tool_guard.history_has_stored_content). Text the assistant
        # writes is then not clean input, and the turn is recorded as having
        # read stored content, so the taint outlives the replayed message.
        self.replay_untrusted = False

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

        Sets ``untrusted_memory_loaded`` when any loaded memory is not trusted
        for this user (ee.falcon_ai.memory_access); the turn then starts with
        tools that change data held. If provenance cannot be read, the
        memories count as untrusted.
        """
        from ee.falcon_ai.memory_access import untrusted_memory_loaded
        from ee.falcon_ai.models import FalconMemory

        user = self.tool_context.user
        workspace = self.tool_context.workspace
        organization = self.tool_context.organization
        self.untrusted_memory_loaded = False
        try:
            if user is None or workspace is None:
                return []
            if not user.can_access_workspace(workspace):
                return []
            fields = (
                "key",
                "value",
                "needs_review",
                "contributions",
                "approved_by",
                "value_sha256",
            )
            memories = list(
                FalconMemory.no_workspace_objects.filter(
                    organization=organization,
                    workspace=workspace,
                ).only(*fields)[:20]
            )
        except Exception:
            return []
        loaded = [{"key": m.key, "value": m.value} for m in memories]
        try:
            self.untrusted_memory_loaded = untrusted_memory_loaded(
                memories, user, organization
            )
        except Exception:  # noqa: BLE001 - fail closed: counted as untrusted
            logger.warning("falcon_memory_provenance_unreadable")
            self.untrusted_memory_loaded = bool(loaded)
        return loaded

    @database_sync_to_async
    def _load_mcp_tools_sync(self):
        """Load MCP connector tools (sync, called via database_sync_to_async)."""
        from ee.falcon_ai.mcp_tools import load_mcp_tools

        return load_mcp_tools(
            organization=self.tool_context.organization,
            workspace=self.tool_context.workspace,
        )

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
        stored_content_in_prompt: bool = False,
    ):
        """Execute the agent loop with mode detection, parallel tool execution, and retry.

        Args:
            one_time_callback: If provided, receives a tool's ``one_time_display``
                as a ``tool_call_result`` event for the live client only. That
                text is never added to model input, ``send_callback`` events or
                the returned tool call log. Without it the text is dropped.
            system_prompt_override: If provided, replaces the default PromptBuilder
                system prompt. Used by AgentEvaluator to inject eval-specific instructions.
            raise_on_stream_error: Evaluation callers propagate failures instead of
                returning partial content. Chat keeps its error callback behavior.
            tools_override: If provided, only these tools may run. An empty list
                permits no tool calls.
            stored_content_in_prompt: The user message already carries content
                from stored records (attached files, fetched web pages, or the
                data an agent eval judges), so the turn starts with tools that
                change data held, as if a stored-content tool had already run.
                Offering a tool of a connector a member below Admin added or
                edited without a later Admin approval has the same effect.
        """

        self.tool_context.require_foreground_execution()

        # 0. Cluster-RCA delegation. Without a tool override, the cluster-rca skill
        # hands the first turn to the dedicated cluster-analysis agent: it streams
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
            tools_override is None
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
                # The cluster analysis reads stored traces.
                rca_result["stored_content"] = True
                return rca_result

        # Each run is one turn; stored content read in an earlier turn does not
        # hold back the tools of this one, unless a summary recorded as built
        # from such turns is in context (set after compaction below). Content
        # the message itself brings in (attachments, fetched pages, judged
        # eval data) does.
        self.stored_content_read = bool(stored_content_in_prompt)
        self.untrusted_memory_loaded = False
        self.untrusted_connector_offered = False
        self.hold_from_summary = False
        # Earlier turns reach this one through the replayed messages and the
        # summary; both are read after compaction below.
        self.summary_untrusted = not summary_is_clean(self.conversation)
        self.replay_untrusted = False
        # A skill that members can create or edit brings their text into the
        # system prompt and their tool list into the turn (ee.falcon_ai.modes).
        self.hold_is_persistent = False
        if skill is not None and not skill_is_platform_authored(skill):
            self.stored_content_read = True
            self.hold_is_persistent = True

        # 1. Detect mode and load tools. These, with any connector tools added
        # below, are the only tools this turn can run.
        self.mode = detect_mode(context_page, user_message)
        if tools_override is not None:
            self.tools = list(tools_override)
        else:
            self.tools = load_tools_for_mode(self.mode, active_skill=skill)

        # 1b. Load external MCP connector tools (skip when tools are overridden)
        if tools_override is None:
            mcp_tools = await self._load_mcp_tools()
            if mcp_tools:
                seen = {t.name for t in self.tools}
                for mt in mcp_tools:
                    if mt.name not in seen:
                        self.tools.append(mt)
                        seen.add(mt.name)

        # A connector whose current content no Admin approved brings tool
        # names and descriptions that members or its server chose. With the
        # review gate off its tools are not offered at all, from whichever
        # list they came: that text never reaches the model, a call by name is
        # refused as not offered, and nothing is held or made unclean because
        # of it. With the gate on they are offered and hold changes (below).
        if not review_gate_on():
            self.tools = [
                t
                for t in self.tools
                if getattr(t, "description_is_stored_content", False) is not True
            ]

        # Two-tier tool system (like Claude Code):
        # Tier 1: Always-loaded tools — sent to API in every request
        # Tier 2: Deferred tools — only names in system prompt, loaded via tool_search
        total_tools_available = len(self.tools)
        self._all_tools = list(self.tools)  # Keep full list for tool_search

        # Only with the review gate on can a tool of a connector whose current
        # content no Admin approved still be here. Its names and descriptions
        # are content from stored records: what the assistant writes is
        # unclean, and the turn starts with tools that change data held, in
        # every turn while it is offered. (What a connector tool returns arms
        # the hold when it runs, whatever the gate says.)
        self.untrusted_connector_offered = offers_stored_content(self._all_tools)
        if self.untrusted_connector_offered and review_gate_on():
            self.stored_content_read = True
            self.hold_is_persistent = True

        # Extract recent tool names for continuity
        recent_tool_names = set()
        for msg in history_messages[-6:]:
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("tool_name"):
                    recent_tool_names.add(tc["tool_name"])

        # Filter to ~40 active tools (sent to API with full schemas)
        self.tools = filter_tools_for_message(
            self.tools, user_message, recent_tool_names, max_tools=40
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
            # The prompt carries memories as content from stored records.
            # Unless every loaded memory is trusted for this user (written
            # only by active Admins or Owners, approved by one, or written by
            # this user), what the assistant writes is unclean, and with the
            # review gate on the turn starts held (ee.falcon_ai.memory_access).
            if self.untrusted_memory_loaded and review_gate_on():
                self.stored_content_read = True
                self.hold_is_persistent = True
            workspace_name = (
                self.tool_context.workspace.name
                if self.tool_context.workspace
                else None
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

            # Imagine mode: append instruction from frontend context
            extra = ctx_info.get("extra") or {}
            if extra.get("instruction"):
                context_str += f"\n\n## Mode Instructions\n{extra['instruction']}"

            system_prompt = self.prompt_builder.build(
                mode=self.mode,
                skill=skill,
                memories=memories,
                tools=self.tools,
                context=context_str,
                workspace_name=workspace_name,
                user_email=user_email,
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
        # Compaction may have replaced the summary.
        self.summary_untrusted = not summary_is_clean(self.conversation)
        # A summary recorded as built from stored content is in front of the
        # model in this and every later turn: with the review gate on, the
        # turn starts held. Its hashes are recorded either way (compaction),
        # and it makes what the assistant writes unclean either way
        # (summary_untrusted).
        self.hold_from_summary = bool(
            summary_read_stored_content(self.conversation) and review_gate_on()
        )
        if self.hold_from_summary:
            self.stored_content_read = True
            self.hold_is_persistent = True
        # The messages replayed below (the light-compacted ones keep their
        # mark) decide whether earlier turns' stored content is in context.
        self.replay_untrusted = history_has_stored_content(history_messages, "")

        # 4. Build messages with context management
        messages = self.context_manager.prepare_messages(
            system_prompt,
            history_messages,
            user_message,
            context_summary=self.conversation.context_summary,
        )

        self._apply_precontent_to_last_user_message(
            messages,
            precontent_blocks,
            file_images,
        )

        # No mid-conversation system messages — causes 400 errors with Anthropic API.
        # Tool-use reasoning guidance is in the main system prompt instead.

        openai_tools = self._tools_as_openai_format()
        assistant_message_id = str(uuid.uuid4())
        self.assistant_message_id = assistant_message_id
        full_content = ""
        all_tool_calls_log = []
        completion_card = None
        tool_call_counter = 0
        consecutive_errors = 0

        finish_reason = None
        for iteration in range(self.MAX_ITERATIONS):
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
                async for chunk in self.llm_client.stream_with_retry(
                    messages, openai_tools if openai_tools else None
                ):
                    self.model_used = chunk.get("model") or self.model_used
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

                    # Track usage if present in chunk
                    usage = chunk.get("usage")
                    if usage:
                        self.total_input_tokens += usage.get("prompt_tokens", 0)
                        self.total_output_tokens += usage.get("completion_tokens", 0)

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
                                tool_calls_accumulator[idx]["name"] = tc["function"][
                                    "name"
                                ]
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
            # Calls the model made in this batch were chosen before it saw the
            # results of this batch, so only earlier results hold tools back.
            stored_content_before_batch = self.stored_content_read

            for idx, tc in tool_call_items:
                tool_name = tc["name"]
                try:
                    args = json.loads(tc["arguments"]) if tc["arguments"] else {}
                except json.JSONDecodeError:
                    args = {}

                # Only tools offered for this turn run: the active list, then
                # the deferred rest of this mode's list (with an override, both
                # come from the caller). A name registered elsewhere but not
                # offered here is not run.
                tool = next((t for t in self.tools if t.name == tool_name), None)
                if not tool and hasattr(self, "_all_tools"):
                    tool = next(
                        (t for t in self._all_tools if t.name == tool_name), None
                    )
                    if tool:
                        # Auto-load the deferred tool into active list
                        self.tools.append(tool)
                        self._cached_openai_tools = None
                tool_executions.append(
                    {
                        "idx": idx,
                        "tc": tc,
                        "tool_name": tool_name,
                        "tool": tool,
                        "args": args,
                    }
                )
            # Tools that change data wait for a new message once stored content
            # has been read in this turn (see ee.falcon_ai.tool_guard). The
            # call's arguments count: an evaluation setup that also starts the
            # run is held, setup alone is not.
            held_back = [
                bool(
                    exec_info["tool"]
                    and stored_content_before_batch
                    and changes_data(exec_info["tool"], exec_info["args"])
                )
                for exec_info in tool_executions
            ]
            # Another call in this batch that reads stored content turns the
            # hold on for the rest of the turn. A write that still runs beside
            # it was chosen before that result, but what it writes is not
            # clean input for provenance (ee.falcon_ai.memory_access).
            for exec_info in tool_executions:
                exec_info["batch_reads_stored"] = any(
                    other is not exec_info
                    and not other_hold
                    and reads_stored_content(other["tool"])
                    for other, other_hold in zip(
                        tool_executions, held_back, strict=True
                    )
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

                await send_callback(
                    {
                        "type": "tool_call_start",
                        "data": {
                            "message_id": assistant_message_id,
                            "call_id": exec_info["call_id"],
                            "tool_name": exec_info["tool_name"],
                            "tool_description": tool_description,
                            "params": exec_info["args"],
                            "step": exec_info["step"],
                        },
                    }
                )

            # Execute all tool calls in parallel. ``stored_before`` is this
            # batch's value, bound here (the calls are awaited below, within
            # this iteration).
            async def _run_tool(
                exec_info, hold, stored_before=stored_content_before_batch
            ):
                if hold:
                    logger.info(
                        "falcon_tool_held_after_stored_content",
                        tool=exec_info["tool_name"],
                        conversation_id=str(getattr(self.conversation, "id", "")),
                    )
                    return (
                        held_back_message(
                            exec_info["tool_name"],
                            persistent=self.hold_is_persistent,
                            summary_cause=self.hold_from_summary,
                        ),
                        True,
                    )
                if exec_info["tool"]:
                    refusal = await self._workspace_refusal()
                    if refusal is not None:
                        self.workspace_ended = True
                        return refusal.content, True
                    try:
                        tool = exec_info["tool"]
                        # MCP tools: use async path directly (no thread pool blocking)
                        if hasattr(tool, "async_execute"):
                            from ai_tools.base import ToolResult as _TR

                            try:
                                params = tool.input_model.model_validate(
                                    exec_info["args"] or {}
                                )
                            except Exception as e:
                                return f"Invalid parameters: {e}", True
                            result = await asyncio.wait_for(
                                tool.async_execute(params, self.tool_context),
                                timeout=45,  # MCP tools get more time (network calls)
                            )
                        else:
                            # Built-in tools: run in thread pool. Text the
                            # assistant writes counts as clean only when this
                            # turn has read no stored content (nothing held,
                            # no stored read in this batch), no replayed
                            # message carries any, every loaded memory and
                            # offered connector is trusted, and the summary
                            # of earlier turns, if any, is clean.
                            result = await asyncio.wait_for(
                                self._execute_tool(
                                    tool,
                                    exec_info["args"],
                                    input_trusted=not (
                                        stored_before
                                        or self.summary_untrusted
                                        or self.replay_untrusted
                                        or self.untrusted_memory_loaded
                                        or self.untrusted_connector_offered
                                        or exec_info["batch_reads_stored"]
                                    ),
                                ),
                                timeout=30,
                            )
                    except asyncio.TimeoutError:
                        return (
                            f"Tool '{exec_info['tool_name']}' timed out after 30s",
                            True,
                        )
                    exec_info["one_time_display"] = getattr(
                        result, "one_time_display", None
                    )
                    return (
                        result.content if result else "No result",
                        result.is_error if result else True,
                    )
                elif tools_override is not None:
                    name = exec_info["tool_name"]
                    refusal = ToolResult.permission_denied(
                        f"Tool '{name}' is not enabled for this run."
                    )
                    return refusal.content, refusal.is_error
                else:
                    # Suggest similar tools to help the model self-correct
                    suggestions = self._find_similar_tools(exec_info["tool_name"])
                    return (
                        not_offered_message(exec_info["tool_name"], suggestions),
                        True,
                    )

            results = await asyncio.gather(
                *[
                    _run_tool(ei, hold)
                    for ei, hold in zip(tool_executions, held_back, strict=True)
                ],
                return_exceptions=True,
            )

            # Process results and send tool_call_result events
            iteration_errors = 0
            for exec_info, result, hold in zip(
                tool_executions, results, held_back, strict=True
            ):
                if isinstance(result, Exception):
                    logger.error(
                        "tool_execution_exception",
                        tool=exec_info["tool_name"],
                        error=str(result),
                        traceback=traceback.format_exception(
                            type(result), result, result.__traceback__
                        ),
                    )
                    result_text = f"Tool execution error: {str(result)}"
                    is_error = True
                else:
                    result_text, is_error = result

                if is_error:
                    iteration_errors += 1

                result_summary = self._build_result_summary(
                    exec_info["tool_name"], result_text, is_error
                )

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
                # Not sent once the workspace check refused a call in this
                # batch: access had ended before the batch's results went out.
                one_time_display = exec_info.get("one_time_display")
                if (
                    one_time_display
                    and not is_error
                    and one_time_callback
                    and not self.workspace_ended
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
                        "params": exec_info["args"],
                        "status": "error" if is_error else "completed",
                        "result_summary": result_summary,
                        "result_full": result_text[:2000],
                        "step": exec_info["step"],
                    }
                )

                # Emit widget_render event for render_widget tool calls
                if exec_info["tool_name"] == "render_widget" and not is_error:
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

                # Clean error messages before sending to LLM, then truncate
                content_for_llm = result_text
                if is_error:
                    content_for_llm = self._clean_error_message(result_text)
                if not hold and reads_stored_content(exec_info["tool"]):
                    # Content from stored records is treated as data: wrap it,
                    # and hold back tools that change data for the rest of the
                    # turn. The wrapped text fits the result limit, cut at a
                    # record or line boundary with a marker inside the block.
                    # Every tool off the content-free list counts, errors
                    # included, since an error can quote what the tool read.
                    self.stored_content_read = True
                    truncated_result = wrap_stored_content(
                        str(exec_info["tool_name"]),
                        content_for_llm,
                        max_chars=self.context_manager.MAX_RESULT_CHARS,
                    )
                else:
                    truncated_result = self.context_manager.truncate_result(
                        content_for_llm
                    )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": exec_info["tc"]["id"],
                        "content": truncated_result,
                    }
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

            # Self-correction: track consecutive errors
            if iteration_errors == len(tool_executions):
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
                if count == REPETITION_THRESHOLD:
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

        # Send completion card if we have one
        if completion_card:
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
        # so none once the workspace check has ended the reply.
        title = None
        if not self.workspace_ended:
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
            "model_used": self.model_used,
            "mode": self.mode,
            "input_tokens": self.total_input_tokens,
            "output_tokens": self.total_output_tokens,
            "title": title,
            "finish_reason": finish_reason,
            "stored_content": self.turn_read_stored_content(),
        }

    def turn_read_stored_content(self):
        """Whether this turn had content from stored records in front of the
        model: anything that held changes (a summary recorded as built from
        stored content included), or a replayed message that carried such
        content. Saved on the assistant message (Message.stored_content), so
        a later turn that replays this one, and a summary of it, count it.

        A summary of unknown origin does not count here: it holds nothing,
        and it stays in context (unclean) until replaced, so it is checked in
        each turn instead.
        """
        return bool(self.stored_content_read or self.replay_untrusted)

    async def _maybe_generate_title(
        self, user_message, assistant_response, send_callback, *, pending_updates=None
    ):
        """Generate a short title for new conversations (title == 'New conversation')."""
        if self.conversation.title != "New conversation":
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
            async for chunk in self.llm_client.stream_with_retry(
                title_messages, tools=None, max_retries=1
            ):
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
                await self._save_conversation_title(title)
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
        """Save the generated title to the conversation."""
        self.conversation.title = title
        self.conversation.save(update_fields=["title", "updated_at"])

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

    @database_sync_to_async
    def _execute_tool(self, tool, params, input_trusted=False):
        """Execute a tool synchronously (tools use Django ORM)."""
        context = self.tool_context
        if dataclasses.is_dataclass(context) and not isinstance(context, type):
            context = dataclasses.replace(
                context, assistant_input_trusted=bool(input_trusted)
            )
        try:
            with workspace_context(
                self.tool_context.workspace,
                organization=self.tool_context.organization,
                user=self.tool_context.user,
            ):
                return tool.run(params, context)
        except Exception as e:
            logger.error("tool_execution_error", tool=tool.name, error=str(e))
            return ToolResult.error(str(e))

    def _clean_error_message(self, error_text):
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
            "create_error_feed_alert_rule": {
                "title": "Error Feed alert created",
                "action_label": "Go to Error Feed alerts",
                "path_prefix": "/dashboard/error-feed/alerts",
            },
            "create_api_key": {
                "title": "API key created",
                "action_label": "Go to keys",
                "path_prefix": "/dashboard/keys/",
            },
            "create_workspace": {
                "title": "Workspace created",
                "action_label": "Go to settings",
                "path_prefix": "/dashboard/settings/",
            },
        }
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
            entity_id = _extract_primary_entity_id(result_text)
            if entity_id:
                action_path = detail_template.format(id=entity_id)

        return {
            "title": card_info["title"],
            "status": "completed",
            "action_label": card_info["action_label"],
            "action_path": action_path,
        }
