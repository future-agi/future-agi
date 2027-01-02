"""
Context compaction for Falcon AI conversations.

When a conversation grows long, we use the LLM to generate a rich summary
of the older messages. This summary is persisted on the Conversation model
and used in place of the raw history for future turns.

Flow:
  1. Load last N messages from DB + any existing context_summary
  2. Check if compaction is needed (message count or token estimate)
  3. If needed → call LLM to summarize old messages → save summary to DB
  4. Build final message list: system + summary + recent messages + user message
"""

import json
from typing import Any

import structlog
from channels.db import database_sync_to_async

from ee.agenthub.untrusted_content import (
    block_close,
    block_open,
    data_block,
    neutralize,
)
from ee.falcon_ai.prompt_builder import REPLAYED_BLOCK_NOTICE
from ee.falcon_ai.saved_key_masking import mask_history

logger = structlog.get_logger(__name__)

TOOL_RESULT_BLOCK_LABEL = "tool_result"
REPLAYED_ASSISTANT_BLOCK_LABEL = "replayed_assistant"
CONVERSATION_SUMMARY_BLOCK_LABEL = "conversation_summary"
SUMMARY_HAS_STORED_CONTENT_KEY = "summary_has_stored_content"


def is_whole_read(tool_name: str, args: Any) -> bool:
    """Whether the model needs the whole answer: a text cut in the middle cannot be
    edited and saved again."""
    if tool_name == "read_trace_span":
        return bool((args or {}).get("exact"))
    return tool_name in ("get_prompt_template", "get_prompt_run")


def _call_arguments(call: dict[str, Any]) -> dict[str, Any]:
    arguments = (call.get("function") or {}).get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (ValueError, RecursionError):
            arguments = None
    return arguments if isinstance(arguments, dict) else {}


def frame_tool_result(text: str) -> str:
    """Wrap a current-turn tool result in a neutralised recorded-data block."""
    return data_block(TOOL_RESULT_BLOCK_LABEL, neutralize(text))


def span_has_stored_content(messages) -> bool:
    """Return True when any message in `messages` carries tool outputs or stored records."""
    if not messages:
        return False
    tool_open = block_open(TOOL_RESULT_BLOCK_LABEL)
    replay_open = block_open(REPLAYED_ASSISTANT_BLOCK_LABEL)
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("stored_content") is True:
            return True
        if msg.get("tool_calls"):
            return True
        content = msg.get("content")
        if isinstance(content, str) and (
            content.startswith("[Used: ")
            or tool_open in content
            or replay_open in content
        ):
            return True
    return False


def summary_has_stored_content(conversation) -> bool:
    """Return True when `conversation.context_summary` was compacted from stored content."""
    if conversation is None or not getattr(conversation, "context_summary", ""):
        return False
    metadata = getattr(conversation, "metadata", None)
    return (
        isinstance(metadata, dict)
        and metadata.get(SUMMARY_HAS_STORED_CONTENT_KEY) is True
    )


class PromptBudgetExceededError(ValueError):
    """Raised when required prompt content exceeds the configured token budget."""


