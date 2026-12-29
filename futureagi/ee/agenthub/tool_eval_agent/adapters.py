"""
Tool Call Data Adapters — Factory + Adapter pattern for provider-agnostic tool evaluation.

Each adapter extracts the customer's tool call data from their voice provider
and normalizes it into a list of TranscriptMessage objects.
"""

import json
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

import structlog

from simulate.models.test_execution import CallExecution
from simulate.services.tool_call_ownership import filter_tool_calls_for_call

try:
    from ee.voice.services.types.voice import TranscriptMessage
except ImportError:
    TranscriptMessage = None
from tracer.models.observability_provider import ProviderChoices

logger = structlog.get_logger(__name__)


def is_stored_tool_result(item: dict) -> bool:
    """Whether a stored chat content item is a tool's result.

    Native chat stores a result as ``role="tool"`` with its ``tool_call_id``.
    Harness chat (stored by ``_store_alk_chat_messages``) folds it into the
    assistant row as ``kind="tool_call_result"``, usually without an id.
    """
    return item.get("role") == "tool" or item.get("kind") == "tool_call_result"


def is_stored_tool_activity(item: dict) -> bool:
    """Whether a stored chat content item is tool traffic rather than speech:
    a tool result, or a harness item that only records the tool calls."""
    return is_stored_tool_result(item) or item.get("kind") == "tool_calls"


def stored_tool_result_call_id(item: dict, pending_ids: list[str]) -> str | None:
    """The id of the tool call a stored tool result answers.

    ``pending_ids`` holds the tool calls seen so far that have no result yet, in
    call order; the answered one is removed. A result that names its call is
    matched by id. A harness result that names none answers the earliest call
    still waiting, as tool results come back in call order.
    """
    tool_call_id: str | None = item.get("tool_call_id") or None
    if tool_call_id:
        if tool_call_id in pending_ids:
            pending_ids.remove(tool_call_id)
        return tool_call_id
    if item.get("kind") == "tool_call_result" and pending_ids:
        return pending_ids.pop(0)
    return None


def stored_tool_call_function(tool_call: dict) -> dict:
    """A stored tool call's ``{name, arguments}``.

    Chat-completions calls nest them under ``function``; harness receipts send
    them flat on the call (``{id, name, arguments}``).
    """
    function: Any = tool_call.get("function")
    if isinstance(function, dict):
        return function
    if hasattr(function, "__dict__"):
        return dict(function)
    return tool_call


class ToolCallDataAdapter(ABC):
    """Extracts customer's tool call data from their voice provider."""

    @abstractmethod
    def get_tool_call_transcript(
        self,
        call_execution: CallExecution,
        customer_call_id: str | None = None,
        api_key: str | None = None,
    ) -> list[TranscriptMessage]:
        """Return the customer's call transcript with tool calls normalized.

        Returns ALL messages (user/assistant/tool_call/tool_call_result)
        so eval agent has full conversation context.
        """
        ...


