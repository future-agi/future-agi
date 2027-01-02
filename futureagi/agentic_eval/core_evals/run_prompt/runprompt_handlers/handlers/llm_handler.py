"""
LLM Handler for chat completion models.

This handler implements sync and async execution for LLM completions:
- GPT-4, GPT-5, o1/o3 reasoning models
- Claude models
- Llama, Mistral, and other LiteLLM-supported models

Features:
- Regular (non-streaming) completion
- Streaming with WebSocket support and chunk buffering
- Tool call handling
- Stop streaming signal handling
- Custom model delegation
"""

import json
import time
from contextlib import AsyncExitStack, ExitStack
from typing import Any, Dict, List, Optional

import litellm
import structlog
from asgiref.sync import sync_to_async

from model_hub.utils.litellm_client_guard import (
    async_guarded_litellm_client,
    guarded_litellm_client,
)
from model_hub.utils.model_endpoints import _capture_llm_messages
from model_hub.utils.websocket_manager import WebSocketManager
from agentic_eval.core_evals.run_prompt.error_handler import (
    AUTH_ERROR_LOG_MESSAGE,
    ErrorContext,
    auth_safe_cause,
    find_provider_auth_error,
    handle_api_error,
    is_provider_auth_error,
    litellm_try_except,
    reraised_provider_error,
)

