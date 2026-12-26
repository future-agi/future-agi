import asyncio
import os
import re
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
from typing import Any, NoReturn

import structlog
from app.config.settings import APPROVED_HUGGINGFACE_MODELS, SUPPORTED_MODELS
from app.servable_models import ModelServing
from app.utils.load_model import ModelLoader
from app.utils.request_params import RequestParamsError
from app.v1.models import InferModelRequest

try:
    from fastapi import APIRouter, HTTPException
except ImportError:
    # Handle case where fastapi is not available
    raise ImportError("FastAPI is required but not installed")  # noqa: B904

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/v1")

# Cap concurrent audio inferences to bound per-pod memory.
_AUDIO_INFER_CONCURRENCY = int(os.getenv("AUDIO_INFER_CONCURRENCY", "10"))
_audio_infer_sem = asyncio.Semaphore(_AUDIO_INFER_CONCURRENCY)

# Bound the entire load-to-result lifetime per worker. Queued requests don't
# hold model references and cancelling a caller can't free a running slot.
_infer_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="model-infer")

# Serialize shared encoders that can reconfigure tokenizer or device state.
# Audio uses request-local tensors in torch.inference_mode(). Media downloads
# can overlap independently of these locks.
_encoder_locks = {
    name: threading.Lock() for name in SUPPORTED_MODELS if name != "audio_embedding"
}

_ALLOWED_MODEL_PARAMS = {
    "openai": frozenset({"model", "api_key"}),
    "huggingface": frozenset({"model", "api_key"}),
}
_HEADER_SAFE_API_KEY = re.compile(r"[\x21-\x7e]+")
_MALFORMED_API_KEY_DETAIL = (
    "The OpenAI api_key is malformed: it may only contain visible ASCII "
    "characters, with no spaces or line breaks. Re-enter the key and try again."
)


def _refuse_malformed_api_key(model_name: str, params: dict) -> None:
    key = params.get("api_key")
    if model_name != "openai" or key is None:
        return
    if not isinstance(key, str) or not _HEADER_SAFE_API_KEY.fullmatch(key):
        raise HTTPException(status_code=400, detail=_MALFORMED_API_KEY_DETAIL)


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and all(current is not seen for seen in chain):
        chain.append(current)
        if current.__cause__ is not None:
            current = current.__cause__
        elif current.__suppress_context__:
            current = None
        else:
            current = current.__context__
    return chain


def _traceback_without_messages(exc: BaseException) -> str:
    """Traceback with exception messages omitted so request credentials never log."""
    parts = []
    for link in _exception_chain(exc):
        frames = traceback.format_list(traceback.extract_tb(link.__traceback__))
        exc_type = type(link)
        parts.append(
            f"{exc_type.__module__}.{exc_type.__qualname__} (message withheld)\n"
            + "".join(frames)
        )
    return "--- caused by ---\n".join(parts)


def _validated_model_params(model_name: str, model_params: dict | None) -> dict:
    """Refuse request-chosen loader arguments outside the server allowlist."""
    params = model_params or {}
    unexpected = sorted(
        set(params) - _ALLOWED_MODEL_PARAMS.get(model_name, frozenset())
    )
    if unexpected:
        raise HTTPException(
            status_code=400,
            detail=f"model_params {unexpected} are not accepted for '{model_name}'",
        )
    _refuse_malformed_api_key(model_name, params)
    if model_name == "huggingface":
        model = params.get("model")
        if not isinstance(model, str) or model not in APPROVED_HUGGINGFACE_MODELS:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Hugging Face model is not on this server's allowlist. "
                    f"Approved models: {sorted(APPROVED_HUGGINGFACE_MODELS)}"
                ),
            )
    return params


@router.get("/models")
async def list_models():
    """
    List all supported models and their loading status.

    Returns:
        Dict containing supported models and their current status
    """
    logger.info("Retrieving list of supported models")
    try:
        model_status = ModelLoader.get_model_status()
        return {
            "models": SUPPORTED_MODELS,
            "loaded_models": [name for name, loaded in model_status.items() if loaded],
            "status": model_status,
        }
    except Exception as e:
        logger.error(f"Error retrieving model list: {e}")
        raise HTTPException(
            status_code=500, detail="Failed to retrieve model list"
        ) from e