class VapiToolCallAdapter(ToolCallDataAdapter):
    """Extracts tool call data from customer's VAPI account."""

    def get_tool_call_transcript(
        self,
        call_execution: CallExecution,
        customer_call_id: str | None = None,
        api_key: str | None = None,
    ) -> list[TranscriptMessage]:
        """Fetch and normalize VAPI messages into TranscriptMessage list.

        1. If customer_call_id + api_key: fetch from VAPI API
        2. Else: read from call_execution.provider_call_data["vapi"]["artifact"]["messages"]
        3. Parse VAPI message format → list[TranscriptMessage]
        """
        messages = self._get_raw_messages(call_execution, customer_call_id, api_key)
        return self._normalize_messages(messages)

    def _get_raw_messages(
        self,
        call_execution: CallExecution,
        customer_call_id: str | None,
        api_key: str | None,
    ) -> list[dict[str, Any]]:
        """Get raw VAPI messages from API or stored provider_call_data."""
        # If we have customer credentials, fetch from VAPI API
        if customer_call_id and api_key:
            from ee.voice.services.vapi_service import VapiService

            vapi_service = VapiService(api_key=api_key)
            vapi_data = vapi_service.fetch_call(customer_call_id)
            artifact = vapi_data.get("artifact", {})
            return artifact.get("messages", [])

        # Fall back to stored provider_call_data
        provider_data = call_execution.provider_call_data or {}
        vapi_data = provider_data.get(ProviderChoices.VAPI, {})

        if not vapi_data:
            # Try fetching from VAPI API using our call ID
            if call_execution.service_provider_call_id:
                try:
                    from ee.voice.services.vapi_service import VapiService

                    vapi_service = VapiService()
                    vapi_data = vapi_service.fetch_call(
                        call_execution.service_provider_call_id
                    )
                except Exception as e:
                    logger.error(
                        "failed_to_fetch_vapi_data",
                        error=str(e),
                        call_id=str(call_execution.id),
                    )
                    return []

        artifact = vapi_data.get("artifact", {})
        return artifact.get("messages", [])

    def _normalize_messages(
        self, messages: list[dict[str, Any]]
    ) -> list[TranscriptMessage]:
        """Convert VAPI message format to TranscriptMessage list.

        VAPI message mapping:
        - {"role": "tool_calls", "toolCalls": [{id, function: {name, args}}], "time": T}
          → One TranscriptMessage per tool call: role="tool_call", content=name
        - {"role": "tool_call_result", "toolCallId": id, "name": N, "result": R, "time": T}
          → role="tool_call_result", content=R, tool_call_id=id
        - {"role": "user"/"bot"/"assistant", "message": text, "time": T}
          → role=role, content=text
        """
        result: list[TranscriptMessage] = []

        for message in messages:
            role = message.get("role", "")
            time_ms = message.get("time", 0)
            time_sec = time_ms / 1000.0

            if role == "tool_calls" and message.get("toolCalls"):
                # One TranscriptMessage per tool call in the array
                for tool_call in message.get("toolCalls", []):
                    function_info = tool_call.get("function", {})
                    arguments_raw = function_info.get("arguments", "{}")

                    # Parse arguments
                    if isinstance(arguments_raw, str):
                        try:
                            arguments = json.loads(arguments_raw)
                        except json.JSONDecodeError:
                            arguments = {"raw": arguments_raw}
                    elif isinstance(arguments_raw, dict):
                        arguments = arguments_raw
                    else:
                        arguments = {}

                    result.append(
                        TranscriptMessage(
                            role="tool_call",
                            content=function_info.get("name", "unknown"),
                            time=time_sec,
                            tool_call_id=tool_call.get("id"),
                            arguments=arguments,
                        )
                    )

            elif role == "tool_call_result":
                result_content = message.get("result", "")
                if not isinstance(result_content, str):
                    result_content = json.dumps(result_content)

                result.append(
                    TranscriptMessage(
                        role="tool_call_result",
                        content=result_content,
                        time=time_sec,
                        tool_call_id=message.get("toolCallId"),
                    )
                )

            elif role in ("user", "bot", "assistant", "system"):
                content = message.get("message", "")
                result.append(
                    TranscriptMessage(
                        role=role,
                        content=content,
                        time=time_sec,
                    )
                )

        # Sort by time to maintain chronological order
        result.sort(key=lambda m: m.time)
        return result


def _time_number(value: object) -> float | None:
    """Keep finite clock values within the millisecond range of calendar dates."""
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and -1e15 < value < 1e15
    ):
        return float(value)
    return None


def _recorded_tool_call_rows(call_execution: CallExecution) -> list[Any]:
    """Read recorded hosted/provider tool calls from ``provider_call_data`` or receipt metadata."""
    data = getattr(call_execution, "provider_call_data", None)
    if isinstance(data, dict):
        rows: list[Any] = []
        livekit = data.get("livekit")
        if isinstance(livekit, dict) and isinstance(livekit.get("tool_calls"), list):
            rows.extend(livekit["tool_calls"])
        for provider, payload in data.items():
            if provider == "livekit" or not isinstance(payload, dict):
                continue
            provider_rows = payload.get("tool_calls")
            if isinstance(provider_rows, list):
                rows.extend(provider_rows)
        if rows:
            return rows

    metadata = getattr(call_execution, "call_metadata", None)
    if isinstance(metadata, dict):
        receipt = metadata.get("hosted_harness_receipt")
        for container in (metadata, receipt):
            if not isinstance(container, dict):
                continue
            for key in ("tool_calls", "function_calls"):
                raw = container.get(key)
                if isinstance(raw, list) and raw:
                    return list(raw)
    return []