class ContextManager:
    # Token estimation
    CHARS_PER_TOKEN = 3.5

    # Compaction thresholds
    COMPACTION_MESSAGE_THRESHOLD = 20  # Trigger when history has 20+ messages
    COMPACTION_TOKEN_THRESHOLD = 80000  # Or when estimated tokens exceed 80K
    MAX_HISTORY_TOKENS = 120000  # Hard cap for total context sent to LLM

    # Message content limits
    # 6000 chars is ~1.5K tokens: ten such results sit well under
    # COMPACTION_TOKEN_THRESHOLD, and MAX_HISTORY_TOKENS still bounds the whole
    # history. The previous 2000 was tight enough that one page of raw API
    # records arrived cut in half.
    MAX_RESULT_CHARS = 6000  # Max chars for a tool result in history
    MAX_EXACT_RESULT_CHARS = 24000  # Max chars for explicit exact-read tool results
    MAX_MESSAGE_CHARS = 4000  # Max chars for any single message in history
    KEEP_RECENT_MESSAGES = 8  # Always keep last N messages uncompacted
    MAX_TOOL_SUMMARY_CHARS = 200  # Max chars of a saved tool call summary
    # Must stay at or below the input cap in LLMClient.generate_summary
    COMPACTION_INPUT_CHARS = 30000
    MAX_PREVIOUS_SUMMARY_CHARS = 8000

    # Prompt for the summarization LLM call
    COMPACTION_PROMPT = (
        "You are summarizing a conversation between a user and an AI assistant "
        "called Falcon AI.\n"
        "Create a detailed summary that preserves:\n"
        "- All key facts, decisions, and conclusions reached\n"
        "- Specific data points, numbers, and results mentioned\n"
        "- What tools were called and their important results\n"
        "- What the user's goals and preferences are\n"
        "- Any pending tasks or follow-ups mentioned\n"
        "- Technical context (project names, model names, dataset names, etc.)\n\n"
        "Be thorough — this summary replaces the full conversation history. "
        "Future turns will only see this summary, not the original messages. "
        'Write in third person ("The user asked...", "Falcon found...").\n\n'
        "Do NOT include pleasantries or filler. Focus on factual content that "
        "would be needed to continue the conversation naturally."
    )

    # ── Token estimation ──

    def _estimate_tokens(self, text):
        """Rough token estimate from character count."""
        return int(len(text) / self.CHARS_PER_TOKEN) if text else 0

    def estimate_messages_tokens(self, messages):
        """Estimate total tokens for a list of messages."""
        return sum(self._estimate_tokens(m.get("content", "")) for m in messages)

    # ── Truncation helpers ──

    @classmethod
    def format_tool_summary(cls, tool_call):
        """Bounded one-line display summary of a saved tool call.

        Reads the saved ``result_summary`` and never the full result. Rows
        saved before summaries existed fall back to their ``result`` text.
        """
        raw = tool_call.get("result_summary") or tool_call.get("result") or ""
        text = " ".join(str(raw).split())
        if len(text) > cls.MAX_TOOL_SUMMARY_CHARS:
            text = text[: cls.MAX_TOOL_SUMMARY_CHARS].rstrip() + "..."
        return text

    def truncate_result(self, result_text, *, max_chars: int | None = None):
        """Truncate large tool results while preserving head + tail within budget."""
        limit = max_chars if max_chars is not None else self.MAX_RESULT_CHARS
        if len(result_text) <= limit:
            return result_text
        marker_reserve = 80
        usable = max(limit - marker_reserve, 200)
        tail_len = min(max(usable // 7, 300), 1000)
        head_len = max(usable - tail_len, 100)
        head = result_text[:head_len]
        tail = result_text[-tail_len:]
        omitted = len(result_text) - head_len - tail_len
        return f"{head}\n\n... [truncated {omitted} chars] ...\n\n{tail}"

    def _truncate_content(self, content):
        """Truncate any message content that's too long."""
        if not content or len(content) <= self.MAX_MESSAGE_CHARS:
            return content
        head = content[:3000]
        tail = content[-500:]
        omitted = len(content) - 3500
        return f"{head}\n\n... [truncated {omitted} chars] ...\n\n{tail}"

    # ── Multi-tier compaction ──

    def get_compaction_tier(self, history_messages):
        """Determine which compaction tier to use.

        Tier 0: No compaction needed
        Tier 1: Light compaction — drop tool call details from old messages
        Tier 2: Full compaction — LLM summarization of old messages
        """
        msg_count = len(history_messages)
        estimated_tokens = self.estimate_messages_tokens(history_messages)

        if msg_count < 12 and estimated_tokens < 40000:
            return 0  # No compaction
        if msg_count < 20 and estimated_tokens < 80000:
            return 1  # Light compaction
        return 2  # Full LLM summarization

    def light_compact(self, history_messages):
        """Tier 1: Strip tool call details from older messages, keep summaries."""
        if len(history_messages) <= self.KEEP_RECENT_MESSAGES:
            return history_messages

        history_messages = mask_history(history_messages)
        old = history_messages[: -self.KEEP_RECENT_MESSAGES]
        recent = history_messages[-self.KEEP_RECENT_MESSAGES :]

        compacted_old = []
        for msg in old:
            role = msg.get("role", "")
            content = msg.get("content", "")
            tool_calls = msg.get("tool_calls") or []

            if role == "assistant" and tool_calls:
                # Keep tool names with their bounded summaries, drop full results
                tool_names = []
                for tc in tool_calls[:5]:
                    if isinstance(tc, dict):
                        name = tc.get("tool_name", "")
                        result = self.format_tool_summary(tc)
                        tool_names.append(f"{name} → {result}" if result else name)
                summary = (
                    f"[Used: {'; '.join(tool_names)}] {content[:500]}"
                    if content
                    else f"[Used: {'; '.join(tool_names)}]"
                )
                compacted_old.append({"role": role, "content": summary})
            elif content:
                # Truncate old messages more aggressively
                compacted_old.append({"role": role, "content": content[:1000]})

        return compacted_old + recent

    async def compact_if_needed(
        self, conversation, history_messages, llm_client, *, pending_updates=None
    ):
        """Run compaction if the conversation is too long.

        Returns a tuple of (conversation, compacted_history_messages).
        - Tier 0: No changes.
        - Tier 1: Light compaction (strip tool details, no LLM call).
        - Tier 2: Full LLM summarization saved to DB, recent messages only.
        """
        tier = self.get_compaction_tier(history_messages)

        if tier == 0:
            return conversation, history_messages

        if tier == 1:
            # Light compaction — no LLM call needed
            compacted = self.light_compact(history_messages)
            logger.info(
                "context_light_compaction",
                conversation_id=str(conversation.id),
                message_count=len(history_messages),
                compacted_count=len(compacted),
            )
            return conversation, compacted

        # Tier 2: Full LLM summarization
        # Not enough messages to split into old + recent
        if len(history_messages) <= self.KEEP_RECENT_MESSAGES:
            return conversation, history_messages

        logger.info(
            "context_compaction_triggered",
            conversation_id=str(conversation.id),
            message_count=len(history_messages),
            tier=tier,
        )

        # Split: old messages get summarized, recent stay intact
        old_messages = history_messages[: -self.KEEP_RECENT_MESSAGES]
        recent_messages = history_messages[-self.KEEP_RECENT_MESSAGES :]
        conversation_text = self._build_compaction_text(conversation, old_messages)
        sources_stored = span_has_stored_content(
            old_messages
        ) or summary_has_stored_content(conversation)

        try:
            summary = await llm_client.generate_summary(
                self.COMPACTION_PROMPT, conversation_text
            )
            if not summary:
                return conversation, history_messages

            # Update conversation in memory
            conversation.context_summary = summary
            existing_meta = getattr(conversation, "metadata", None)
            updated_meta = (
                dict(existing_meta) if isinstance(existing_meta, dict) else {}
            )
            if sources_stored:
                updated_meta[SUMMARY_HAS_STORED_CONTENT_KEY] = True
            else:
                updated_meta.pop(SUMMARY_HAS_STORED_CONTENT_KEY, None)
            conversation.metadata = updated_meta

            recent_tokens = self.estimate_messages_tokens(recent_messages)
            summary_tokens = self._estimate_tokens(summary)
            new_total = recent_tokens + summary_tokens
            conversation.total_tokens = new_total

            if pending_updates is None:
                await database_sync_to_async(self._save_compaction)(
                    conversation.id, summary, new_total, updated_meta
                )
            else:
                # The socket commits these together with the checked answer.
                pending_updates.update(
                    context_summary=summary,
                    total_tokens=new_total,
                    metadata=updated_meta,
                )

            logger.info(
                "context_compaction_complete",
                conversation_id=str(conversation.id),
                summary_tokens=summary_tokens,
                new_total_tokens=new_total,
            )

            # Return only recent messages — old ones are captured in summary
            return conversation, recent_messages
        except Exception as e:
            logger.warning(
                "context_compaction_failed",
                conversation_id=str(conversation.id),
                error=str(e),
            )

        return conversation, history_messages

    @staticmethod
    def _save_compaction(conversation_id, summary, total_tokens, metadata=None):
        """Sync DB update — called via database_sync_to_async."""
        from ee.falcon_ai.models import Conversation

        fields = {
            "context_summary": summary,
            "total_tokens": total_tokens,
        }
        if isinstance(metadata, dict):
            fields["metadata"] = metadata
        Conversation.objects.filter(id=conversation_id).update(**fields)

    def estimate_tools_tokens(self, openai_tools: list[dict] | None) -> int:
        """Estimate token usage for serialized tool definitions sent to the model."""
        if not openai_tools:
            return 0
        try:
            serialized = json.dumps(openai_tools, default=str)
        except (TypeError, ValueError):
            serialized = str(openai_tools)
        return int(self._estimate_tokens(serialized))

    def _build_compaction_text(self, conversation, old_messages):
        """Build the text to send to the summarization LLM."""
        prefix = []

        # Include any previous summary as context, capped so it cannot crowd
        # out the messages that just aged out of the recent window
        if conversation.context_summary:
            prefix.append(
                "Previous summary:\n"
                f"{conversation.context_summary[: self.MAX_PREVIOUS_SUMMARY_CHARS]}"
            )

        parts = []
        for msg in mask_history(old_messages):
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            tool_calls = msg.get("tool_calls") or []

            if not content and not tool_calls:
                continue

            # Append compact tool call info to assistant messages
            if role == "assistant" and tool_calls:
                tool_info = []
                for tc in tool_calls[:5]:
                    if isinstance(tc, dict):
                        name = tc.get("tool_name", "unknown")
                        result = self.format_tool_summary(tc)
                        tool_info.append(f"  - {name}: {result}")
                if tool_info:
                    content = (
                        (content or "")
                        + "\n[Tool calls:\n"
                        + "\n".join(tool_info)
                        + "]"
                    )

            parts.append(f"[{role}]: {content[:2000]}")

        # The summarizer truncates from the end, so keep the newest messages
        # and drop the oldest ones when over budget.
        budget = self.COMPACTION_INPUT_CHARS - sum(len(p) + 2 for p in prefix)
        kept = []
        for part in reversed(parts):
            budget -= len(part) + 2
            if budget < 0:
                break
            kept.append(part)
        kept.reverse()

        return "\n\n".join(prefix + kept)

    # ── Message preparation ──

    def prepare_messages(
        self, system_prompt, history, user_message, context_summary=""
    ):
        """Prepare the final message list for the LLM call.

        Message ordering is cache-friendly for Anthropic prompt caching:
          1. System prompt — stable across all turns (cached)
          2. Context summary — stable after compaction (cached)
          3. Tool definitions — sent separately via API (cached by provider)
          4. Recent conversation messages — change each turn (not cached)
          5. Current user message — always last
        """
        messages = [{"role": "system", "content": system_prompt}]
        has_framed_block = False

        # Inject compacted summary right after system prompt (cache-friendly position)
        if context_summary:
            framed_summary = data_block(
                CONVERSATION_SUMMARY_BLOCK_LABEL, neutralize(context_summary)
            )
            has_framed_block = True
            messages.append(
                {
                    "role": "system",
                    "content": (
                        "The following is a summary of the earlier part of this conversation. "
                        "Use it as context but do not repeat or reference the summary itself.\n\n"
                        + framed_summary
                    ),
                }
            )

        # Enrich history with tool call summaries and truncate.
        # Once any earlier assistant turn used tools (or a compacted summary is
        # present), frame every replayed assistant message as recorded data so
        # later plain-text restatements of tool output remain inside the frame.
        seen_tool_use = bool(context_summary)
        enriched = []
        for msg, had_tool_calls in self._enrich_history_with_flags(history):
            content = self._truncate_content(msg.get("content", ""))
            if msg.get("role") == "assistant":
                if had_tool_calls:
                    seen_tool_use = True
                if seen_tool_use:
                    content = data_block(
                        REPLAYED_ASSISTANT_BLOCK_LABEL, neutralize(content)
                    )
                    has_framed_block = True
            enriched.append({"role": msg["role"], "content": content})

        if has_framed_block and REPLAYED_BLOCK_NOTICE not in (system_prompt or ""):
            base_sys = messages[0]["content"]
            messages[0]["content"] = (
                f"{base_sys}\n\n{REPLAYED_BLOCK_NOTICE}"
                if base_sys
                else REPLAYED_BLOCK_NOTICE
            )

        messages.extend(enriched)
        messages.append({"role": "user", "content": user_message})

        # Final safety: drop oldest messages if over hard token cap
        return self._enforce_token_budget(messages)

    def memory_char_budget(
        self, base_system_prompt, history, user_message, context_summary=""
    ):
        """Return available character budget for workspace memories.

        Reserves space for the base system prompt, optional compacted summary,
        the latest exchange (up to 2 messages), and the current user message so
        stored workspace memories cannot evict recent chat context or push the
        prompt over MAX_HISTORY_TOKENS.
        """
        total_chars = int(self.MAX_HISTORY_TOKENS * self.CHARS_PER_TOKEN)
        reserved_chars = len(base_system_prompt or "") + len(user_message or "")
        if context_summary:
            reserved_chars += len(context_summary) + 200
        recent_history = self._enrich_history((history or [])[-2:])
        for msg in recent_history:
            reserved_chars += len(self._truncate_content(msg.get("content", "")))
        # Leave a small buffer for section separators and token rounding.
        return max(0, total_chars - reserved_chars - 64)

    def _enforce_token_budget(self, messages):
        """Drop oldest non-system messages if total tokens exceed hard cap."""
        total = sum(self._estimate_tokens(m.get("content", "")) for m in messages)
        if total <= self.MAX_HISTORY_TOKENS:
            return messages

        # Preserve system messages (first) and user message (last)
        system_msgs = [m for m in messages if m["role"] == "system"]
        user_msg = messages[-1]
        middle = list(messages[len(system_msgs) : -1])

        while total > self.MAX_HISTORY_TOKENS and middle:
            dropped = middle.pop(0)
            total -= self._estimate_tokens(dropped.get("content", ""))

        if total > self.MAX_HISTORY_TOKENS:
            raise PromptBudgetExceededError(
                f"Prompt exceeds the configured context budget "
                f"({total} estimated tokens > {self.MAX_HISTORY_TOKENS} max) "
                "even after trimming conversation history."
            )

        return system_msgs + middle + [user_msg]

    def _enrich_history_with_flags(self, history):
        """Embed tool call summaries and record whether each turn used tools."""
        enriched = []
        for msg in mask_history(history):
            role = msg.get("role", "")
            content = msg.get("content", "")
            tool_calls = msg.get("tool_calls") or []
            had_tool_calls = role == "assistant" and bool(tool_calls)

            if had_tool_calls:
                tool_parts = []
                for tc in tool_calls[:5]:
                    if isinstance(tc, dict):
                        name = tc.get("tool_name", "")
                        result = self.format_tool_summary(tc)
                        if name:
                            tool_parts.append(
                                f"{name}" + (f" → {result}" if result else "")
                            )
                tool_summary = "; ".join(tool_parts)
                if tool_summary and content:
                    content = f"[Tools: {tool_summary}]\n{content}"
                elif tool_summary:
                    content = f"[Tools: {tool_summary}]"

            if content:
                enriched.append(({"role": role, "content": content}, had_tool_calls))

        return enriched

    def _enrich_history(self, history):
        """Embed tool call summaries into assistant messages for context."""
        return [msg for msg, _ in self._enrich_history_with_flags(history)]

    def truncate_messages(self, messages):
        """Truncate large tool results in the agent loop's message list.

        A whole read keeps the wider budget that it got when it was added.
        """
        whole_reads = {
            call.get("id")
            for msg in messages
            if msg.get("role") == "assistant"
            for call in msg.get("tool_calls") or []
            if is_whole_read(
                (call.get("function") or {}).get("name") or "",
                _call_arguments(call),
            )
        }
        open_prefix = f"{block_open(TOOL_RESULT_BLOCK_LABEL)}\n"
        close_suffix = f"\n{block_close(TOOL_RESULT_BLOCK_LABEL)}"
        for msg in messages:
            if msg.get("role") != "tool":
                continue
            limit = (
                self.MAX_EXACT_RESULT_CHARS
                if msg.get("tool_call_id") in whole_reads
                else self.MAX_RESULT_CHARS
            )
            content = msg.get("content", "")
            if len(content) <= limit:
                continue
            if content.startswith(open_prefix) and content.endswith(close_suffix):
                inner = content[len(open_prefix) : -len(close_suffix)]
                msg["content"] = frame_tool_result(
                    self.truncate_result(inner, max_chars=limit)
                )
            else:
                msg["content"] = self.truncate_result(content, max_chars=limit)
        return messages
