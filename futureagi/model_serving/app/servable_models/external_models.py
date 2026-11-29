import os
from pathlib import Path
from typing import Any

import openai
import structlog
from huggingface_hub import HfApi, hf_hub_download
from huggingface_hub.utils import RepositoryNotFoundError
from sentence_transformers import SentenceTransformer

from app.utils.request_params import (
    MAX_MODULES_JSON_BYTES,
    RequestParamsError,
    check_model_size,
    is_builtin_module_ref,
    is_hub_model_id,
    loaded_file_sizes,
    module_dirs,
)

from .base import ModelServing

logger = structlog.get_logger(__name__)


class OpenAIEmbeddingModel(ModelServing):
    """
    A wrapper for OpenAI's embedding models.
    """

    def __init__(self, model: str, api_key: str, **kwargs):
        super().__init__()  # type: ignore[safe-super]
        self.model_name = model
        self.api_key = api_key
        try:
            self.client = openai.OpenAI(api_key=self.api_key)
            logger.info(f"Initialized OpenAI client for model: {model}")
        except Exception as e:
            logger.error(f"Failed to initialize OpenAI client: {e}")
            raise

    def preprocess(self, data: list[str]) -> list[str]:
        """
        No preprocessing needed for OpenAI text.
        """
        return data

    def forward(self, data: list[str]) -> list[list[float]]:
        """
        Generate embeddings using the OpenAI API.
        """
        try:
            response = self.client.embeddings.create(model=self.model_name, input=data)
            embeddings = [item.embedding for item in response.data]
            return embeddings
        except Exception as e:
            logger.error(f"Error during OpenAI inference: {e}")
            raise

    def postprocess(self, output: Any) -> Any:
        """
        No postprocessing needed for the embeddings.
        """
        return output


class _BuiltInModulesOnly(SentenceTransformer):
    """Loads a model whose modules.json names only sentence-transformers'
    own module classes; any other class reference is refused."""

    def _load_module_class_from_ref(self, class_ref, *args, **kwargs):
        if not is_builtin_module_ref(class_ref):
            raise RequestParamsError(
                f"Model module type '{class_ref}' is not a sentence-transformers module"
            )
        return super()._load_module_class_from_ref(class_ref, *args, **kwargs)


def _hub_offline() -> bool:
    # Offline installs load only what is already in the local cache, so no
    # download can happen and there is no Hub to ask about sizes. Either
    # variable turns the Hub client offline.
    return any(
        os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}
        for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
    )


def _checked_hub_snapshot(model: str) -> tuple[str, str | None]:
    if _hub_offline():
        return model, None
    api = HfApi()
    try:
        try:
            info = api.model_info(model, files_metadata=True)
        except RepositoryNotFoundError:
            if "/" in model:
                raise
            # SentenceTransformer also accepts short names from its own namespace.
            info = api.model_info(f"sentence-transformers/{model}", files_metadata=True)
    except Exception as e:
        raise RequestParamsError("Cannot determine Hub model size") from e

    # A bare id can be rewritten by SentenceTransformer to a different repo.
    if not info.sha or not info.id or "/" not in info.id:
        raise RequestParamsError("Cannot determine Hub model revision")
    if not info.siblings:
        raise RequestParamsError("Cannot determine Hub model size")
    files = [(getattr(file, "rfilename", ""), file.size) for file in info.siblings]
    check_model_size(
        loaded_file_sizes(files, _module_dirs(info.id, info.sha, dict(files)))
    )
    return info.id, info.sha


def _module_dirs(repo_id: str, revision: str, sizes: dict) -> frozenset[str]:
    if "modules.json" not in sizes:
        return frozenset()
    size = sizes["modules.json"]
    if not isinstance(size, int) or size > MAX_MODULES_JSON_BYTES:
        raise RequestParamsError("Cannot determine Hub model size")
    try:
        path = hf_hub_download(repo_id, "modules.json", revision=revision)
        return module_dirs(Path(path).read_text())
    except RequestParamsError:
        raise
    except Exception as e:
        raise RequestParamsError("Cannot determine Hub model size") from e


class HuggingFaceEmbeddingModel(ModelServing):
    """
    A wrapper for Hugging Face's sentence-transformer models.
    """

    def __init__(self, model: str, **kwargs):
        super().__init__()  # type: ignore[safe-super]
        if not is_hub_model_id(model):
            raise RequestParamsError("'model' must be a Hugging Face model id")
        self.model_name = model
        try:
            # A model named in a request loads without code from its repository.
            repo_id, revision = _checked_hub_snapshot(self.model_name)
            self.model = _BuiltInModulesOnly(
                repo_id, revision=revision, trust_remote_code=False
            )
            logger.info(f"Loaded HuggingFace model: {self.model_name}")
        except Exception as e:
            logger.error(f"Failed to load HuggingFace model {self.model_name}: {e}")
            raise

    def preprocess(self, data: list[str]) -> list[str]:
        """
        No preprocessing needed for sentence-transformer text.
        """
        return data

    def forward(self, data: list[str]) -> list[list[float]]:
        """
        Generate embeddings using a local SentenceTransformer model.
        """
        try:
            embeddings = self.model.encode(data, convert_to_tensor=False)
            return embeddings
        except Exception as e:
            logger.error(f"Error during HuggingFace inference: {e}")
            raise

    def postprocess(self, output: Any) -> Any:
        """
        No postprocessing needed for the embeddings.
        """
        return output