def extract_recorded_tool_call_entries(
    call_execution: CallExecution,
    *,
    rows: Any = None,
    id_prefix: str = "livekit",
    allow_null_arguments: bool = False,
) -> list[dict[str, Any]]:
    """Normalize recorded tool trace rows owned by ``call_execution`` into plain entries."""
    source_rows = _recorded_tool_call_rows(call_execution) if rows is None else rows
    if not isinstance(source_rows, list):
        return []

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    last_time = 0.0
    for index, row in enumerate(
        filter_tool_calls_for_call(source_rows, str(call_execution.id))
    ):
        name = row.get("name")
        args = row.get("arguments", {})
        if allow_null_arguments and args is None and not row.get("input_omitted"):
            args = {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = None
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(args, dict)
            or row.get("input_omitted")
        ):
            logger.warning(
                "invalid_livekit_tool_call",
                call_execution_id=str(call_execution.id),
                index=index,
            )
            continue

        # Sealed traces can lack provider IDs. Keep repeated invocations distinct.
        identifier = row.get("tool_call_id") or row.get("span_id") or row.get("id")
        call_id = (
            identifier
            if isinstance(identifier, str) and identifier.strip()
            else f"{id_prefix}-{call_execution.id}-{index}"
        )
        if call_id in seen:
            continue
        seen.add(call_id)
        # Ingestion rebases epoch seconds onto the recording clock.
        offset = _time_number(row.get("start_time_ms"))
        at = _time_number(row.get("at"))
        if offset is not None:
            start = offset / 1000
        elif at is not None and call_execution.started_at:
            start = at - call_execution.started_at.timestamp()
        else:
            # Untimed legacy rows retain trace order at the last known offset.
            start = last_time
        last_time = start

        has_result = False
        result_value: Any = None
        end = start
        if row.get("ok") is False or row.get("refused") or row.get("error"):
            has_result = True
            result_value = {
                key: row[key]
                for key in ("ok", "refused", "refusal_code", "error", "result")
                if key in row
            }
        elif "result" in row and not row.get("output_omitted"):
            has_result = True
            result_value = row["result"]
        if has_result:
            ended_at = _time_number(row.get("ended_at"))
            duration = (
                max(0.0, ended_at - at)
                if at is not None and ended_at is not None
                else 0.0
            )
            end = start + duration
            last_time = end

        entries.append(
            {
                "tool_call_id": call_id,
                "name": name.strip(),
                "arguments": args,
                "start_sec": start,
                "has_result": has_result,
                "result": result_value,
                "end_sec": end,
            }
        )
    return entries


def _entries_to_transcript_messages(
    entries: list[dict[str, Any]],
) -> list[TranscriptMessage]:
    transcript_cls: Any = TranscriptMessage
    if transcript_cls is None:
        return []
    messages: list[TranscriptMessage] = []
    for entry in entries:
        messages.append(
            transcript_cls(
                role="tool_call",
                content=entry["name"],
                time=entry["start_sec"],
                tool_call_id=entry["tool_call_id"],
                arguments=entry["arguments"],
            )
        )
        if entry["has_result"]:
            messages.append(
                transcript_cls(
                    role="tool_call_result",
                    content=json.dumps(entry["result"]),
                    time=entry["end_sec"],
                    tool_call_id=entry["tool_call_id"],
                )
            )
    return messages


class LiveKitToolCallAdapter(ToolCallDataAdapter):
    """Read the sealed trace on this call. Display-only transcript rows lack arguments and IDs."""

    def get_tool_call_transcript(
        self,
        call_execution: CallExecution,
        customer_call_id: str | None = None,
        api_key: str | None = None,
    ) -> list[TranscriptMessage]:
        data = call_execution.provider_call_data
        livekit = data.get("livekit") if isinstance(data, dict) else None
        rows = livekit.get("tool_calls") if isinstance(livekit, dict) else None
        if not isinstance(rows, list):
            return []

        messages = _entries_to_transcript_messages(
            extract_recorded_tool_call_entries(call_execution, rows=rows)
        )
        if messages:
            for turn in call_execution.transcripts.filter(
                speaker_role__in=["user", "assistant"]
            ).order_by("start_time_ms"):
                messages.append(
                    TranscriptMessage(
                        role=turn.speaker_role,
                        content=turn.content,
                        time=turn.start_time_ms / 1000,
                    )
                )
            messages.sort(key=lambda message: message.time)
        return messages


