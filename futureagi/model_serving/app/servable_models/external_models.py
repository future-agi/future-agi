from typing import Any

import openai
import structlog
from sentence_transformers import SentenceTransformer

from app.utils.request_params import (
    RequestParamsError,
    is_builtin_module_ref,
    is_hub_model_id,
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
            self.model = _BuiltInModulesOnly(self.model_name, trust_remote_code=False)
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
