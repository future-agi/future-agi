"""
Speech API Handler - Standard TTS via litellm.speech().

This handler uses the standard speech API for TTS:
- OpenAI TTS (tts-1, tts-1-hd)
- Azure TTS
- Vertex AI TTS
- Other litellm-supported TTS providers

Features:
- Provider-specific voice configuration
- Support for various audio formats
- Fallback to audio-preview for 404 errors (optional)
"""

import time
from typing import Any, Dict

import litellm
import structlog
from asgiref.sync import sync_to_async

from agentic_eval.core_evals.run_prompt.runprompt_handlers.base_handler import (
    BaseModelHandler,
    HandlerResponse,
    ModelHandlerContext,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.audio_processor import (
    AudioProcessor,
)
from model_hub.utils.custom_model_credentials import audio_credential_kwargs
from model_hub.utils.litellm_client_guard import (
    async_guarded_litellm_client,
    guarded_litellm_client,
)

logger = structlog.get_logger(__name__)


class SpeechAPIHandler(BaseModelHandler):
    """
    Handler for standard TTS via litellm.speech() API.

    Supports all litellm TTS-capable providers:
    - OpenAI (tts-1, tts-1-hd)
    - Azure
    - Vertex AI
    - And others

    Provider-specific handling:
    - vertex_ai/: Voice as dict, optional audioConfig
    - gemini/: Simple string voice/format
    - OpenAI/others: String voice/format
    """

    def __init__(self, context: ModelHandlerContext):
        """
        Initialize speech API handler.

        Args:
            context: ModelHandlerContext with TTS configuration
        """
        super().__init__(context)
        self._validate_context()

    def _build_speech_params(self, input_text: str) -> Dict[str, Any]:
        """
        Build provider-specific speech parameters.

        Uses AudioProcessor.build_speech_params for provider-specific
        voice and format configuration.

        Args:
            input_text: Text to convert to speech

        Returns:
            Dictionary of speech parameters for litellm.speech()
        """
        credential = audio_credential_kwargs(
            self.context.api_key, self.context.provider, self.context.model
        )
        has_api_key = "api_key" in credential
        params = AudioProcessor.build_speech_params(
            model=self.context.model,
            input_text=input_text,
            api_key=credential.pop("api_key", None),
            run_prompt_config=self.context.run_prompt_config,
        )
        if not has_api_key:
            params.pop("api_key", None)
        # A saved credential goes only to its own provider.
        params.update(credential)
        return params

    def _is_audio_preview_alias(self) -> bool:
        """
        Check if the model is an audio-preview name that reached this handler.

        TTSHandler only routes exact gpt-4o-audio-preview names to
        AudioPreviewHandler, so provider-qualified names (for example
        "openai/gpt-4o-audio-preview") arrive here and rely on the
        completion fallback below.
        """
        return "gpt-4o-audio-preview" in self.context.model

    def _extract_input_text(self) -> str:
        """
        Text sent in the speech request.

        Literal TTS speaks the user script only. Audio-preview aliases are
        completion-generated audio: they keep every role, as before, so the
        404 fallback to AudioPreviewHandler behaves exactly as it did.
        """
        if self._is_audio_preview_alias():
            return AudioProcessor.extract_text_from_messages(self.context.messages)
        return AudioProcessor.extract_literal_speech_script(self.context.messages)

    def _should_fallback_to_completion(self, error: Exception) -> bool:
        """
        Check if we should fallback to completion endpoint for audio-preview.

        Some audio-preview models may fail with 404 on the speech endpoint
        and need to use the completion endpoint instead.

        Args:
            error: The exception that occurred

        Returns:
            True if we should try the completion endpoint fallback
        """
        error_str = str(error).lower()
        is_404_error = "404" in error_str or "invalid url" in error_str

        return is_404_error and self._is_audio_preview_alias()

    def execute_sync(self, streaming: bool = False) -> HandlerResponse:
        """
        Execute TTS request synchronously via litellm.speech().

        Args:
            streaming: Not used for TTS

        Returns:
            HandlerResponse with audio URL and metadata
        """
        start_time = time.time()

        try:
            # Extract input text
            input_text = self._extract_input_text()

            # Build speech parameters
            speech_params = self._build_speech_params(input_text)

            self.logger.info(
                f"TTS request initiated via litellm.speech()",
                model=self.context.model,
                input_length=len(input_text),
                voice=speech_params.get("voice", "default"),
            )

            # Execute speech API call with drop_params=True to handle provider differences
            with guarded_litellm_client(
                speech_params, provider=self.context.provider, operation="speech"
            ) as client_kwargs:
                audio_response = litellm.speech(
                    **speech_params, drop_params=True, **client_kwargs
                )

            # Validate response is not None
            self._validate_response_not_empty(audio_response, response_type="TTS")

            # Validate response has audio content
            if not hasattr(audio_response, "content") or not audio_response.content:
                self.logger.warning(
                    "TTS returned no audio content",
                    model=self.context.model,
                )
                raise Exception(
                    "TTS returned no audio content. This may be due to API issues."
                )

            # Format output
            s3_url, value_info = AudioProcessor.format_audio_output(
                audio_bytes=audio_response.content,
                model=self.context.model,
                start_time=start_time,
                input_text=input_text,
            )

            return HandlerResponse(
                response=s3_url,
                start_time=start_time,
                end_time=time.time(),
                model=self.context.model,
                metadata=value_info.get("metadata", {}),
            )

        except Exception as e:  # noqa: BLE001 - the failure becomes this run's response
            # Check if we should fallback to completion endpoint
            if self._should_fallback_to_completion(e):
                self.logger.warning(
                    f"litellm.speech() failed with 404, falling back to completion endpoint",
                    model=self.context.model,
                    error=str(e),
                )
                return self._fallback_to_completion_sync(start_time)

            # The provider's error text can quote the credentials it rejected.
            self.logger.error(
                "Speech API TTS execution failed",
                error_type=type(e).__name__,
                status_code=getattr(e, "status_code", None),
            )
            return self._build_handler_response(
                response=None,
                start_time=start_time,
                failure=str(e),
                error=e,
            )

    async def execute_async(self, streaming: bool = False) -> HandlerResponse:
        """
        Execute TTS request asynchronously via litellm.aspeech().

        Only the output formatting and upload step is wrapped with
        sync_to_async.

        Args:
            streaming: Not used for TTS

        Returns:
            HandlerResponse with audio URL and metadata
        """
        start_time = time.time()

        try:
            # Extract input text
            input_text = self._extract_input_text()

            # Build speech parameters
            speech_params = self._build_speech_params(input_text)

            self.logger.info(
                f"TTS request initiated via litellm.speech() (async)",
                model=self.context.model,
                input_length=len(input_text),
                voice=speech_params.get("voice", "default"),
            )

            # Execute speech API call with drop_params=True to handle provider differences
            async with async_guarded_litellm_client(
                speech_params, provider=self.context.provider, operation="speech"
            ) as client_kwargs:
                audio_response = await litellm.aspeech(
                    **speech_params, drop_params=True, **client_kwargs
                )

            # Validate response is not None
            self._validate_response_not_empty(audio_response, response_type="TTS")

            # Validate response has audio content
            if not hasattr(audio_response, "content") or not audio_response.content:
                self.logger.warning(
                    "TTS returned no audio content",
                    model=self.context.model,
                )
                raise Exception(
                    "TTS returned no audio content. This may be due to API issues."
                )

            # Format output
            s3_url, value_info = await sync_to_async(
                AudioProcessor.format_audio_output
            )(
                audio_bytes=audio_response.content,
                model=self.context.model,
                start_time=start_time,
                input_text=input_text,
            )

            return HandlerResponse(
                response=s3_url,
                start_time=start_time,
                end_time=time.time(),
                model=self.context.model,
                metadata=value_info.get("metadata", {}),
            )

        except Exception as e:  # noqa: BLE001 - the failure becomes this run's response
            # Check if we should fallback to completion endpoint
            if self._should_fallback_to_completion(e):
                self.logger.warning(
                    f"litellm.speech() failed with 404, falling back to completion endpoint",
                    model=self.context.model,
                    error=str(e),
                )
                return await self._fallback_to_completion_async(start_time)

            # The provider's error text can quote the credentials it rejected.
            self.logger.error(
                "Speech API TTS async execution failed",
                error_type=type(e).__name__,
                status_code=getattr(e, "status_code", None),
            )
            return self._build_handler_response(
                response=None,
                start_time=start_time,
                failure=str(e),
                error=e,
            )

    def _fallback_to_completion_sync(self, start_time: float) -> HandlerResponse:
        """
        Fallback to completion endpoint for audio generation.

        Used when speech() API returns 404 for audio-preview models.

        Args:
            start_time: Original request start time

        Returns:
            HandlerResponse from AudioPreviewHandler
        """
        from .audio_preview_handler import AudioPreviewHandler

        self.logger.info("Falling back to AudioPreviewHandler for TTS")
        handler = AudioPreviewHandler(self.context)
        return handler.execute_sync()

    async def _fallback_to_completion_async(self, start_time: float) -> HandlerResponse:
        """
        Async fallback to completion endpoint for audio generation.

        Used when speech() API returns 404 for audio-preview models.

        Args:
            start_time: Original request start time

        Returns:
            HandlerResponse from AudioPreviewHandler
        """
        from .audio_preview_handler import AudioPreviewHandler

        self.logger.info("Falling back to AudioPreviewHandler for TTS (async)")
        handler = AudioPreviewHandler(self.context)
        return await handler.execute_async()