class ChatToolCallAdapter:
    """Extracts tool call data from ChatMessageModel (TEXT agents).

    Not provider-specific — reads from our DB, falling back to recorded hosted
    harness tool calls when ChatMessageModel carries plain text turns without
    inline tool_calls.
    Replaces ToolEvalAgent._get_chat_data_from_database() + _extract_tool_calls().
    """

    def get_tool_call_transcript(
        self,
        call_execution: CallExecution,
    ) -> list[TranscriptMessage]:
        """Read ChatMessageModel content arrays and normalize to TranscriptMessage list."""
        from simulate.models.chat_message import ChatMessageModel

        # Get assistant messages for this call execution
        chat_messages = list(
            ChatMessageModel.objects.filter(
                call_execution=call_execution,
                role=ChatMessageModel.RoleChoices.ASSISTANT,
                deleted=False,
            ).order_by(*ChatMessageModel.TRANSCRIPT_ORDER)
        )

        if not chat_messages:
            logger.warning(
                "no_chat_messages_found",
                call_execution_id=str(call_execution.id),
            )

        first_message = chat_messages[0] if chat_messages else None
        start_time = first_message.created_at if first_message else None

        result: list[TranscriptMessage] = []
        message_idx = 0
        # Tool calls with no result yet, in call order.
        pending_ids: list[str] = []

        for chat_msg in chat_messages:
            content_array = chat_msg.content
            if not content_array or not isinstance(content_array, list):
                continue

            for msg_dict in content_array:
                if not isinstance(msg_dict, dict):
                    continue

                # Calculate time in seconds from start
                offset_ms = _time_number(msg_dict.get("start_time_ms"))
                if offset_ms is not None:
                    time_sec = offset_ms / 1000.0
                elif start_time:
                    time_delta = chat_msg.created_at - start_time
                    time_sec = time_delta.total_seconds() + (message_idx * 0.001)
                else:
                    time_sec = float(message_idx)

                role = msg_dict.get("role", "unknown")

                # Handle tool calls in assistant messages
                tool_calls = msg_dict.get("tool_calls", [])
                if tool_calls:
                    for tool_call in tool_calls:
                        if isinstance(tool_call, dict):
                            tool_call_dict = tool_call
                        else:
                            tool_call_dict = (
                                dict(tool_call)
                                if hasattr(tool_call, "__dict__")
                                else {}
                            )

                        function_dict = stored_tool_call_function(tool_call_dict)

                        arguments_raw = function_dict.get("arguments", "{}")
                        if isinstance(arguments_raw, str):
                            try:
                                arguments = json.loads(arguments_raw)
                            except json.JSONDecodeError:
                                arguments = {"raw": arguments_raw}
                        elif isinstance(arguments_raw, dict):
                            arguments = arguments_raw
                        else:
                            arguments = {}

                        tool_call_id = tool_call_dict.get(
                            "id", f"tool_call_{message_idx}"
                        )
                        pending_ids.append(tool_call_id)
                        result.append(
                            TranscriptMessage(
                                role="tool_call",
                                content=function_dict.get("name", "unknown"),
                                time=time_sec,
                                tool_call_id=tool_call_id,
                                arguments=arguments,
                            )
                        )

                # Handle tool results
                is_tool_result = is_stored_tool_result(msg_dict)
                result_call_id = (
                    stored_tool_result_call_id(msg_dict, pending_ids)
                    if is_tool_result
                    else None
                )
                if result_call_id:
                    content = msg_dict.get("content", "")
                    result.append(
                        TranscriptMessage(
                            role="tool_call_result",
                            content=content,
                            time=time_sec,
                            tool_call_id=result_call_id,
                        )
                    )

                # Handle regular messages
                content = msg_dict.get("content", "")
                if (
                    content
                    and role in ("user", "assistant")
                    and not is_stored_tool_activity(msg_dict)
                ):
                    result.append(
                        TranscriptMessage(
                            role="bot" if role == "assistant" else role,
                            content=content,
                            time=time_sec,
                        )
                    )

                message_idx += 1

        if not any(message.role == "tool_call" for message in result):
            recorded = _entries_to_transcript_messages(
                extract_recorded_tool_call_entries(
                    call_execution, allow_null_arguments=True
                )
            )
            if recorded:
                if not any(message.role == "user" for message in result):
                    user_messages = list(
                        ChatMessageModel.objects.filter(
                            call_execution=call_execution,
                            role=ChatMessageModel.RoleChoices.USER,
                            deleted=False,
                        ).order_by(*ChatMessageModel.TRANSCRIPT_ORDER)
                    )
                    base_time = start_time or (
                        user_messages[0].created_at if user_messages else None
                    )
                    for user_msg in user_messages:
                        content_array = user_msg.content
                        if not content_array or not isinstance(content_array, list):
                            continue
                        for msg_dict in content_array:
                            if not isinstance(msg_dict, dict):
                                continue
                            content = msg_dict.get("content", "")
                            if not content or is_stored_tool_activity(msg_dict):
                                continue
                            offset_ms = _time_number(msg_dict.get("start_time_ms"))
                            if offset_ms is not None:
                                time_sec = offset_ms / 1000.0
                            elif base_time:
                                time_sec = (
                                    user_msg.created_at - base_time
                                ).total_seconds() + (message_idx * 0.001)
                            else:
                                time_sec = float(message_idx)
                            result.append(
                                TranscriptMessage(
                                    role="user",
                                    content=content,
                                    time=time_sec,
                                )
                            )
                            message_idx += 1
                result.extend(recorded)

        result.sort(key=lambda m: m.time)
        return result


def get_tool_call_adapter(provider: str) -> ToolCallDataAdapter:
    """Factory — returns the right adapter for the customer's voice provider."""
    adapters: dict[str, Callable[[], ToolCallDataAdapter]] = {
        ProviderChoices.VAPI: VapiToolCallAdapter,
        ProviderChoices.LIVEKIT: LiveKitToolCallAdapter,
    }
    if provider == "livekit_bridge":
        provider = ProviderChoices.LIVEKIT
    adapter_cls = adapters.get(provider)
    if not adapter_cls:
        raise ValueError(f"No tool call adapter for provider: {provider}")
    return adapter_cls()