@router.get("/models/{model_name}/status")
async def get_model_status(model_name: str):
    """
    Get the status of a specific model.

    Args:
        model_name: The name of the model to check

    Returns:
        Dict containing model status information
    """
    if model_name not in SUPPORTED_MODELS:
        raise HTTPException(
            status_code=404,
            detail=f"Model '{model_name}' not supported. Supported models: {SUPPORTED_MODELS}",
        )

    try:
        model_status = ModelLoader.get_model_status()
        return {
            "model_name": model_name,
            "loaded": model_status.get(model_name, False),
            "supported": True,
        }
    except Exception as e:
        logger.error(f"Error getting model status for {model_name}: {e}")
        raise HTTPException(status_code=500, detail="Failed to get model status") from e


def _load_model(model_name: str, model_params: dict[str, Any]) -> Any:
    """Resolve and load a model instance off the asyncio event loop."""
    model = ModelLoader.get_model(model_name, **model_params)
    if model is None:
        raise RuntimeError(f"Model {model_name} could not be loaded")
    return model


def _run_model_pipeline(model_name: str, model: ModelServing, input_data: Any) -> Any:
    """Run synchronous download/preprocess, inference, and postprocess off-loop."""
    logger.debug("Preprocessing input data")
    preprocessed_data = model.preprocess(input_data)

    logger.debug("Performing model inference")
    with _encoder_locks.get(model_name, nullcontext()):
        model_output = model.forward(preprocessed_data)

    logger.debug("Postprocessing model output")
    final_output = model.postprocess(model_output)

    # Ensure final_output is JSON serializable.
    if hasattr(final_output, "tolist"):
        final_output = final_output.tolist()
    return final_output


@router.post("/infer/{model_name}")
async def infer(model_name: str, data: InferModelRequest) -> dict[str, Any]:
    """
    ✅ IMPROVED: Perform inference using the specified model with better validation and error handling.

    Args:
        model_name (str): The name of the model to use for inference.
        data (InferModelRequest): Input data for the model.

    Returns:
        Dict[str, Any]: The inference result with embeddings.

    Raises:
        HTTPException: If the model is not found or if inference fails.
    """
    return await asyncio.get_running_loop().run_in_executor(
        _infer_pool, copy_context().run, _infer_sync, model_name, data
    )


def _infer_sync(model_name: str, data: InferModelRequest) -> dict[str, Any]:
    # Keep a parameterized instance in the cache budget while in use. A second
    # cold load must not evict it and allocate its replacement during forward.
    guard = ModelLoader.request_instance_lock if data.model_params else nullcontext()
    with guard:
        return _infer_once(model_name, data)


def _infer_once(model_name: str, data: InferModelRequest) -> dict[str, Any]:
    try:
        logger.info(f"Starting inference with model: {model_name}")

        # ✅ FIXED: Validate model name before attempting to load
        if model_name not in SUPPORTED_MODELS:
            logger.warning(f"Unsupported model requested: {model_name}")
            raise HTTPException(
                status_code=404,
                detail=f"Model '{model_name}' not supported. Supported models: {SUPPORTED_MODELS}",
            )

        model_params = _validated_model_params(model_name, data.model_params)

        # Get the model with proper error handling
        try:
            model: ModelServing = _load_model(model_name, model_params)
        except RequestParamsError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        except ValueError as e:
            logger.error(f"Model validation error: {e}")
            raise HTTPException(status_code=404, detail=str(e)) from e
        except RuntimeError as e:
            logger.error(
                "model_loading_error",
                model_name=model_name,
                error_type=type(e).__name__,
            )
            raise HTTPException(
                status_code=503, detail="Model is temporarily unavailable"
            ) from None

        logger.debug(f"Processing input data with type: {data.input_type}")

        # ✅ IMPROVED: Better input validation and preprocessing
        input_data = None
        if data.input_type == "text" and data.text:
            input_data = data.text
        elif data.input_type == "image" and data.image:
            input_data = data.image
        elif data.input_type == "audio" and data.audio:
            input_data = data.audio
        elif data.input_type == "image-text":
            if data.text:
                input_data = data.text
            elif data.image:
                input_data = data.image
            else:
                raise HTTPException(
                    status_code=400,
                    detail="For image-text model, either 'text' or 'image' field is required",
                )
        else:
            # Fallback to text if available
            if data.text:
                input_data = data.text
                logger.debug("Falling back to text input data")
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"No valid input data provided for input_type: {data.input_type}",
                )

        if not input_data:
            raise HTTPException(status_code=400, detail="No input data provided")

        # ✅ IMPROVED: Process data through the proper pipeline off the event loop
        final_output = _run_model_pipeline(model_name, model, input_data)

        logger.info("Model inference completed successfully")

        return {
            "embeddings": final_output,
            "model_name": model_name,
            "input_type": data.input_type,
        }

    except HTTPException:
        raise
    except ValueError as e:
        logger.error("inference_value_error", error_type=type(e).__name__)
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001 - FastAPI HTTP boundary returns sanitized request_id without leaking credentials
        _raise_sanitized_internal_error("inference", "Internal server error", e)