from agentic_eval.core_evals.run_prompt.runprompt_handlers.base_handler import (
    BaseModelHandler,
    HandlerResponse,
    ModelHandlerContext,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.payload_builder import (
    PayloadBuilder,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.response_formatter import (
    ResponseFormatter,
)

logger = structlog.get_logger(__name__)


# Buffer configuration for streaming
MAX_BUFFER_SIZE = 60  # Characters to buffer before sending WebSocket message


class LLMHandler(BaseModelHandler):
    """
    Handler for LLM chat completion models.

    Supports both regular and streaming completions with WebSocket integration
    for real-time updates. Handles tool calling, custom models, and all
    LiteLLM-supported providers.
    """

    def __init__(self, context: ModelHandlerContext):
        """
        Initialize LLM handler.

        Args:
            context: ModelHandlerContext with model configuration
        """
        super().__init__(context)
        self._validate_context()

    def execute_sync(self, streaming: bool = False) -> HandlerResponse:
        """
        Execute LLM completion synchronously.

        Args:
            streaming: Whether to stream the response via WebSocket

        Returns:
            HandlerResponse with completion results
        """
        start_time = time.time()

        # Build payload using utility
        payload = self._build_payload()

        # An experiment row keeps what was asked: its evaluations can read it.
        _capture_llm_messages(payload)
        if streaming:
            return self._streaming_execution(payload, start_time)
        else:
            return self._regular_execution(payload, start_time)

    async def execute_async(self, streaming: bool = False) -> HandlerResponse:
        """
        Execute LLM completion asynchronously.

        Args:
            streaming: Whether to stream the response via WebSocket

        Returns:
            HandlerResponse with completion results
        """
        start_time = time.time()

        # Build payload using utility
        payload = self._build_payload()

        if streaming:
            return await self._streaming_execution_async(payload, start_time)
        else:
            return await self._regular_execution_async(payload, start_time)

    def _build_payload(self) -> dict[str, Any]:
        """The LiteLLM payload of this call.

        A managed Future AGI credits route carries no provider key and skips
        ``_add_api_key`` completely so no credentials enter the request dict.
        An AI Gateway key saved for a custom base URL keeps that URL as
        ``api_base``, so the direct call made when the gateway one fails goes
        to the same host (through the guarded client), never to the vendor's.
        The gateway call reads neither field.
        """
        if self.context.managed_route_binding is not None:
            return PayloadBuilder.build_llm_payload(
                self.context,
                self.context.provider or "openai",
                None,
                custom_goes_to_http=True,
                include_api_key=False,
            )
        api_key, api_base = self.context.api_key, None
        if self.context.uses_gateway_provider_key and self.context.provider != "azure":
            from model_hub.services.gateway_provider_keys import split_custom_endpoint

            api_key, api_base = split_custom_endpoint(api_key)
        payload = PayloadBuilder.build_llm_payload(
            self.context,
            self.context.provider or "openai",
            api_key,
            # A custom model is delegated to CustomModelHandler by the caller.
            custom_goes_to_http=True,
        )
        if api_base:
            payload["api_base"] = api_base
        return payload

    # -------------------------------------------------------------------------
    # Org-Bound AI Gateway Routing (BYOK: Settings > AI Providers & Gateway BYOK)
    # -------------------------------------------------------------------------

    def _build_managed_request(
        self, payload: dict[str, Any], *, stream: bool = False
    ) -> dict[str, Any]:
        """Build request kwargs for ``managed_chat_completion(_async)``.

        Omits ``thinking`` (rejected by the gateway's managed allowlist with
        HTTP 400); ``reasoning_effort`` stays supported.
        """
        request = {k: v for k, v in payload.items() if k != "thinking"}
        if stream:
            request["stream"] = True
            request["stream_options"] = {"include_usage": True}
        return request

    def _should_route_through_org_gateway(self, payload: dict[str, Any]) -> bool:
        if self.context.managed_route_binding is not None:
            return False
        if not self.context.organization_id:
            return False
        if self._is_custom_model(payload):
            return False
        if self.context.uses_gateway_provider_key:
            return True
        if self.context.uses_saved_provider_key:
            from agentcc.services.platform_key import extract_plain_provider_key

            return extract_plain_provider_key(self.context.api_key) is not None
        return False

    def _gateway_extra_headers(self) -> dict[str, str]:
        from agentcc.services.platform_key import (
            build_platform_gateway_headers,
            extract_plain_provider_key,
        )

        # Settings > AI Providers keys are sent over the internal URL via the
        # per-request provider key header; Gateway BYOK rows already live in the
        # gateway's org provider config so no raw key needs to cross the wire.
        provider_api_key = None
        if (
            self.context.uses_saved_provider_key
            and not self.context.uses_gateway_provider_key
        ):
            provider_api_key = extract_plain_provider_key(self.context.api_key)

        source = self.context.source
        if not source:
            if self.context.run_type == "run_prompt" and self.context.template_id:
                source = "prompt_playground"
            else:
                source = "run_prompt"

        return build_platform_gateway_headers(
            organization_id=self.context.organization_id,
            source=source,
            workspace_id=self.context.workspace_id,
            run_type=self.context.run_type,
            template_id=self.context.template_id,
            dataset_id=self.context.dataset_id,
            run_id=self.context.run_id,
            provider_api_key=provider_api_key,
            provider=self.context.provider,
        )

    def _build_gateway_kwargs(
        self, payload: dict[str, Any], *, stream: bool = False
    ) -> dict[str, Any]:
        allowed = (
            "model",
            "messages",
            "temperature",
            "max_tokens",
            "top_p",
            "frequency_penalty",
            "presence_penalty",
            "response_format",
            "tools",
            "tool_choice",
            "reasoning_effort",
            "timeout",
        )
        kwargs: dict[str, Any] = {
            k: payload[k] for k in allowed if k in payload and payload[k] is not None
        }
        existing_extra_body = payload.get("extra_body")
        thinking = payload.get("thinking")
        extra_body: dict[str, Any] = (
            dict(existing_extra_body) if isinstance(existing_extra_body, dict) else {}
        )
        if thinking is not None:
            extra_body["thinking"] = (
                dict(thinking) if isinstance(thinking, dict) else thinking
            )
        if extra_body:
            kwargs["extra_body"] = extra_body
        if stream:
            kwargs["stream"] = True
            kwargs["stream_options"] = {"include_usage": True}
        kwargs["extra_headers"] = self._gateway_extra_headers()
        return kwargs

    def _try_gateway_completion(
        self, payload: dict[str, Any], *, stream: bool = False
    ) -> Any:
        if not self._should_route_through_org_gateway(payload):
            return None
        from agentcc.services.platform_key import (
            get_org_gateway_client,
            is_gateway_policy_refusal,
        )

        client_pair = get_org_gateway_client(
            self.context.organization_id, async_client=False
        )
        if client_pair is None:
            return None
        client, _ = client_pair
        effective_retries = (
            self.context.num_retries
            if self.context.num_retries is not None
            else (0 if self.context.timeout is not None else None)
        )
        if effective_retries is not None and hasattr(client, "with_options"):
            client = client.with_options(max_retries=effective_retries)
        try:
            return client.chat.completions.create(
                **self._build_gateway_kwargs(payload, stream=stream)
            )
        except Exception as gw_err:
            if is_gateway_policy_refusal(gw_err):
                raise
            if self.context.timeout is not None and self._is_timeout_error(gw_err):
                raise
            logger.warning(
                "run_prompt_gateway_fallback",
                error_type=type(gw_err).__name__,
                model=payload.get("model"),
                organization_id=str(self.context.organization_id),
                stream=stream,
            )
            return None

    async def _try_gateway_completion_async(
        self, payload: dict[str, Any], *, stream: bool = False
    ) -> Any:
        if not self._should_route_through_org_gateway(payload):
            return None
        from agentcc.services.platform_key import (
            get_org_gateway_client,
            is_gateway_policy_refusal,
        )

        client_pair = await sync_to_async(
            get_org_gateway_client, thread_sensitive=True
        )(self.context.organization_id, async_client=True)
        if client_pair is None:
            return None
        client, _ = client_pair
        effective_retries = (
            self.context.num_retries
            if self.context.num_retries is not None
            else (0 if self.context.timeout is not None else None)
        )
        if effective_retries is not None and hasattr(client, "with_options"):
            client = client.with_options(max_retries=effective_retries)
        try:
            return await client.chat.completions.create(
                **self._build_gateway_kwargs(payload, stream=stream)
            )
        except Exception as gw_err:
            if is_gateway_policy_refusal(gw_err):
                raise
            if self.context.timeout is not None and self._is_timeout_error(gw_err):
                raise
            logger.warning(
                "run_prompt_async_gateway_fallback",
                error_type=type(gw_err).__name__,
                model=payload.get("model"),
                organization_id=str(self.context.organization_id),
                stream=stream,
            )
            return None

    # -------------------------------------------------------------------------
    # Regular (Non-Streaming) Execution
    # -------------------------------------------------------------------------

    def _regular_execution(
        self, payload: Dict[str, Any], start_time: float
    ) -> HandlerResponse:
        """
        Execute non-streaming LLM completion.

        Args:
            payload: LiteLLM payload
            start_time: Request start time

        Returns:
            HandlerResponse with completion results
        """
        # Check for custom model
        if self._is_custom_model(payload):
            return self._execute_custom_model(payload, start_time)

        if self.context.managed_route_binding is not None:
            from model_hub.services.model_route import managed_chat_completion

            response = managed_chat_completion(
                self.context.managed_route_binding,
                self._build_managed_request(payload, stream=False),
            )
        else:
            response = self._try_gateway_completion(payload, stream=False)
            if response is None:
                with (
                    litellm_try_except(),
                    guarded_litellm_client(
                        payload, provider=self.context.provider
                    ) as client_kwargs,
                ):
                    response = litellm.completion(
                        **payload, drop_params=True, **client_kwargs
                    )

        # Validate response is not None
        self._validate_response_not_empty(response, response_type="LLM")

        # Check for tool calls (allows empty content)
        has_tool_calls = bool(
            self.context.tools and response.choices[0].message.tool_calls
        )

        # Validate response content is not empty (unless tool calls are present)
        response_content = response.choices[0].message.content
        self._validate_response_not_empty(
            response_content,
            has_tool_calls=has_tool_calls,
            response_type="LLM",
        )

        # Format response
        formatted_response, value_info = ResponseFormatter.format_llm_response(
            response=response,
            model=self.context.model,
            start_time=start_time,
            tools=self.context.tools,
            output_format=self.context.output_format,
            show_reasoning_process=self.context.show_reasoning_process,
        )

        return HandlerResponse(
            response=formatted_response,
            start_time=start_time,
            end_time=time.time(),
            model=response.model,
            metadata=value_info.get("metadata", {}),
            data_response=value_info["data"]["response"],
        )

    async def _regular_execution_async(
        self, payload: Dict[str, Any], start_time: float
    ) -> HandlerResponse:
        """
        Execute non-streaming LLM completion asynchronously.

        Args:
            payload: LiteLLM payload
            start_time: Request start time

        Returns:
            HandlerResponse with completion results
        """
        # Check for custom model
        if self._is_custom_model(payload):
            return await sync_to_async(self._execute_custom_model)(payload, start_time)

        # Note: litellm_try_except is a sync context manager, but we wrap just the call
        # since acompletion is atomic. For proper error handling, catch litellm exceptions.
        if self.context.managed_route_binding is not None:
            from model_hub.services.model_route import managed_chat_completion_async

            response = await managed_chat_completion_async(
                self.context.managed_route_binding,
                self._build_managed_request(payload, stream=False),
            )
        else:
            response = await self._try_gateway_completion_async(payload, stream=False)
            if response is None:
                with litellm_try_except():
                    async with async_guarded_litellm_client(
                        payload, provider=self.context.provider
                    ) as client_kwargs:
                        response = await litellm.acompletion(
                            **payload, drop_params=True, **client_kwargs
                        )

        # Validate response is not None
        self._validate_response_not_empty(response, response_type="LLM")

        # Check for tool calls (allows empty content)
        has_tool_calls = bool(
            self.context.tools and response.choices[0].message.tool_calls
        )

        # Validate response content is not empty (unless tool calls are present)
        response_content = response.choices[0].message.content
        self._validate_response_not_empty(
            response_content,
            has_tool_calls=has_tool_calls,
            response_type="LLM",
        )

        # Format response
        formatted_response, value_info = ResponseFormatter.format_llm_response(
            response=response,
            model=self.context.model,
            start_time=start_time,
            tools=self.context.tools,
            output_format=self.context.output_format,
            show_reasoning_process=self.context.show_reasoning_process,
        )

        return HandlerResponse(
            response=formatted_response,
            start_time=start_time,
            end_time=time.time(),
            model=response.model,
            metadata=value_info.get("metadata", {}),
            data_response=value_info["data"]["response"],
        )

    # -------------------------------------------------------------------------
    # Streaming Execution
    # -------------------------------------------------------------------------

    def _streaming_execution(
        self, payload: Dict[str, Any], start_time: float
    ) -> HandlerResponse:
        """
        Execute streaming LLM completion with WebSocket updates.

        Args:
            payload: LiteLLM payload
            start_time: Request start time

        Returns:
            HandlerResponse with completion results
        """
        response_chunks: List[str] = []  # Use list for efficient string accumulation
        ws_manager = self._get_ws_manager()

        # Send started message
        self._ws_send_started(ws_manager)

        # Handle custom model
        if self._is_custom_model(payload):
            return self._handle_custom_model_streaming(ws_manager, payload, start_time)

        # Enable streaming
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}

        # Buffer for accumulating chunks
        chunk_buffer = ""
        buffer_size = 0
        last_sent_chunk_pos = -1
        tool_calls: List[Dict[str, Any]] = []
        chunk = None

        # Thinking state tracking
        thinking_started = False
        thinking_finished = False

        guard_stack = ExitStack()
        response = None
        try:
            if self.context.managed_route_binding is not None:
                from model_hub.services.model_route import managed_chat_completion

                response = managed_chat_completion(
                    self.context.managed_route_binding,
                    self._build_managed_request(payload, stream=True),
                )
            else:
                response = self._try_gateway_completion(payload, stream=True)
                if response is None:
                    client_kwargs = guard_stack.enter_context(
                        guarded_litellm_client(payload, provider=self.context.provider)
                    )
                    with litellm_try_except():
                        response = litellm.completion(
                            **payload, drop_params=True, **client_kwargs
                        )

            for i, chunk in enumerate(response):
                # Check for stop signal
                if self._check_stop_streaming(ws_manager):
                    response_content = "".join(response_chunks)
                    return self._handle_streaming_stopped(
                        ws_manager, response_content, chunk_buffer, i, chunk, start_time
                    )

                # Process chunk
                if chunk.choices and chunk.choices[0].delta:
                    delta = chunk.choices[0].delta

                    # Handle reasoning/thinking content (o1/o3 models)
                    if hasattr(delta, "reasoning_content") and delta.reasoning_content:
                        if self.context.show_reasoning_process:
                            if not thinking_started:
                                thinking_tag = "<thinking>\n"
                                response_chunks.append(thinking_tag)
                                self._ws_send_running(ws_manager, thinking_tag, i)
                                thinking_started = True
                            response_chunks.append(delta.reasoning_content)
                            self._ws_send_running(
                                ws_manager, delta.reasoning_content, i
                            )

                    # Handle text content
                    if delta.content:
                        # Close thinking tag when regular content starts
                        if (
                            thinking_started
                            and not thinking_finished
                            and self.context.show_reasoning_process
                        ):
                            closing_tag = "\n</thinking>\n\n"
                            response_chunks.append(closing_tag)
                            self._ws_send_running(ws_manager, closing_tag, i)
                            thinking_finished = True

                        chunk_message = delta.content
                        response_chunks.append(chunk_message)  # Efficient append
                        chunk_buffer += chunk_message
                        buffer_size += len(chunk_message)

                        # Send buffered chunks when buffer is full
                        if buffer_size >= MAX_BUFFER_SIZE:
                            self._ws_send_running(ws_manager, chunk_buffer, i)
                            # Join chunks efficiently for caching
                            current_response = "".join(response_chunks)
                            self._ws_cache_response(ws_manager, current_response, i)
                            chunk_buffer = ""
                            buffer_size = 0
                            last_sent_chunk_pos = i

                    # Handle tool calls
                    elif self.context.tools and delta.tool_calls:
                        tool_calls = ResponseFormatter.accumulate_tool_calls(
                            tool_calls, delta.tool_calls
                        )

        except Exception as e:
            response_content = "".join(response_chunks)
            return self._handle_streaming_error(
                ws_manager,
                e,
                response_content,
                chunk_buffer,
                last_sent_chunk_pos,
                start_time,
            )
        finally:
            if (
                self.context.managed_route_binding is not None
                and response is not None
                and callable(getattr(response, "close", None))
            ):
                response.close()
            guard_stack.close()

        # Join all chunks efficiently at the end
        response_content = "".join(response_chunks)

        # Send any remaining buffered chunks
        if chunk_buffer:
            self._ws_send_running(ws_manager, chunk_buffer, last_sent_chunk_pos + 1)

        # Handle tool calls
        if tool_calls:
            tool_calls_str = json.dumps(tool_calls)
            response_content += tool_calls_str
            self._ws_send_running(ws_manager, tool_calls_str, last_sent_chunk_pos + 2)

        # Check for stop before sending completed
        if self._check_stop_streaming(ws_manager):
            return self._build_stopped_response(response_content, chunk, start_time)

        # Build metadata from final chunk
        metadata = ResponseFormatter.build_streaming_metadata(
            chunk, start_time, model=self.context.model
        )

        # Send completed message
        self._ws_send_completed(ws_manager, metadata)

        return HandlerResponse(
            response=response_content,
            start_time=start_time,
            end_time=time.time(),
            model=chunk.model if chunk else self.context.model,
            metadata=metadata,
        )

    async def _streaming_execution_async(
        self, payload: Dict[str, Any], start_time: float
    ) -> HandlerResponse:
        """
        Execute streaming LLM completion asynchronously with WebSocket updates.

        Args:
            payload: LiteLLM payload
            start_time: Request start time

        Returns:
            HandlerResponse with completion results
        """
        response_chunks: List[str] = []  # Use list for efficient string accumulation
        ws_manager = self.context.ws_manager

        # Send started message
        await self._ws_send_started_async(ws_manager)

        # Handle custom model
        if self._is_custom_model(payload):
            return await self._handle_custom_model_streaming_async(
                ws_manager, payload, start_time
            )

        # Enable streaming
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}

        # Buffer for accumulating chunks
        chunk_buffer = ""
        buffer_size = 0
        last_sent_chunk_pos = -1
        tool_calls: List[Dict[str, Any]] = []
        chunk = None
        i = -1  # Start at -1 so first chunk is at position 0 (consistent with sync)

        # Thinking state tracking
        thinking_started = False
        thinking_finished = False

        guard_stack = AsyncExitStack()
        response = None
        try:
            if self.context.managed_route_binding is not None:
                from model_hub.services.model_route import (
                    managed_chat_completion_async,
                )

                response = await managed_chat_completion_async(
                    self.context.managed_route_binding,
                    self._build_managed_request(payload, stream=True),
                )
            else:
                response = await self._try_gateway_completion_async(
                    payload, stream=True
                )
                if response is None:
                    client_kwargs = await guard_stack.enter_async_context(
                        async_guarded_litellm_client(
                            payload, provider=self.context.provider
                        )
                    )
                    response = await litellm.acompletion(
                        **payload, drop_params=True, **client_kwargs
                    )

            async for chunk in response:
                i += 1

                # Check for stop signal
                if await self._check_stop_streaming_async(ws_manager):
                    response_content = "".join(response_chunks)
                    return await self._handle_streaming_stopped_async(
                        ws_manager, response_content, chunk_buffer, i, chunk, start_time
                    )

                # Process chunk
                if chunk.choices and chunk.choices[0].delta:
                    delta = chunk.choices[0].delta

                    # Handle reasoning/thinking content (o1/o3 models)
                    if hasattr(delta, "reasoning_content") and delta.reasoning_content:
                        if self.context.show_reasoning_process:
                            if not thinking_started:
                                thinking_tag = "<thinking>\n"
                                response_chunks.append(thinking_tag)
                                await self._ws_send_running_async(
                                    ws_manager, thinking_tag, i
                                )
                                thinking_started = True
                            response_chunks.append(delta.reasoning_content)
                            await self._ws_send_running_async(
                                ws_manager, delta.reasoning_content, i
                            )

                    # Handle text content
                    if delta.content:
                        # Close thinking tag when regular content starts
                        if (
                            thinking_started
                            and not thinking_finished
                            and self.context.show_reasoning_process
                        ):
                            closing_tag = "\n</thinking>\n\n"
                            response_chunks.append(closing_tag)
                            await self._ws_send_running_async(
                                ws_manager, closing_tag, i
                            )
                            thinking_finished = True

                        chunk_message = delta.content
                        response_chunks.append(chunk_message)  # Efficient append
                        chunk_buffer += chunk_message
                        buffer_size += len(chunk_message)

                        # Send buffered chunks when buffer is full
                        if buffer_size >= MAX_BUFFER_SIZE:
                            await self._ws_send_running_async(
                                ws_manager, chunk_buffer, i
                            )
                            # Join chunks efficiently for caching
                            current_response = "".join(response_chunks)
                            await self._ws_cache_response_async(
                                ws_manager, current_response, i
                            )
                            chunk_buffer = ""
                            buffer_size = 0
                            last_sent_chunk_pos = i

                    # Handle tool calls
                    elif self.context.tools and delta.tool_calls:
                        tool_calls = ResponseFormatter.accumulate_tool_calls(
                            tool_calls, delta.tool_calls
                        )

        except Exception as e:
            response_content = "".join(response_chunks)
            return await self._handle_streaming_error_async(
                ws_manager,
                e,
                response_content,
                chunk_buffer,
                last_sent_chunk_pos,
                start_time,
            )
        finally:
            if (
                self.context.managed_route_binding is not None
                and response is not None
                and callable(getattr(response, "aclose", None))
            ):
                await response.aclose()
            await guard_stack.aclose()

        # Join all chunks efficiently at the end
        response_content = "".join(response_chunks)

        # Send any remaining buffered chunks
        if chunk_buffer:
            await self._ws_send_running_async(
                ws_manager, chunk_buffer, last_sent_chunk_pos + 1
            )

        # Handle tool calls
        if tool_calls:
            tool_calls_str = json.dumps(tool_calls)
            response_content += tool_calls_str
            await self._ws_send_running_async(
                ws_manager, tool_calls_str, last_sent_chunk_pos + 2
            )

        # Check for stop before sending completed
        if await self._check_stop_streaming_async(ws_manager):
            return self._build_stopped_response(response_content, chunk, start_time)

        # Build metadata from final chunk
        metadata = ResponseFormatter.build_streaming_metadata(
            chunk, start_time, model=self.context.model
        )

        # Send completed message
        await self._ws_send_completed_async(ws_manager, metadata)

        return HandlerResponse(
            response=response_content,
            start_time=start_time,
            end_time=time.time(),
            model=chunk.model if chunk else self.context.model,
            metadata=metadata,
        )

    # -------------------------------------------------------------------------
    # WebSocket Helpers (Sync) - Uses base class methods for basic operations
    # -------------------------------------------------------------------------

    def _ws_send_stopped(
        self, ws_manager: WebSocketManager, partial_response: str
    ) -> None:
        """Send streaming stopped message."""
        ws_manager.send_stopped_message(
            template_id=str(self.context.template_id),
            version=self.context.version,
            partial_response=partial_response,
            result_index=self.context.result_index,
            num_results=self.context.num_results,
        )

    def _ws_cache_response(
        self, ws_manager: WebSocketManager, response: str, chunk_pos: int
    ) -> None:
        """Cache current response state."""
        ws_manager.set_cached_response(
            template_id=str(self.context.template_id),
            version=self.context.version,
            index=self.context.result_index,
            response_data={
                "response": response,
                "error": None,
                "last_chunk_pos": chunk_pos,
            },
        )

    def _check_stop_streaming(self, ws_manager: WebSocketManager) -> bool:
        """Check if streaming should be stopped."""
        return ws_manager.is_streaming_stopped(
            str(self.context.template_id), self.context.version
        )

    # -------------------------------------------------------------------------
    # WebSocket Helpers (Async) - Uses base class methods for basic operations
    # -------------------------------------------------------------------------

    async def _ws_send_stopped_async(self, ws_manager, partial_response: str) -> None:
        """Send streaming stopped message (async)."""
        await ws_manager.send_stopped_message(
            template_id=str(self.context.template_id),
            version=self.context.version,
            partial_response=partial_response,
            result_index=self.context.result_index,
            num_results=self.context.num_results,
        )

    async def _ws_cache_response_async(
        self, ws_manager, response: str, chunk_pos: int
    ) -> None:
        """Cache current response state (async)."""
        await ws_manager.set_cached_response(
            template_id=str(self.context.template_id),
            version=self.context.version,
            index=self.context.result_index,
            response_data={
                "response": response,
                "error": None,
                "last_chunk_pos": chunk_pos,
            },
        )

    async def _check_stop_streaming_async(self, ws_manager) -> bool:
        """Check if streaming should be stopped (async)."""
        return await ws_manager.is_streaming_stopped(
            str(self.context.template_id), self.context.version
        )

    # -------------------------------------------------------------------------
    # Streaming Error and Stop Handlers
    # -------------------------------------------------------------------------

    def _handle_streaming_stopped(
        self,
        ws_manager: WebSocketManager,
        response_content: str,
        chunk_buffer: str,
        chunk_pos: int,
        chunk: Any,
        start_time: float,
    ) -> HandlerResponse:
        """Handle streaming stopped by user."""
        self.logger.info(
            f"Streaming stopped for template {self.context.template_id}, "
            f"version {self.context.version}"
        )

        # Send remaining buffer
        if chunk_buffer:
            self._ws_send_running(ws_manager, chunk_buffer, chunk_pos)

        # Send stopped message
        self._ws_send_stopped(ws_manager, response_content)

        # Cleanup
        ws_manager.cleanup_streaming_data(
            str(self.context.template_id), self.context.version
        )

        return self._build_stopped_response(response_content, chunk, start_time)

    async def _handle_streaming_stopped_async(
        self,
        ws_manager,
        response_content: str,
        chunk_buffer: str,
        chunk_pos: int,
        chunk: Any,
        start_time: float,
    ) -> HandlerResponse:
        """Handle streaming stopped by user (async)."""
        self.logger.info(
            f"Streaming stopped for template {self.context.template_id}, "
            f"version {self.context.version}"
        )

        # Send remaining buffer
        if chunk_buffer:
            await self._ws_send_running_async(ws_manager, chunk_buffer, chunk_pos)

        # Send stopped message
        await self._ws_send_stopped_async(ws_manager, response_content)

        # Cleanup
        await ws_manager.cleanup_streaming_data(
            str(self.context.template_id), self.context.version
        )

        return self._build_stopped_response(response_content, chunk, start_time)

    def _handle_streaming_error(
        self,
        ws_manager: WebSocketManager,
        error: Exception,
        response_content: str,
        chunk_buffer: str,
        last_sent_chunk_pos: int,
        start_time: float,
    ) -> HandlerResponse:
        """Handle streaming error."""
        self._log_streaming_error(error)

        # Re-raise specific errors
        if "value must be a string" in str(error):
            raise Exception(str(error))

        # Send remaining buffer
        if chunk_buffer:
            try:
                self._ws_send_running(ws_manager, chunk_buffer, last_sent_chunk_pos + 1)
            except Exception as buffer_error:  # noqa: BLE001
                self._log_secondary_failure(
                    f"Failed to send remaining buffer: {buffer_error}", error
                )

        from model_hub.services.model_route import (
            ModelRouteError,
            managed_route_failure,
        )

        managed_error: ModelRouteError | None = None
        if isinstance(error, ModelRouteError):
            managed_error = error
        elif self.context.managed_route_binding is not None:
            managed_error = managed_route_failure(error)

        if managed_error is not None:
            concise_error = str(managed_error)
        else:
            context = self._error_context()
            concise_error = self._streamed_error_message(
                error, handle_api_error(error, self.logger, context)
            )

        # Send error message
        self._ws_send_error(ws_manager, concise_error)

        # Cache error
        try:
            ws_manager.set_cached_response(
                template_id=str(self.context.template_id),
                version=self.context.version,
                index=self.context.result_index,
                response_data={"response": response_content, "error": concise_error},
            )
        except Exception as cache_error:  # noqa: BLE001
            self._log_secondary_failure(
                f"Failed to cache error response: {cache_error}", error
            )

        if managed_error is not None:
            raise managed_error from None

        raise reraised_provider_error(concise_error, error) from auth_safe_cause(error)

    async def _handle_streaming_error_async(
        self,
        ws_manager,
        error: Exception,
        response_content: str,
        chunk_buffer: str,
        last_sent_chunk_pos: int,
        start_time: float,
    ) -> HandlerResponse:
        """Handle streaming error (async)."""
        self._log_streaming_error(error)

        # Re-raise specific errors
        if "value must be a string" in str(error):
            raise Exception(str(error))

        # Send remaining buffer
        if chunk_buffer:
            try:
                await self._ws_send_running_async(
                    ws_manager, chunk_buffer, last_sent_chunk_pos + 1
                )
            except Exception as buffer_error:  # noqa: BLE001
                self._log_secondary_failure(
                    f"Failed to send remaining buffer: {buffer_error}", error
                )

        from model_hub.services.model_route import (
            ModelRouteError,
            managed_route_failure,
        )

        managed_error: ModelRouteError | None = None
        if isinstance(error, ModelRouteError):
            managed_error = error
        elif self.context.managed_route_binding is not None:
            managed_error = managed_route_failure(error)

        if managed_error is not None:
            concise_error = str(managed_error)
        else:
            context = self._error_context()
            concise_error = self._streamed_error_message(
                error, handle_api_error(error, self.logger, context)
            )

        # Send error message
        await self._ws_send_error_async(ws_manager, concise_error)

        # Cache error
        try:
            await ws_manager.set_cached_response(
                template_id=str(self.context.template_id),
                version=self.context.version,
                index=self.context.result_index,
                response_data={"response": response_content, "error": concise_error},
            )
        except Exception as cache_error:  # noqa: BLE001
            self._log_secondary_failure(
                f"Failed to cache error response: {cache_error}", error
            )

        if managed_error is not None:
            raise managed_error from None

        raise reraised_provider_error(concise_error, error) from auth_safe_cause(error)

    def _log_streaming_error(self, error: Exception) -> None:
        from model_hub.services.model_route import ModelRouteError

        if isinstance(error, ModelRouteError):
            self.logger.warning(
                "Streaming managed route error",
                error_type=type(error).__name__,
                model=self.context.model,
            )
            return
        # A rejected key's provider text (and the traceback, which repeats it)
        # can echo part of the key, so log a fixed line without exc_info.
        if is_provider_auth_error(error):
            self.logger.error(": ".join(("Streaming error", AUTH_ERROR_LOG_MESSAGE)))
            return
        self.logger.exception(f"Streaming error: {error}")

    def _log_secondary_failure(self, message: str, error: Exception) -> None:
        # Raised while handling ``error``, so a traceback would render that
        # error too (as its context). Skip the traceback for a rejected key.
        if is_provider_auth_error(error):
            self.logger.error(message)
            return
        self.logger.exception(message)

    def _streamed_error_message(self, error: Exception, concise_error: str) -> str:
        """The message streamed and cached for a failed row. When the provider
        rejected the organization's saved key, that is the same clear message
        the row fails with, not the provider's raw text."""
        auth_error = find_provider_auth_error(error)
        if self.context.uses_saved_provider_key and auth_error is not None:
            from model_hub.services.provider_key_auth import (
                provider_key_rejected_message,
            )

            return provider_key_rejected_message(self.context.provider)
        return concise_error

    def _error_context(self) -> ErrorContext:
        return ErrorContext(
            model=self.context.model,
            temperature=self.context.temperature,
            max_tokens=self.context.max_tokens,
            message_count=len(self.context.messages) if self.context.messages else 0,
            output_format=self.context.output_format,
            organization_id=self.context.organization_id,
            workspace_id=self.context.workspace_id,
            template_id=self.context.template_id,
        )

    def _build_stopped_response(
        self, response_content: str, chunk: Any, start_time: float
    ) -> HandlerResponse:
        """Build response for stopped streaming."""
        return HandlerResponse(
            response=response_content,
            start_time=start_time,
            end_time=time.time(),
            model=chunk.model
            if chunk and hasattr(chunk, "model")
            else self.context.model,
            metadata={},
        )

    # -------------------------------------------------------------------------
    # Custom Model Handling
    # -------------------------------------------------------------------------

    def _is_custom_model(self, payload: Dict[str, Any]) -> bool:
        """Check if payload is for a custom model."""
        return payload.get("custom_llm_provider") == "custom"

    def _execute_custom_model(
        self, payload: Dict[str, Any], start_time: float
    ) -> HandlerResponse:
        """
        Execute custom model request by delegating to CustomModelHandler.

        This path is reached when a model is marked as custom in the payload
        but wasn't caught by the factory routing. This delegates to
        CustomModelHandler for proper handling.

        Args:
            payload: LiteLLM payload (unused - CustomModelHandler builds its own)
            start_time: Request start time (unused - CustomModelHandler tracks its own)

        Returns:
            HandlerResponse from CustomModelHandler
        """
        self.logger.info(
            "Delegating custom model to CustomModelHandler",
            model=self.context.model,
        )

        from .custom_model_handler import CustomModelHandler

        custom_handler = CustomModelHandler(self.context)
        return custom_handler.execute_sync(streaming=False)

    def _handle_custom_model_streaming(
        self,
        ws_manager: WebSocketManager,
        payload: Dict[str, Any],
        start_time: float,
    ) -> HandlerResponse:
        """
        Handle custom model in streaming mode.

        Custom models don't support true streaming, so we execute normally
        via CustomModelHandler and send the full response as a single chunk.

        Args:
            ws_manager: WebSocket manager for sending messages
            payload: LiteLLM payload (unused - CustomModelHandler builds its own)
            start_time: Request start time

        Returns:
            HandlerResponse from CustomModelHandler
        """
        self.logger.info(
            "Delegating custom model (streaming mode) to CustomModelHandler",
            model=self.context.model,
        )

        from .custom_model_handler import CustomModelHandler

        custom_handler = CustomModelHandler(self.context)
        response = custom_handler.execute_sync(streaming=False)

        # Send the full response as a single chunk since custom models
        # don't support true streaming
        if response.response:
            self._ws_send_running(ws_manager, response.response, 0)

        # Send completed message
        self._ws_send_completed(ws_manager, response.metadata)

        return response

    async def _handle_custom_model_streaming_async(
        self,
        ws_manager,
        payload: Dict[str, Any],
        start_time: float,
    ) -> HandlerResponse:
        """
        Handle custom model in streaming mode (async).

        Custom models don't support true streaming, so we execute normally
        via CustomModelHandler and send the full response as a single chunk.

        Args:
            ws_manager: WebSocket manager for sending messages
            payload: LiteLLM payload (unused - CustomModelHandler builds its own)
            start_time: Request start time

        Returns:
            HandlerResponse from CustomModelHandler
        """
        self.logger.info(
            "Delegating custom model (async streaming mode) to CustomModelHandler",
            model=self.context.model,
        )

        from .custom_model_handler import CustomModelHandler

        # The constructor loads the model config from the database, which
        # Django refuses to do on the event loop.
        custom_handler = await sync_to_async(CustomModelHandler)(self.context)
        response = await custom_handler.execute_async(streaming=False)

        # Send the full response as a single chunk since custom models
        # don't support true streaming
        if response.response:
            await self._ws_send_running_async(ws_manager, response.response, 0)

        # Send completed message
        await self._ws_send_completed_async(ws_manager, response.metadata)

        return response
