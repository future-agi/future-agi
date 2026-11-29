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
    check_sbert_config,
    files_to_fetch,
    is_builtin_module_ref,
    is_hub_model_id,
    is_sbert_config,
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


def _cache_dir() -> str | None:
    # The folder SentenceTransformer itself caches Hub downloads in, so files
    # fetched here are the ones an offline load finds later.
    return os.getenv("SENTENCE_TRANSFORMERS_HOME") or None


def _checked_hub_files(model: str) -> tuple[str, str, list[str]]:
    """Look the model up on the Hub, apply the size limit to the files a load
    downloads, and return the repo id, the commit SHA and those file names."""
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
    picked = files_to_fetch(files, _module_dirs(info.id, info.sha, files))
    check_model_size([size for _, size in picked])
    return info.id, info.sha, [name for name, _ in picked]


def _module_dirs(repo_id: str, revision: str, files: list) -> frozenset[str]:
    sizes = {name: size for name, size in files if isinstance(name, str)}
    if "modules.json" not in sizes:
        return frozenset()
    size = sizes["modules.json"]
    if not isinstance(size, int) or size > MAX_MODULES_JSON_BYTES:
        raise RequestParamsError("Cannot determine Hub model size")
    try:
        path = hf_hub_download(
            repo_id, "modules.json", revision=revision, cache_dir=_cache_dir()
        )
        return module_dirs(Path(path).read_text())
    except RequestParamsError:
        raise
    except Exception as e:
        raise RequestParamsError("Cannot determine Hub model size") from e


def _fetch_files(repo_id: str, revision: str, names: list[str]) -> str:
    """Download each named file at ``revision`` and return the local snapshot
    directory that holds them."""
    snapshot_dirs = set()
    for name in names:
        path = Path(
            hf_hub_download(repo_id, name, revision=revision, cache_dir=_cache_dir())
        )
        for _ in Path(name).parts:
            path = path.parent
        snapshot_dirs.add(path)
    if len(snapshot_dirs) != 1:
        raise RequestParamsError("Cannot determine Hub model revision")
    snapshot = snapshot_dirs.pop()
    for name in names:
        if is_sbert_config(name):
            config = snapshot / name
            if config.stat().st_size > MAX_MODULES_JSON_BYTES:
                raise RequestParamsError("Cannot determine Hub model size")
            check_sbert_config(config.read_text())
    return str(snapshot)


def _load_checked(model: str) -> SentenceTransformer:
    if _hub_offline():
        return _BuiltInModulesOnly(model, revision=None, trust_remote_code=False)
    repo_id, revision, names = _checked_hub_files(model)
    snapshot = _fetch_files(repo_id, revision, names)
    # Only the files fetched above are read: the load never asks the Hub for
    # more, whatever the model's own configs select.
    return _BuiltInModulesOnly(snapshot, local_files_only=True, trust_remote_code=False)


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
            self.model = _load_checked(self.model_name)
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