def _raise_sanitized_internal_error(
    action: str, detail_prefix: str, exc: Exception
) -> NoReturn:
    """Log structured error metadata without messages and raise a sanitized HTTP 500."""
    request_id = uuid.uuid4().hex[:12]
    logger.exception(
        "model_serving_inference_error",
        action=action,
        error_type=type(exc).__name__,
        request_id=request_id,
        traceback=_traceback_without_messages(exc),
    )
    raise HTTPException(
        status_code=500,
        detail=f"{detail_prefix} ({type(exc).__name__}, request_id={request_id})",
    ) from None


async def _dispatch_embed(
    model_name: str,
    input_type: str,
    data: InferModelRequest,
    *,
    action: str,
    failure_prefix: str,
) -> dict[str, Any]:
    """Dispatch an embedding request through `infer` behind a sanitized HTTP 500 boundary."""
    try:
        data.input_type = input_type
        return await infer(model_name, data)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - FastAPI HTTP boundary returns sanitized request_id without leaking credentials
        _raise_sanitized_internal_error(action, failure_prefix, e)


@router.post("/embed")
async def embed_text(data: InferModelRequest) -> dict[str, Any]:
    """
    ✅ IMPROVED: Convenience endpoint for text embedding using the default text model.
    """
    logger.info("Starting text embedding process")
    if not data.text:
        raise HTTPException(status_code=400, detail="Text input is required")
    return await _dispatch_embed(
        "text_embedding",
        "text",
        data,
        action="text_embedding",
        failure_prefix="Text embedding failed",
    )


@router.post("/embed/image")
async def embed_image(data: InferModelRequest) -> dict[str, Any]:
    """
    ✅ IMPROVED: Convenience endpoint for image embedding.
    """
    logger.info("Starting image embedding process")
    if not data.image:
        raise HTTPException(status_code=400, detail="Image input is required")
    return await _dispatch_embed(
        "image_embedding",
        "image",
        data,
        action="image_embedding",
        failure_prefix="Image embedding failed",
    )


@router.post("/embed/audio")
async def embed_audio(data: InferModelRequest) -> dict[str, Any]:
    """
    ✅ IMPROVED: Convenience endpoint for audio embedding.
    """
    logger.info("Starting audio embedding process")
    if not data.audio:
        raise HTTPException(status_code=400, detail="Audio input is required")
    async with _audio_infer_sem:
        return await _dispatch_embed(
            "audio_embedding",
            "audio",
            data,
            action="audio_embedding",
            failure_prefix="Audio embedding failed",
        )


@router.post("/embed/image-text")
async def embed_image_text(data: InferModelRequest) -> dict[str, Any]:
    """
    ✅ IMPROVED: Convenience endpoint for image-text embedding.
    """
    logger.info("Starting image-text embedding process")
    if not data.text and not data.image:
        raise HTTPException(
            status_code=400,
            detail="For image-text embedding, either text or image input is required",
        )
    return await _dispatch_embed(
        "image_text_embedding",
        "image-text",
        data,
        action="image_text_embedding",
        failure_prefix="Image-text embedding failed",
    )


@router.post("/embed/syn-data")
async def embed_syn_data(data: InferModelRequest) -> dict[str, Any]:
    """
    ✅ IMPROVED: Convenience endpoint for synthetic data embedding.
    """
    logger.info("Starting synthetic data embedding process")
    if not data.text:
        raise HTTPException(
            status_code=400,
            detail="Text input is required for synthetic data embedding",
        )
    return await _dispatch_embed(
        "syn_data_embedding",
        "text",
        data,
        action="syn_data_embedding",
        failure_prefix="Synthetic data embedding failed",
    )


@router.get("/health")
async def health_check():
    """
    ✅ NEW: Health check endpoint for monitoring.
    """
    try:
        model_status = ModelLoader.get_model_status()
        return {
            "status": "healthy",
            "models": {
                "supported": SUPPORTED_MODELS,
                "loaded": [name for name, loaded in model_status.items() if loaded],
            },
        }
    except Exception as e:
        logger.error(f"Health check failed: {e}")
        raise HTTPException(status_code=503, detail="Service unhealthy") from e
