"""
Factory for creating the appropriate model handler based on context.

This implements the Strategy Pattern by routing to the correct handler
based on model type, output format, and other context attributes.
"""

from typing import Type

import structlog

from agentic_eval.core_evals.run_prompt.runprompt_handlers.base_handler import (
    BaseModelHandler,
    ModelHandlerContext,
)

logger = structlog.get_logger(__name__)


def _get_model_mode(model: str) -> str | None:
    """Catalog mode of a model, or None when it cannot be determined."""
    from model_hub.utils.utils import get_model_mode

    try:
        return get_model_mode(model)
    except Exception as e:
        logger.warning(f"Failed to get model mode, defaulting to LLM: {e}")
        return None


def uses_tts_handler(model: str, output_format: str | None) -> bool:
    """
    Whether ModelHandlerFactory.create_handler routes a run to TTSHandler.

    That is audio output from a model that is neither speech-to-text nor
    image generation; create_handler routes those two modes first.
    """
    if output_format != "audio":
        return False
    return _get_model_mode(model) not in ("stt", "image_generation")


def repeats_refused_calls(model: str, output_format: str | None) -> bool:
    """
    Whether repeating a refused call is left to the handler of this run.

    The speech-to-text, image and custom voice handlers send a call again by
    themselves, and a caller that repeats a run must not multiply that; the
    other speech handlers are treated alike. The LLM handler sends a call as
    often as the caller's num_retries says.
    """
    if output_format == "audio":
        return True
    return _get_model_mode(model) in ("stt", "image_generation")


class ModelHandlerFactory:
    """
    Factory for creating model handlers.

    This class determines the appropriate handler based on:
    1. Model mode (STT, TTS, etc.)
    2. Output format (audio, text, etc.)
    3. Custom model registration

    Adding new model types is simple:
    1. Create a new handler class extending BaseModelHandler
    2. Register it using register_handler() or add detection logic here
    """

    # Handler registry for custom registration
    _handler_registry: dict[str, Type[BaseModelHandler]] = {}

    @classmethod
    def register_handler(cls, mode: str, handler_class: Type[BaseModelHandler]):
        """
        Register a custom handler for a specific mode.

        Args:
            mode: Model mode identifier (e.g., "image", "video", "embedding")
            handler_class: Handler class to use for this mode
        """
        cls._handler_registry[mode] = handler_class
        logger.info(
            f"Registered handler for mode: {mode}", handler_class=handler_class.__name__
        )

    @classmethod
    def create_handler(cls, context: ModelHandlerContext) -> BaseModelHandler:
        """
        Create the appropriate handler for the given context.

        Priority order:
        1. STT models (model_mode == "stt")
        2. Image generation models (model_mode == "image_generation")
        3. TTS models (output_format == "audio")
        4. Custom models (registered in CustomAIModel)
        5. Registered custom handlers (via register_handler)
        6. Default: LLM (chat completion)

        Args:
            context: ModelHandlerContext with model and configuration

        Returns:
            Instantiated handler ready for execution

        Raises:
            ValueError: If context is invalid or handler cannot be determined
        """
        # Validate context
        if not context.model:
            raise ValueError("Model name is required in context")

        # Get model mode
        model_mode = _get_model_mode(context.model)

        logger.debug(
            "Determining handler",
            model=context.model,
            model_mode=model_mode,
            output_format=context.output_format,
        )

        # 1. STT models
        if model_mode == "stt":
            from .handlers.stt_handler import STTHandler

            logger.debug("Using STTHandler")
            return STTHandler(context)

        # 2. Image generation models
        if model_mode == "image_generation":
            from .handlers.image_handler import ImageHandler

            logger.debug("Using ImageHandler")
            return ImageHandler(context)

        # 3. TTS models (output_format == "audio")
        if uses_tts_handler(context.model, context.output_format):
            from .handlers.tts_handler import TTSHandler

            logger.debug("Using TTSHandler")
            return TTSHandler(context)

        # 4. Custom models (check if registered as CustomAIModel in caller workspace)
        if cls._is_custom_model(
            context.model,
            context.organization_id,
            workspace_id=getattr(context, "workspace_id", None),
        ):
            from .handlers.custom_model_handler import CustomModelHandler

            logger.debug("Using CustomModelHandler")
            return CustomModelHandler(context)

        # 5. Check registry for custom handlers
        if model_mode and model_mode in cls._handler_registry:
            handler_class = cls._handler_registry[model_mode]
            logger.debug(f"Using registered handler: {handler_class.__name__}")
            return handler_class(context)

        # 6. Default: LLM (chat completion)
        from .handlers.llm_handler import LLMHandler

        logger.debug("Using LLMHandler (default)")
        return LLMHandler(context)

    @staticmethod
    def _is_custom_model(
        model: str, organization_id: str, workspace_id: str | None = None
    ) -> bool:
        """
        Check if model is a truly custom HTTP-endpoint model (provider="custom")
        visible in ``workspace_id`` (or legacy org-wide NULL workspace rows).
        """
        try:
            from agentic_eval.core_evals.run_prompt.litellm_models import (
                resolve_scoped_custom_model,
            )

            custom_model = resolve_scoped_custom_model(
                organization_id, model, workspace_id=workspace_id
            )
            return custom_model is not None and custom_model.provider == "custom"
        except Exception:
            # Model doesn't exist or error accessing database
            return False
